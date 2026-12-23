# Copyright (c) 2026, Trustbit Software and contributors
# NRGP (Non-Returnable Gate Pass) — desk API (v2.50.0, Phase N1).
#
# Doctrine (house rules, inherited verbatim from the RGP audit train):
# - Every mutation: @frappe.whitelist(methods=["POST"]) + in-body POST
#   re-assert (L366/376 trampoline class) + explicit
#   frappe.has_permission(..., throw=True) (L224) + role gate +
#   SELECT ... FOR UPDATE re-read with EVERY gated column riding IN the
#   locking statement (L362/M-3 — a plain SELECT after the lock still sees
#   this request's REPEATABLE-READ snapshot).
# - Control-plane writes via db_set only; status flips LAST, after side-effect
#   rows exist (L288). NRGP has NO doc.save() mutation path at all.
# - Approval chain (decision N2): Stores drafts+submits → Department Head
#   review → CEO final approve — in-document verbs, role-based (ON-1), with
#   owner ≠ reviewer ≠ approver (ON-5; System Manager break-glass only).
# - Feature flag ts_nrgp_enabled gates CREATION only (D3-4): lifecycle verbs
#   stay live so an open pass can always be closed out.
# - Notifications are best-effort bell rows via the shared _bell (L238/L276);
#   prod outbound email is dead (P1) — no sendmail leg.

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt

# Shared helpers — imported, never re-declared (L-1 single-source doctrine)
from trustbit_ethanol.ts_gate_entry.ts_rgp import (
	G1_GATE_ROLES,
	G2_GATE_ROLES,
	_bell,
	_require_post,
	_require_role,
)
from trustbit_ethanol.ts_gate_entry.doctype.ts_non_returnable_gate_pass.ts_non_returnable_gate_pass import (
	SALE_SCENARIO,
	TERMINAL_STATUSES,
	_nrgp_enabled,
	_nrgp_log,
)

NRGP_DOCTYPE = "TS Non Returnable Gate Pass"

NRGP_STORES_ROLES = {"Stores User", "Stores Manager", "IT Head", "System Manager"}
DH_REVIEW_ROLES = {"Department Head", "IT Head", "System Manager"}
CEO_APPROVE_ROLES = {"CEO", "System Manager"}
REJECT_ROLES = DH_REVIEW_ROLES | CEO_APPROVE_ROLES
BREAK_GLASS_ROLES = {"System Manager"}


def _is_break_glass():
	return bool(set(frappe.get_roles(frappe.session.user)) & BREAK_GLASS_ROLES)


def _locked_doc(name):
	"""Row-lock the pass; every gated field comes from the locking SELECT
	itself (L362 + M-3)."""
	rows = frappe.db.sql(
		"""SELECT status, docstatus, scenario, sales_invoice, challan_date,
		          company, cost_center, project, owner,
		          dh_reviewed_by, ceo_approved_by, rejected_by, issued_by,
		          g2_out_by, g1_out_by, stock_entry,
		          eway_bill_required, eway_bill_no, issue_photo_1,
		          itc_reversal_required, total_taxable_value
		   FROM `tabTS Non Returnable Gate Pass` WHERE name = %s FOR UPDATE""",
		name, as_dict=True,
	)
	if not rows:
		frappe.throw(_("Non-Returnable Gate Pass {0} not found.").format(name))
	locked = rows[0]
	doc = frappe.get_doc(NRGP_DOCTYPE, name)
	for field in locked:
		setattr(doc, field, locked[field])
	doc.docstatus = cint(locked.docstatus)
	doc.total_taxable_value = flt(locked.total_taxable_value)
	return doc


# ═══════════════════════════════════════════════════════════════════════
#  Read endpoints
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist()
def nrgp_enabled():
	"""Feature-flag getter for JS (L168 — operators lack TS Settings read)."""
	return 1 if _nrgp_enabled() else 0


@frappe.whitelist()
def get_nrgp_context(nrgp):
	"""Button/banner context for the NRGP form. Doc-read fenced."""
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, throw=True)
	doc = frappe.get_doc(NRGP_DOCTYPE, nrgp)
	user = frappe.session.user
	roles = set(frappe.get_roles(user))
	status = doc.status or "Draft"
	submitted = doc.docstatus == 1
	break_glass = bool(roles & BREAK_GLASS_ROLES)
	pending = submitted and status == "Pending Approval"
	# E-way transparency (ui-designer #8): booleans + the public threshold
	# constant only — NEVER the taxable value itself (permlevel-1; a number in
	# this context would leak to the exact roles the level excludes).
	from trustbit_ethanol.ts_gate_entry.doctype.ts_non_returnable_gate_pass.ts_non_returnable_gate_pass import (
		EWAY_THRESHOLD_INTERSTATE, EWAY_THRESHOLD_INTRASTATE)
	try:
		company_gstin = frappe.get_cached_value("Company", doc.company, "gstin") or ""
	except Exception:
		company_gstin = ""
	return {
		"is_interstate": cint(doc.is_interstate),
		"eway_threshold_applied": EWAY_THRESHOLD_INTERSTATE
			if cint(doc.is_interstate) else EWAY_THRESHOLD_INTRASTATE,
		"company_gstin_missing": not company_gstin,
		"enabled": 1 if _nrgp_enabled() else 0,
		"status": status,
		"document_mode": doc.document_mode,
		"is_stores": bool(roles & NRGP_STORES_ROLES),
		"dh_reviewed": bool(doc.dh_reviewed_by),
		"terminal": status in TERMINAL_STATUSES,
		# Lifecycle abilities deliberately NOT flag-gated (D3-4)
		"can_review": pending and bool(roles & DH_REVIEW_ROLES)
			and not doc.dh_reviewed_by
			and (user != doc.owner or break_glass),
		"can_approve": pending and bool(roles & CEO_APPROVE_ROLES)
			and bool(doc.dh_reviewed_by)
			and (break_glass or (user != doc.owner and user != doc.dh_reviewed_by)),
		"can_reject": pending and bool(roles & REJECT_ROLES),
		"can_issue": submitted and status == "Approved"
			and bool(roles & NRGP_STORES_ROLES),
		# Phase N2 gate abilities (v2.54.0) — shared role sets, L-1
		"can_g2_out": bool(roles & G2_GATE_ROLES)
			and submitted and status == "Issued" and not doc.g2_out_by,
		"can_g1_out": bool(roles & G1_GATE_ROLES)
			and submitted and status == "Out of Plant" and not doc.g1_out_by,
	}


# ═══════════════════════════════════════════════════════════════════════
#  Approval chain (decision N2: Stores → DH review → CEO approve)
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist(methods=["POST"])
def review_nrgp(nrgp, remark=None):
	"""Department Head review — first approval step."""
	_require_post()
	_require_role(DH_REVIEW_ROLES)
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, ptype="read", throw=True)
	doc = _locked_doc(nrgp)
	user = frappe.session.user
	if doc.docstatus != 1 or doc.status != "Pending Approval":
		frappe.throw(_("Only a submitted pass in Pending Approval can be "
			"reviewed (current: {0}).").format(doc.status))
	if doc.dh_reviewed_by:
		frappe.throw(_("Already reviewed by {0}.").format(doc.dh_reviewed_by))
	if user == doc.owner and not _is_break_glass():
		frappe.throw(_("You raised this pass — another Department Head must "
			"review it (maker–checker)."))
	doc.db_set({
		"dh_reviewed_by": user,
		"dh_reviewed_at": frappe.utils.now_datetime(),
		"dh_review_remark": cstr(remark)[:140],
	}, update_modified=True)
	_nrgp_log(doc, "Reviewed", "Pending Approval", "Pending Approval",
		comment=_("Department Head review complete — awaiting CEO. {0}").format(
			cstr(remark)[:140]))
	return {"status": doc.status, "dh_reviewed_by": user}


@frappe.whitelist(methods=["POST"])
def approve_nrgp(nrgp, remark=None):
	"""CEO final approval. CEO holds a read-only DocPerm BY DESIGN — the role
	gate is the authorization; 'fixing' this check to ptype='write' silently
	breaks the CEO flow (RGP L-1)."""
	_require_post()
	_require_role(CEO_APPROVE_ROLES)
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, ptype="read", throw=True)
	doc = _locked_doc(nrgp)
	user = frappe.session.user
	if doc.docstatus != 1 or doc.status != "Pending Approval":
		frappe.throw(_("Only a pass in Pending Approval can be approved "
			"(current: {0}).").format(doc.status))
	if not doc.dh_reviewed_by:
		frappe.throw(_("Department Head review comes first — the chain is "
			"Stores → Department Head → CEO."))
	if not _is_break_glass():
		if user == doc.owner:
			frappe.throw(_("You raised this pass — another approver must "
				"clear it (maker–checker)."))
		if user == doc.dh_reviewed_by:
			frappe.throw(_("You already reviewed this pass — the final "
				"approval must come from a different person."))
	doc.db_set({
		"ceo_approved_by": user,
		"ceo_approved_at": frappe.utils.now_datetime(),
		"ceo_approve_remark": cstr(remark)[:140],
	}, update_modified=True)
	doc.db_set("status", "Approved", update_modified=True)
	_nrgp_log(doc, "Approved", "Pending Approval", "Approved",
		comment=cstr(remark)[:140])

	if cint(doc.itc_reversal_required):
		# Disposal ITC handoff (GST research RO-6): the Sec 17(5)(h) reversal
		# is Accounts' manual GSTR-3B 4(B)(1) action — bell them now, at the
		# decision moment. Role-derived recipients, never hardcoded (L221).
		recipients = frappe.db.sql_list(
			"""SELECT DISTINCT hr.parent FROM `tabHas Role` hr
			   JOIN `tabUser` u ON u.name = hr.parent AND u.enabled = 1
			   WHERE hr.parenttype = 'User'
			     AND hr.role IN ('Accounts Manager', 'Accounts User')
			   ORDER BY hr.parent LIMIT 30""")
		_bell(recipients,
			_("NRGP {0} approved ({1}) — evaluate ITC reversal u/s 17(5)(h) "
			  "in GSTR-3B 4(B)(1)").format(doc.name, cstr(doc.scenario)),
			doc, doctype=NRGP_DOCTYPE)
	return {"status": "Approved"}


@frappe.whitelist(methods=["POST"])
def reject_nrgp(nrgp, reason):
	"""DH or CEO rejection — terminal (ON-4: recovery is Amend)."""
	_require_post()
	_require_role(REJECT_ROLES)
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, ptype="read", throw=True)
	reason = cstr(reason).strip()
	if len(reason) < 10:
		frappe.throw(_("Give a real rejection reason (at least 10 characters) "
			"— it is the audit record."))
	doc = _locked_doc(nrgp)
	if doc.docstatus != 1 or doc.status != "Pending Approval":
		frappe.throw(_("Only a pass in Pending Approval can be rejected "
			"(current: {0}).").format(doc.status))
	doc.db_set({
		"rejected_by": frappe.session.user,
		"rejected_at": frappe.utils.now_datetime(),
		"rejection_reason": reason[:200],
	}, update_modified=True)
	doc.db_set("status", "Rejected", update_modified=True)
	_nrgp_log(doc, "Rejected", "Pending Approval", "Rejected",
		comment=reason[:200])
	_bell([doc.owner],
		_("NRGP {0} rejected — amend to raise a corrected pass").format(doc.name),
		doc, doctype=NRGP_DOCTYPE)
	return {"status": "Rejected"}


# ═══════════════════════════════════════════════════════════════════════
#  Issue (Stores, post-approval)
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist(methods=["POST"])
def issue_nrgp(nrgp):
	"""Approved → Issued. Restamps challan_date to today (Rule 55: the challan
	accompanies the movement), enforces photo + e-way + project mandatories
	and the stock preflight (CONFLICT-3) so the common failures surface at the
	Stores desk, not at the gate with a loaded truck."""
	_require_post()
	_require_role(NRGP_STORES_ROLES)
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, ptype="write", throw=True)
	doc = _locked_doc(nrgp)
	if doc.docstatus != 1 or doc.status != "Approved":
		frappe.throw(_("Only an Approved pass can be issued (current: {0}).")
			.format(doc.status))
	if not cstr(doc.issue_photo_1).strip():
		frappe.throw(_("Attach Issue Photo 1 first — photo evidence is "
			"required for permanent egress (ON-2)."))
	if cint(doc.eway_bill_required) and not cstr(doc.eway_bill_no).strip():
		frappe.throw(_("This movement needs an E-Way Bill (value above the "
			"threshold) — record its number before issuing."))

	# CONFLICT-1/3 preflights: the Material Issue at G1 (Phase N2) hard-needs
	# project on stock passes, and NegativeStockError must never ambush a
	# guard at the gate.
	stock_lines = []
	for line in (doc.items or []):
		if frappe.get_cached_value("Item", line.item_code, "is_stock_item"):
			stock_lines.append(line)
	if stock_lines and not doc.project:
		frappe.throw(_("This pass carries stock items — set the Project "
			"before issuing (the stock ledger entry requires it)."))
	from erpnext.stock.get_item_details import get_conversion_factor
	for line in stock_lines:
		# Tester DEFECT-1 (15 Sep): Bin.actual_qty is in the item's STOCK
		# UOM while qty_out is in the line UOM — compare in stock UOM or a
		# 469 MT line sails past a 4,195-Quintal balance and the failure
		# lands at the gate instead of this desk (CONFLICT-3's whole point).
		try:
			cf = flt((get_conversion_factor(line.item_code, line.uom) or {})
				.get("conversion_factor")) or 1.0
		except Exception:
			cf = 1.0
		need = flt(line.qty_out) * cf
		actual = flt(frappe.db.get_value("Bin",
			{"item_code": line.item_code, "warehouse": line.warehouse},
			"actual_qty"))
		if actual < need:
			stock_uom = frappe.get_cached_value("Item", line.item_code, "stock_uom")
			frappe.throw(_("Insufficient stock for {0} at {1}: need {2} {4}, "
				"available {3} {4}. Correct the stock (or the line) before "
				"issuing.").format(line.item_code, line.warehouse,
					need, actual, stock_uom or ""))

	today = frappe.utils.today()
	doc.db_set({
		"challan_date": today,
		"issued_by": frappe.session.user,
		"issued_at": frappe.utils.now_datetime(),
	}, update_modified=True)
	doc.db_set("status", "Issued", update_modified=True)
	_nrgp_log(doc, "Issued", "Approved", "Issued",
		comment=_("Challan date stamped {0} — print the challan and hand the "
			"triplicate copies to the transporter.").format(
				frappe.utils.formatdate(today, "dd-MM-yyyy")))
	return {"status": "Issued", "challan_date": today}
