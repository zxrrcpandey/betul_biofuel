"""Stores Receiving Dashboard — API

Unified pending-GRN dashboard for Stores User across three flows:
  Section A — Tokens at "Tare Weighed" (weighbridge-complete, existing flow)
  Section B — Non-RM without weighing tokens (currently invisible gap)
  Section C — Approved Direct PO with no PR (no token flow)

All mutation endpoints are idempotent, role-gated, POST-only, and protected
against Lesson 162 audit-marker tampering.
"""

import frappe
from frappe import _
from frappe.utils import flt, cint, now_datetime, getdate, time_diff_in_hours
from trustbit_ethanol.ts_gate_entry.ts_pr_bill_check import refuse_mixed_truck


READ_ROLES = {
	"Stores User", "Accounts Manager", "Accounts User",
	"IT Head", "System Manager", "Administrator",
	"CEO", "MD",
}

MUTATE_ROLES = {
	"Stores User", "Accounts Manager", "Accounts User",
	"IT Head", "System Manager", "Administrator",
}

# v2.67.0 — inspection states that allow the GRN while the requester-verification
# gate (TS Settings.block_grn_on_inspection_pending) is on. Partially Approved
# receives with the rejected part split off (_fill_from_inspection); Auto-Proceeded
# means nobody verified within 2 working days, so Stores may go ahead.
GRN_ALLOWED_STATES = {"Not Required", "Approved", "Partially Approved", "Auto-Proceeded"}

# Token flow constants
STATUS_TARE_WEIGHED = "Tare Weighed"


def _copy_po_header_fields(pr, po, token=None):
	"""v2.8.1.3: copy PO header fields that ERPNext's make_purchase_receipt mapper
	would normally propagate. We build PR programmatically, so these need to be
	explicit. Covers tax template, project, cost center, terms, payment terms,
	addresses, contact, and the taxes child table.

	Safe to call regardless of whether fields are already set (only copies when
	PR field is empty/missing to avoid overwriting explicit values).

	v2.8.2: also propagates `custom_rst_number` from TS Token (which mirrored it
	from TS Weighbridge Log at Gross save) onto the Purchase Receipt header.
	`token` parameter is optional — when omitted (e.g., legacy callers), RST is
	simply not copied and the PR field stays empty (admin can backfill).
	"""
	HEADER_FIELDS = [
		"tax_category",
		"taxes_and_charges",
		"shipping_rule",
		"project",
		"cost_center",
		"terms",
		"tc_name",
		"payment_terms_template",
		"supplier_address",
		# v2.8.11.2 hotfix — India Compliance GST validator depends on all 5
		# fields below. When PR is built via frappe.get_doc({...}) instead of
		# make_purchase_receipt mapper, these fields stay None → validator
		# falls back to company_gstin for source state → intra-state
		# classification → "Cannot charge IGST" error on inter-state
		# suppliers (supplier state ≠ company state). Fixes BBPL-TKN-00375
		# and BBPL-TKN-00400 (Adson GJ → BBPL MP, IGST 18%).
		"billing_address",
		"place_of_supply",
		"gst_category",
		"supplier_gstin",
		"company_gstin",
		"contact_person",
		"shipping_address",
		"apply_discount_on",
		"additional_discount_percentage",
		"discount_amount",
		"base_discount_amount",
	]
	for f in HEADER_FIELDS:
		po_val = getattr(po, f, None)
		if po_val and not pr.get(f):
			pr.set(f, po_val)

	# Copy taxes child table (Purchase Taxes and Charges) — one-to-one mirror
	if not pr.get("taxes") and getattr(po, "taxes", None):
		for tax in po.taxes:
			pr.append("taxes", {
				"charge_type": tax.charge_type,
				"account_head": tax.account_head,
				"description": tax.description,
				"rate": tax.rate,
				"tax_amount": 0,  # let Frappe recalculate against PR items
				"cost_center": tax.cost_center,
				"category": tax.category,
				"add_deduct_tax": tax.add_deduct_tax,
				"included_in_print_rate": tax.included_in_print_rate,
				"row_id": tax.row_id,
				"account_currency": tax.account_currency,
			})

	# v2.8.2: propagate RST Number from TS Token (mirrored from Weighbridge Log)
	if token is not None:
		rst = token.get("custom_rst_number") if isinstance(token, dict) else getattr(token, "custom_rst_number", None)
		if rst and not pr.get("custom_rst_number"):
			pr.set("custom_rst_number", rst)


STATUS_GRN_CREATED = "GRN Created"
FLOW_NON_RM = "Non-Raw Material"
FLOW_TYPE_DIRECT_PO = "Direct PO"

# v2.30.0 — statuses meaning the vehicle has physically left. A token in one of
# these must NEVER be status-rewritten by the PR lifecycle hooks (a late GRN for
# a released grain truck would otherwise resurrect it into the in-plant roster).
_EXITED_TOKEN_STATUSES = ("Plant Exited", "Campus Exited", "Exited")


def _released_grain_exit(token):
	"""v2.30.0: a grain-deferred token that Stores released to exit before its
	GRN (ts_grain_defer.pre_grn_exit_released) may still be received AFTER
	exit. Fail-closed and grain-scoped — a non-grain token can never satisfy
	the predicate (it requires a submitted ts_po_deferred=1 Gate Entry)."""
	from trustbit_ethanol.ts_gate_entry.ts_grain_defer import pre_grn_exit_released
	return token.status in ("Plant Exited", "Campus Exited") and pre_grn_exit_released(token)


def _released_non_rm_exit(token):
	"""v2.30.0: a Non-RM token Stores approved for exit (v2.29.12) that has
	already left may still be received — the same exit-then-GRN-later doctrine
	as the grain release (user bug report, 7 Aug 2026). Fail-closed: the stored
	tamper-guarded flag AND the SUBMITTED Non-RM Gate Entry — never
	token.purpose (v2.29.12 H1). Accepts a doc or a dict."""
	get = token.get if isinstance(token, dict) else lambda k, d=None: getattr(token, k, d)
	if get("status") not in _EXITED_TOKEN_STATUSES:
		return False
	name = get("name")
	if not name:
		return False
	flag = get("non_rm_exit_approved")
	if flag is None:
		flag = frappe.db.get_value("TS Token", name, "non_rm_exit_approved", ignore=True)
	if not cint(flag):
		return False
	from trustbit_ethanol.ts_gate_entry.doctype.ts_token.ts_token import _non_rm_flow_confirmed
	return bool(_non_rm_flow_confirmed(name))


def _exited_weighed_pending(token_name):
	"""v2.80.2: a weighed truck G2 let out at Tare Weighed before its GRN stays
	receivable — tare on the weighbridge log, no Purchase Receipt yet, and not a
	grain / Non-RM release (those have their own queues). Rule: _SQL_EXITED_WEIGHED."""
	return bool(frappe.db.sql("""SELECT 1 FROM `tabTS Token` t WHERE t.name = %s
		AND IFNULL(t.purchase_receipt, '') = '' AND """ + _SQL_EXITED_WEIGHED, (token_name,)))


# The PO must still have something to receive (< 99.5% received, not closed), so an
# old truck that was received another way (a PR without ts_token) is not shown again.
_SQL_EXITED_WEIGHED = """(t.status IN ('Plant Exited', 'Campus Exited', 'Exited')
	AND IFNULL(t.ts_pre_grn_exit_approved, 0) = 0 AND IFNULL(t.non_rm_exit_approved, 0) = 0
	AND EXISTS (SELECT 1 FROM `tabTS Weighbridge Log` w WHERE w.token_number = t.name AND w.tare_weight > 0)
	AND NOT EXISTS (SELECT 1 FROM `tabPurchase Receipt` pr WHERE pr.ts_token = t.name AND pr.docstatus < 2)
	AND EXISTS (SELECT 1 FROM `tabTS Gate Entry` g JOIN `tabPurchase Order` po ON po.name = g.purchase_order
		WHERE g.token_number = t.name AND g.docstatus = 1 AND IFNULL(g.stock_direction, '') != 'Stock OUT'
		  AND po.docstatus = 1
		  AND po.status NOT IN ('Closed', 'Completed') AND po.per_received < 99.5))"""


def _is_kg_uom(uom):
	"""v2.8.9 — UOM normalization helper (predictor non-negotiable #1).

	Normalizes UOM comparison: case-insensitive + whitespace-trim.
	Treats "Kg", "KG", " kg ", "kilogram" variants consistently.
	Use EVERYWHERE UOM is compared in this module.
	"""
	return (uom or "").strip().lower() == "kg"


def _check_read():
	roles = set(frappe.get_roles(frappe.session.user))
	if not (READ_ROLES & roles):
		frappe.throw(_("You do not have access to the Stores Receiving Dashboard."),
					 frappe.PermissionError)


def _check_mutate():
	roles = set(frappe.get_roles(frappe.session.user))
	if not (MUTATE_ROLES & roles):
		frappe.throw(_("You do not have permission to create GRN."),
					 frappe.PermissionError)


def _age_hours(dt):
	if not dt:
		return 0
	try:
		return round(time_diff_in_hours(now_datetime(), dt), 1)
	except Exception:
		return 0


def _get_direct_po_ccs():
	"""Return list of cost centers flagged as Direct PO in active CC Approval Configs."""
	rows = frappe.db.sql("""
		SELECT name FROM `tabTS CC Approval Config`
		WHERE is_active = 1 AND flow_type = %s
	""", (FLOW_TYPE_DIRECT_PO,), as_dict=True)
	return [r["name"] for r in rows]


def _get_inspection_gate_enabled():
	"""Read block_grn_on_inspection_pending from TS Settings — fail-closed.

	Frappe Singles return 0 (not None) for missing Check fields, so
	`getattr(..., 1)` fallback never triggers. We read `tabSingles` directly
	via raw SQL (Singles doctype has no `modified` column so ORM ordering
	fails) and default ON when the row is missing.
	"""
	rows = frappe.db.sql("""
		SELECT value FROM `tabSingles`
		WHERE doctype = 'TS Settings' AND field = 'block_grn_on_inspection_pending'
		LIMIT 1
	""")
	# Missing row → default ON (fail-closed, safer for a security gate)
	if not rows or rows[0][0] is None:
		return True
	return bool(cint(rows[0][0]))


def _inspection_blocks_grn(insp_label, gate_enabled):
	"""v2.59.0 — a Rejected inspection blocks the GRN whatever the setting says,
	as TS Token.create_grn already does; other states only while the gate is on."""
	return insp_label == "Rejected" or (gate_enabled and insp_label not in GRN_ALLOWED_STATES)


def _inspection_gate(token_name):
	"""v2.67.0 — the one GRN gate of all three builders (Section A, Section B and
	the Token form). Throws when the token's inspection blocks the GRN; returns
	the inspection and whether its quantities must be split into the GRN."""
	gate_enabled = _get_inspection_gate_enabled()
	label = _get_inspection_status_label(token_name)
	insp = _get_inspection_doc(token_name) if label not in ("Not Required", "Error") else None
	if insp:
		# L362: read the status through the lock so a decision being saved now counts.
		label = frappe.db.get_value("TS Material Inspection", insp.name, "status", for_update=True) or label

	if _inspection_blocks_grn(label, gate_enabled):
		esc = frappe.utils.escape_html
		name = esc(insp.name) if insp else ""
		who = esc(insp.requester_name or _("the requester")) if insp else ""
		if label == "Rejected":
			msg = _("GRN not allowed — the items were rejected in Material Inspection {0}.").format(name)
		elif label == "On Hold":
			msg = _("GRN not allowed — {0} has put items on hold in Material Inspection {1}. "
				"Ask them to finish the verification.").format(who, name)
		elif label == "Pending Inspection":
			from trustbit_ethanol.ts_gate_entry.doctype.ts_material_inspection.ts_material_inspection import (
				grn_allowed_after,
			)
			msg = _("GRN not allowed yet — {0} has not verified the items (Material Inspection {1}). "
				"If they are still not verified, Stores may create the GRN after {2}.").format(
				who, name, frappe.utils.format_datetime(grn_allowed_after(insp.created_time, insp.purchase_order)))
		else:
			msg = _("GRN blocked — the Material Inspection status '{0}' could not be confirmed. "
				"Contact IT Head.").format(esc(label))
		frappe.throw(msg)

	return {"inspection": insp.name if insp else None, "label": label, "enabled": gate_enabled,
		"fill": bool(gate_enabled and insp and label in ("Approved", "Partially Approved"))}


def _grn_warehouses(po):
	"""(warehouse, accepted_warehouse) for a GRN against this PO.

	TS Settings defaults are used when they belong to the PO's company (BBPL — unchanged).
	For any other company: the PO line's warehouse, then the PO header's Set Warehouse.
	"""
	settings = frappe.get_single("TS Settings")
	warehouse = settings.default_warehouse
	if not warehouse:
		frappe.throw(_("Default Warehouse is not set. Please contact IT Head."))
	if frappe.db.get_value("Warehouse", warehouse, "company") == po.company:
		return warehouse, settings.default_accepted_warehouse

	for wh in [i.warehouse for i in po.items] + [po.set_warehouse]:
		if wh and frappe.db.get_value("Warehouse", wh, "company") == po.company:
			return wh, None
	frappe.throw(_("No warehouse of company {0} found for GRN. Please set the Warehouse on "
		"Purchase Order {1}.").format(po.company, po.name))


def _fill_from_inspection(pr_items, gate, company):
	"""v2.67.0 — split each inspected item's GRN rows into accepted + rejected at
	the share the requester rejected (sum rejected ÷ sum received on the inspection).
	Section B rows carry the declared qty, so the split is exact; weighed rows get
	the same share of the weighed qty. Items not on the inspection are untouched."""
	if not gate or not gate["fill"]:
		return
	share = {}
	for r in frappe.get_all("TS Material Inspection Item", filters={"parent": gate["inspection"]},
			fields=["item_code", "received_qty", "rejected_qty"]):
		got, rej = share.get(r.item_code, (0, 0))
		share[r.item_code] = (got + flt(r.received_qty), rej + flt(r.rejected_qty))

	p = frappe.get_precision("Purchase Receipt Item", "qty")
	rejected_wh = None
	for row in pr_items:
		got, rej = share.get(row["item_code"], (0, 0))
		if not got or not rej:
			continue
		if not rejected_wh:
			rejected_wh = frappe.db.get_value("Warehouse", {"company": company, "is_rejected_warehouse": 1,
				"is_group": 0, "disabled": 0}, "name", order_by="name asc")
			if not rejected_wh:
				frappe.throw(_("Material Inspection {0} rejected part of item {1}, but company {2} has no "
					"rejection warehouse. Ask IT Head to tick 'Is Rejected Warehouse' on the company's "
					"rejection warehouse.").format(gate["inspection"], row["item_code"], company))
		received = flt(row["qty"], p)
		rejected = flt(received * min(rej / got, 1), p)
		row.update({"received_qty": received, "rejected_qty": rejected,
			"qty": flt(received - rejected, p), "rejected_warehouse": rejected_wh})


# ═══════════════════════════════════════════════════════════════════════
#  READ ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist()
def get_dashboard_data():
	"""Single-call endpoint returning all sections + counts."""
	_check_read()
	d = _fetch_section_d_drafts()
	a = _fetch_section_a_tokens()
	b = _fetch_section_b_non_weighing()
	return {
		"d": d,
		"a": a,
		"b": b,
		"counts": {
			"section_d_count": len(d),
			"section_a_count": len(a),
			"section_b_count": len(b),
			"total_pending": len(a) + len(b),
		},
	}


@frappe.whitelist()
def get_section_a_tokens():
	_check_read()
	return _fetch_section_a_tokens()


@frappe.whitelist()
def get_section_b_non_weighing():
	_check_read()
	return _fetch_section_b_non_weighing()


@frappe.whitelist()
def get_section_c_direct_po():
	_check_read()
	return _fetch_section_c_direct_po()


# ═══════════════════════════════════════════════════════════════════════
#  TOKEN SEARCH (v6.2) — read-only lookup for the dashboard search box
# ═══════════════════════════════════════════════════════════════════════

# Token statuses past the receivable window (mirror of the guards inside
# create_grn_for_non_weighing_token).
_TERMINAL_TOKEN_STATUSES = (STATUS_GRN_CREATED, "Exited", "Campus Exited", "Plant Exited", "Cancelled")

# Cap on partial-match results — bounds query cost AND disclosure surface.
_SEARCH_LIMIT = 25


@frappe.whitelist()
def search_token(query=None):
	"""Read-only: find ANY TS Token by number / vehicle / supplier / PO.

	Powers the Stores Receiving Dashboard "search all tokens" fallback. The
	client first filters the already-loaded rows in-page; only when nothing
	matches does it call this to locate a token in ANY state.

	Read-only — performs no writes, so GET is correct (Lesson 175 mandates POST
	only for *mutations*). Page access is gated by _check_read(); each candidate
	is additionally filtered through has_permission so the search never discloses
	a token the caller could not otherwise read (User Permissions honored).
	"""
	_check_read()

	q = (query or "").strip()
	if not q:
		frappe.throw(_("Enter a token number, vehicle, supplier or PO to search."))
	if len(q) > 140:
		frappe.throw(_("Search term is too long."))

	names = []
	match_type = "none"

	# 1) Exact token match first (Token name == token_number).
	if frappe.db.exists("TS Token", q):
		names = [q]
		match_type = "exact"
	else:
		# 2) Parameterized partial match on token # / vehicle. Escape LIKE
		#    wildcards in the user value so '%' / '_' are treated literally
		#    (MariaDB default backslash escape char).
		esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
		like = "%" + esc + "%"
		rows = frappe.db.sql("""
			SELECT t.name
			FROM `tabTS Token` t
			WHERE (t.name LIKE %s OR t.vehicle_number LIKE %s)
			  AND t.docstatus != 2
			ORDER BY t.entry_time DESC
			LIMIT %s
		""", (like, like, _SEARCH_LIMIT + 1), as_dict=True)
		names = [r["name"] for r in rows]
		# 3) Supplier / PO (on TS Gate Entry) — only when token/vehicle found
		#    nothing, to keep the common path a single cheap query.
		if not names:
			ge_rows = frappe.db.sql("""
				SELECT ge.token_number
				FROM `tabTS Gate Entry` ge
				WHERE ge.docstatus = 1
				  AND IFNULL(ge.token_number, '') != ''
				  AND (ge.supplier_name LIKE %s OR ge.purchase_order LIKE %s)
				ORDER BY ge.creation DESC
				LIMIT %s
			""", (like, like, _SEARCH_LIMIT + 1), as_dict=True)
			# de-dup token_numbers preserving order
			seen = set()
			names = [r["token_number"] for r in ge_rows
					 if r["token_number"] not in seen and not seen.add(r["token_number"])]
		if names:
			match_type = "partial"

	# Honor per-document read permission (User Permissions / row-level) — the
	# page gate is not row-level, so filter each candidate explicitly.
	names = [n for n in names if frappe.has_permission("TS Token", "read", doc=n)]

	capped = len(names) > _SEARCH_LIMIT
	names = names[:_SEARCH_LIMIT]

	results = [r for r in (_build_token_search_result(n) for n in names) if r]

	return {
		"query": q,
		"match_type": match_type if results else "none",
		"count": len(results),
		"capped": capped,
		"results": results,
	}


def _build_token_search_result(token_name):
	"""Assemble one result-card payload for a token. Reuses the inspection + age
	helpers and classifies receivability by MIRRORING (never re-implementing)
	the gate conditions of the create_grn_* POST endpoints."""
	tok = frappe.db.get_value("TS Token", token_name,
		["name", "vehicle_number", "status", "purpose", "entry_type",
		 "docstatus", "purchase_receipt", "entry_time"],
		as_dict=True)
	if not tok:
		return None

	ge = frappe.db.get_value("TS Gate Entry",
		{"token_number": tok["name"], "docstatus": 1},
		["name", "purchase_order", "supplier_name", "material_flow", "requires_weighing"],
		as_dict=True) or {}

	insp_label = _get_inspection_status_label(tok["name"])
	verdict = _classify_receivable(tok, ge, insp_label)

	return {
		"token": tok["name"],
		"vehicle": tok.get("vehicle_number") or "",
		"supplier": ge.get("supplier_name") or "",
		"po": ge.get("purchase_order") or "",
		"status": tok.get("status") or "",
		"purpose": tok.get("purpose") or "",
		"inspection_status": insp_label,
		"age_hours": _age_hours(tok.get("entry_time")),
		"receivable": verdict["receivable"],
		"grn_path": verdict["grn_path"],
		"reason": verdict["reason"],
	}


def _classify_receivable(tok, ge, insp_label):
	"""Predict whether a token can have a GRN created, and via which dashboard
	path (A = weighbridge-complete, B = Non-RM no-weighing). MIRRORS the guards
	in create_grn_for_weighed_token / create_grn_for_non_weighing_token so the
	UI shows the right button — the POST endpoints remain the authoritative gate.
	Returns {receivable: bool, grn_path: 'A'|'B'|None, reason: str}."""
	def no(reason):
		return {"receivable": False, "grn_path": None, "reason": reason}

	if (tok.get("entry_type") or "") != "Material":
		return no("Not a Material token — no GRN.")
	if tok.get("docstatus") == 2:
		return no("Token is cancelled.")
	if tok.get("purchase_receipt"):
		return no("Already received — Purchase Receipt {0} exists.".format(tok["purchase_receipt"]))
	if not ge:
		return no("No submitted Gate Entry found for this token.")
	if not ge.get("purchase_order"):
		return no("No Purchase Order linked in the Gate Entry.")

	gate_enabled = _get_inspection_gate_enabled()
	status = tok.get("status") or ""

	# Path A — weighbridge-complete (mirror create_grn_for_weighed_token).
	# v2.30.0: a released-and-exited grain truck is also path-A receivable
	# (mirror of the _released_grain_exit widening — audit finding M3).
	_released = False
	if status in ("Plant Exited", "Campus Exited") and tok.get("name"):
		from trustbit_ethanol.ts_gate_entry.ts_grain_defer import pre_grn_exit_released
		_released = pre_grn_exit_released(tok["name"])
	_exited_weighed = bool(tok.get("name")) and not _released and _exited_weighed_pending(tok["name"])
	if status == STATUS_TARE_WEIGHED or _released or _exited_weighed:
		# v2.67.0 — any token with an inspection is gated (exemption is by item group).
		if _inspection_blocks_grn(insp_label, gate_enabled):
			return no("Inspection is '{0}' — waiting for the requester's verification.".format(insp_label))
		from trustbit_ethanol.ts_gate_entry.ts_grain_quality_grn import waiting_reason
		waiting = waiting_reason(tok.get("name"))
		if waiting:
			return no(waiting)
		if _released:
			return {"receivable": True, "grn_path": "A",
					"reason": "Released to exit before GRN — receive via Grain section (PO link pending)."}
		return {"receivable": True, "grn_path": "A",
				"reason": "Ready to receive (weighbridge complete)."}

	# Path B — Non-RM without weighing (mirror create_grn_for_non_weighing_token).
	# v2.30.0: an approved-exited Non-RM token remains path-B receivable.
	if (ge.get("material_flow") or "") == FLOW_NON_RM and cint(ge.get("requires_weighing") or 0) == 0:
		if status in _TERMINAL_TOKEN_STATUSES and not _released_non_rm_exit(tok):
			return no("Token status '{0}' does not allow GRN creation.".format(status))
		if _inspection_blocks_grn(insp_label, gate_enabled):
			return no("Inspection is '{0}' — waiting for the requester's verification.".format(insp_label))
		return {"receivable": True, "grn_path": "B",
				"reason": "Ready to receive (Non-RM, no weighing)."}

	# Otherwise not in a receivable state from this dashboard.
	if status in _TERMINAL_TOKEN_STATUSES:
		return no("Token status '{0}' — already processed or exited.".format(status))
	return no("Not yet ready (status: '{0}'). Complete the gate / weighbridge flow first.".format(status or "—"))


# ─── Internal fetch helpers (no auth — caller must check) ────────────

def _fetch_section_d_drafts():
	"""Draft PRs created via this dashboard that haven't been submitted yet.

	Shown at the top so users remember to review qty and submit.
	Includes both Section B (ts_non_weighing_grn=1) and Section C
	(ts_direct_po_grn=1) drafts.
	"""
	drafts = frappe.db.sql("""
		SELECT pr.name, pr.supplier_name, pr.posting_date, pr.creation,
		       pr.owner, pr.ts_token, pr.ts_gate_entry,
		       pr.ts_non_weighing_grn, pr.ts_direct_po_grn,
		       pr.ts_stores_dashboard_source, pr.grand_total, pr.currency
		FROM `tabPurchase Receipt` pr
		WHERE pr.docstatus = 0
		  AND (IFNULL(pr.ts_non_weighing_grn, 0) = 1
		       OR IFNULL(pr.ts_direct_po_grn, 0) = 1)
		ORDER BY pr.creation DESC
		LIMIT 100
	""", as_dict=True)

	result = []
	for pr in drafts:
		# Get items for detail pills
		items = frappe.db.get_all("Purchase Receipt Item",
			filters={"parent": pr["name"]},
			fields=["item_code", "item_name", "qty", "uom"],
			order_by="idx")

		# Get linked PO from items
		po_name = frappe.db.get_value("Purchase Receipt Item",
			{"parent": pr["name"]}, "purchase_order") or ""

		source = "Non-RM Token" if pr.get("ts_non_weighing_grn") else "Direct PO"

		result.append({
			"pr": pr["name"],
			"supplier": pr.get("supplier_name") or "",
			"po": po_name,
			"token": pr.get("ts_token") or "",
			"source": source,
			"total": flt(pr.get("grand_total")),
			"currency": pr.get("currency") or "INR",
			"items": items,
			"items_count": len(items),
			"created_by": pr.get("owner") or "",
			"age_hours": _age_hours(pr.get("creation")),
		})
	return result


def _fetch_section_a_tokens():
	tokens = frappe.db.sql("""
		SELECT
			t.name, t.vehicle_number, t.entry_time, t.status, t.purpose
		FROM `tabTS Token` t
		WHERE (t.status = %s OR {exited_weighed})
		  AND t.docstatus != 2
		  AND (t.purchase_receipt IS NULL OR t.purchase_receipt = '')
		  AND t.entry_type = 'Material'
		ORDER BY t.entry_time ASC
		LIMIT 500
	""".format(exited_weighed=_SQL_EXITED_WEIGHED), (STATUS_TARE_WEIGHED,), as_dict=True)

	result = []
	for tok in tokens:
		ge = frappe.db.get_value("TS Gate Entry",
			{"token_number": tok["name"], "docstatus": 1},
			["name", "purchase_order", "supplier_name", "material_flow"],
			as_dict=True) or {}

		# v6.2 — only list tokens that can ACTUALLY be received: mirror the
		# create_grn_for_weighed_token guards (submitted Gate Entry + header PO).
		# Without this, debris tokens (no GE / no PO) render a "Create GRN" button
		# the POST endpoint immediately rejects. Such tokens remain discoverable
		# via the Token Search lookup, which shows the blocking reason.
		if not ge.get("name") or not ge.get("purchase_order"):
			continue

		wb = frappe.db.get_value("TS Weighbridge Log",
			{"token_number": tok["name"]},
			["net_weight"], as_dict=True) or {}

		insp_status = _get_inspection_status_label(tok["name"])

		items = []
		if ge.get("name"):
			items = frappe.db.get_all("TS Gate Entry Item",
				filters={"parent": ge["name"]},
				fields=["item_code", "item_name", "ordered_qty", "uom"])

		result.append({
			"token": tok["name"],
			"vehicle": tok.get("vehicle_number") or "",
			"supplier": ge.get("supplier_name") or "",
			"po": ge.get("purchase_order") or "",
			"material_flow": ge.get("material_flow") or tok.get("purpose") or "",
			"net_weight": flt(wb.get("net_weight")),
			"inspection_status": insp_status,
			"items": items,
			"items_count": len(items),
			"age_hours": _age_hours(tok.get("entry_time")),
			"entry_time": str(tok.get("entry_time") or ""),
		})
	return result


def _fetch_section_b_non_weighing():
	gate_entries = frappe.db.sql("""
		SELECT ge.name, ge.token_number, ge.purchase_order, ge.supplier_name,
		       ge.material_flow, ge.creation
		FROM `tabTS Gate Entry` ge
		WHERE ge.docstatus = 1
		  AND ge.material_flow = %s
		  AND IFNULL(ge.requires_weighing, 0) = 0
		  AND IFNULL(ge.purchase_order, '') != ''
		ORDER BY ge.creation ASC
		LIMIT 500
	""", (FLOW_NON_RM,), as_dict=True)

	result = []
	for ge in gate_entries:
		if not ge.get("token_number"):
			continue
		tok = frappe.db.get_value("TS Token", ge["token_number"],
			["name", "vehicle_number", "status", "purchase_receipt", "docstatus",
			 "entry_time", "non_rm_exit_approved"],
			as_dict=True)
		if not tok:
			continue
		if tok.get("docstatus") == 2:
			continue
		if tok.get("purchase_receipt"):
			continue
		# v2.30.0: a Stores-approved token that exited before its GRN STAYS in
		# this queue ("Exited — GRN pending") until it is received — mirror of
		# Section G's released-grain behaviour (user bug report, 7 Aug 2026).
		if tok.get("status") in (STATUS_GRN_CREATED, "Cancelled"):
			continue
		if (tok.get("status") in _EXITED_TOKEN_STATUSES
				and not cint(tok.get("non_rm_exit_approved") or 0)):
			continue

		insp_status = _get_inspection_status_label(tok["name"])

		items = frappe.db.get_all("TS Gate Entry Item",
			filters={"parent": ge["name"]},
			fields=["item_code", "item_name", "ordered_qty", "uom"])

		result.append({
			"token": tok["name"],
			"gate_entry": ge["name"],
			"vehicle": tok.get("vehicle_number") or "",
			"supplier": ge.get("supplier_name") or "",
			"po": ge.get("purchase_order") or "",
			"status": tok.get("status") or "",
			"exit_approved": cint(tok.get("non_rm_exit_approved") or 0),
			"inspection_status": insp_status,
			"items": items,
			"items_count": len(items),
			"age_hours": _age_hours(tok.get("entry_time") or ge.get("creation")),
			"entry_time": str(tok.get("entry_time") or ge.get("creation") or ""),
		})
	return result


def _get_missing_items_for_po(po_name):
	"""Return list of item_codes referenced on PO that don't exist in Item master.

	Data-integrity check: POs sometimes reference items that were later
	deleted (demo data debris or bad cleanup scripts). make_purchase_receipt
	raises a generic DoesNotExistError in that case.
	"""
	rows = frappe.db.sql("""
		SELECT DISTINCT poi.item_code
		FROM `tabPurchase Order Item` poi
		LEFT JOIN `tabItem` i ON i.name = poi.item_code
		WHERE poi.parent = %s AND i.name IS NULL
	""", (po_name,), as_dict=True)
	return [r["item_code"] for r in rows]


def _fetch_section_c_direct_po():
	direct_ccs = _get_direct_po_ccs()
	if not direct_ccs or not all(isinstance(c, str) for c in direct_ccs):
		return []

	placeholders = ", ".join(["%s"] * len(direct_ccs))
	params = [*direct_ccs]
	# Maize confidentiality (defense-in-depth): hide confidential POs from non-allowed
	# Stores-dashboard viewers even if a maize cost center is ever flagged Direct-PO.
	from trustbit_ethanol.ts_gate_entry.ts_confidential_po import confidential_sql_clause
	conf = confidential_sql_clause("po")
	pos = frappe.db.sql(f"""
		SELECT po.name, po.supplier, po.supplier_name, po.cost_center,
		       po.grand_total, po.currency, po.transaction_date,
		       po.per_received, po.status, po.company
		FROM `tabPurchase Order` po
		WHERE po.docstatus = 1
		  AND IFNULL(po.ts_approval_status, '') = 'Approved'
		  AND po.cost_center IN ({placeholders})
		  AND IFNULL(po.per_received, 0) < 100
		  AND po.status NOT IN ('Closed', 'Completed'){conf}
		ORDER BY po.transaction_date ASC
		LIMIT 500
	""", params, as_dict=True)

	# Exclude POs that already have an un-cancelled PR (catches the
	# draft-PR race: per_received only updates on PR submit, so we check
	# for ANY docstatus<2 PR against the PO).
	result = []
	for po in pos:
		has_pr = frappe.db.sql("""
			SELECT pri.name FROM `tabPurchase Receipt Item` pri
			INNER JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
			WHERE pri.purchase_order = %s AND pr.docstatus < 2
			LIMIT 1
		""", (po["name"],))
		if has_pr:
			continue

		po_items = frappe.db.get_all("Purchase Order Item",
			filters={"parent": po["name"]},
			fields=["item_code", "item_name", "qty", "uom", "rate"],
			order_by="idx")
		missing_items = _get_missing_items_for_po(po["name"])

		result.append({
			"po": po["name"],
			"supplier": po.get("supplier_name") or po.get("supplier") or "",
			"cc": po.get("cost_center") or "",
			"total": flt(po.get("grand_total")),
			"currency": po.get("currency") or "INR",
			"per_received": flt(po.get("per_received")),
			"items_count": len(po_items),
			"items": po_items,
			"missing_items": missing_items,
			"has_missing_items": bool(missing_items),
			"approved_on": str(po.get("transaction_date") or ""),
			"age_hours": _age_hours(po.get("transaction_date")),
		})
	return result


def _get_inspection_status_label(token_name):
	"""Return a short label: Approved / Pending / On Hold / Rejected / Not Required.

	Fails CLOSED on import/lookup errors — returns "Error" which is NOT in
	GRN_ALLOWED_STATES, so a failing inspection module blocks GRN rather
	than silently allowing it.
	"""
	try:
		from trustbit_ethanol.ts_gate_entry.doctype.ts_material_inspection.ts_material_inspection import (
			get_inspection_status_for_token,
		)
	except ImportError as e:
		frappe.log_error(f"Inspection module import failed: {e}",
						 "stores_receiving_api._get_inspection_status_label")
		return "Error"

	try:
		insp = get_inspection_status_for_token(token_name)
	except Exception as e:
		frappe.log_error(f"Inspection lookup failed for {token_name}: {e}",
						 "stores_receiving_api._get_inspection_status_label")
		return "Error"

	if not insp:
		return "Not Required"
	return getattr(insp, "status", None) or (insp.get("status") if isinstance(insp, dict) else None) or "Unknown"


def _get_inspection_doc(token_name):
	"""Return the inspection doc/dict or None. Used for extracting .name for audit."""
	try:
		from trustbit_ethanol.ts_gate_entry.doctype.ts_material_inspection.ts_material_inspection import (
			get_inspection_status_for_token,
		)
		return get_inspection_status_for_token(token_name)
	except Exception:
		return None


# ═══════════════════════════════════════════════════════════════════════
#  MUTATION ENDPOINTS — POST only, gated, idempotent, fail-closed
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist(methods=["POST"])
def create_grn_for_weighed_token(token_name, manual_qty_per_po=None):
	"""Section A action — create Draft PR for a Tare-Weighed token.

	Uses weighbridge net weight (gross − tare) as pre-filled qty, converted
	to PO item UOM. Replicates the logic from the locked Token.create_grn()
	but creates a DRAFT so user can review/edit qty before submitting.
	Does NOT touch the locked ts_token.py create_grn().

	v2.8.9 — `manual_qty_per_po` (optional dict: {po_name: {item_code: qty_float}})
	allows the Stores Receiving dashboard to pass user-entered received qty in the
	PO's UOM for non-KG items (Litre/Quintal/MT etc.). When provided, the KG↔UOM
	conversion lookup is SKIPPED for that (po, item) pair and the manual qty is
	used directly. Backward compatible: default None preserves existing behavior
	for all-KG tokens. See predictor non-negotiables #1 (_is_kg_uom) and #2
	(multi-item per PO dict-of-dict).
	"""
	_check_mutate()

	# Parse manual_qty_per_po — Frappe can deliver JSON-string from JS clients
	if manual_qty_per_po and isinstance(manual_qty_per_po, str):
		try:
			import json
			manual_qty_per_po = json.loads(manual_qty_per_po)
		except (ValueError, TypeError):
			frappe.throw(_("Invalid manual_qty_per_po payload — expected JSON object."))
	if manual_qty_per_po is not None and not isinstance(manual_qty_per_po, dict):
		frappe.throw(_("manual_qty_per_po must be a dict of {po_name: {item_code: qty}}."))

	if not token_name:
		frappe.throw(_("Token name is required"))

	frappe.db.sql("SELECT name FROM `tabTS Token` WHERE name = %s FOR UPDATE", (token_name,))
	token = frappe.get_doc("TS Token", token_name)

	if token.entry_type != "Material":
		frappe.throw(_("Only Material tokens can have GRN created"))
	if token.docstatus == 2:
		frappe.throw(_("Cannot create GRN for a cancelled token"))
	if token.purchase_receipt:
		frappe.throw(_("Purchase Receipt {0} already exists for this token").format(token.purchase_receipt))
	if (token.status != STATUS_TARE_WEIGHED and not _released_grain_exit(token)
			and not _exited_weighed_pending(token.name)):
		frappe.throw(_("Token status must be 'Tare Weighed', currently '{0}'").format(token.status))

	# v2.67.0 — requester-verification gate (any token with an inspection)
	insp_gate = _inspection_gate(token.name)

	# Gate Entry
	gate_entry = frappe.db.get_value("TS Gate Entry",
		{"token_number": token.name, "docstatus": 1},
		["name", "purchase_order", "transporter", "lr_number", "lr_date", "supplier_name"],
		as_dict=True)
	if not gate_entry:
		frappe.throw(_("No submitted Gate Entry found for this token"))
	if not gate_entry.purchase_order:
		frappe.throw(_("No Purchase Order linked in the Gate Entry"))
	refuse_mixed_truck(gate_entry.name, token.name)

	po = frappe.get_doc("Purchase Order", gate_entry.purchase_order)
	po.check_permission("read")
	if po.docstatus != 1:
		frappe.throw(_("Purchase Order {0} is not submitted").format(po.name))

	# Weighbridge net weight
	wb_log = frappe.db.get_value("TS Weighbridge Log",
		{"token_number": token.name},
		["gross_weight", "tare_weight", "net_weight"],
		as_dict=True)
	if not wb_log or not wb_log.net_weight:
		frappe.throw(_("Weighbridge Log with net weight not found. Ensure both gross and tare weights are recorded."))

	# Gate Entry items
	ge_items = frappe.get_all("TS Gate Entry Item",
		filters={"parent": gate_entry["name"]},
		fields=["item_code", "item_name", "ordered_qty", "uom", "purchase_order"])
	if not ge_items:
		frappe.throw(_("No items found in Gate Entry"))

	# Pre-flight item existence check
	missing = [it["item_code"] for it in ge_items if not frappe.db.exists("Item", it["item_code"])]
	if missing:
		frappe.throw(_(
			"Cannot create GRN: the following items are missing from the Item master: {0}. "
			"Please ask IT Head / Item Manager to restore these items."
		).format(", ".join(missing)))

	# Deduction sheet (optional)
	deduction_sheet = frappe.db.get_value("TS Deduction Sheet",
		{"token_number": token.name, "status": "Approved"},
		["name", "net_weight", "net_payable", "total_deduction", "item_rate"],
		as_dict=True)

	warehouse, accepted_warehouse = _grn_warehouses(po)

	net_weight_kg = flt(wb_log.net_weight)

	# v2.14.x — PARTIAL RECEIPT: only build PR lines for items that actually arrived
	# on this truck. KG items are always received (weighbridge weight). Non-KG items
	# are received only when Stores entered a manual qty > 0; blank/zero non-KG items
	# are SKIPPED (no PR line) and stay open on the PO for a future truck/token
	# (multi-token-per-PO is allowed until the PO is 100% received — ts_gate_entry.py).
	received_ge_items = []
	for ge_item in ge_items:
		if _is_kg_uom(ge_item["uom"] or "Kg"):
			received_ge_items.append(ge_item)
		else:
			_mq = ((manual_qty_per_po or {}).get(ge_item["purchase_order"] or po.name) or {}).get(ge_item["item_code"])
			if _mq is not None and flt(_mq) > 0:
				received_ge_items.append(ge_item)
	if not received_ge_items:
		frappe.throw(_("Enter a received quantity greater than zero for at least one item."))

	# Build PR items — use weighbridge net weight, same logic as locked create_grn.
	# Weight is distributed over RECEIVED items only, so a skipped non-KG line never
	# silently shrinks a KG line's weight share (partial-receipt mass-loss guard).
	pr_items = []
	for ge_item in received_ge_items:
		# Weight distribution for multi-item deliveries
		if len(received_ge_items) == 1:
			weight_kg = net_weight_kg
		else:
			total_ordered = sum(flt(i["ordered_qty"]) for i in received_ge_items)
			proportion = flt(ge_item["ordered_qty"]) / total_ordered if total_ordered else 1
			weight_kg = net_weight_kg * proportion

		item_uom = ge_item["uom"] or "Kg"
		item_po_name = ge_item["purchase_order"] or po.name

		# v2.8.9 — UOM normalization + fail-loud on missing conversion/manual qty.
		# Three paths:
		#   (a) KG item: use weighbridge weight directly (existing behavior).
		#   (b) Non-KG + manual qty provided: use as-is, skip density lookup.
		#   (c) Non-KG + no manual qty: FAIL LOUD (was silent KG fallback → ERPNext
		#       rejects later with confusing "UOM must be equal to 'Litre'" error).
		if _is_kg_uom(item_uom):
			received_qty = weight_kg
		else:
			manual_for_po = (manual_qty_per_po or {}).get(item_po_name) or {}
			manual_qty = manual_for_po.get(ge_item["item_code"])
			if manual_qty is not None:
				try:
					received_qty = flt(manual_qty, 3)
				except (ValueError, TypeError):
					frappe.throw(_("Manual qty for item {0} is not a valid number.").format(
						ge_item["item_code"]))
				if received_qty <= 0:
					frappe.throw(_("Manual qty for item {0} must be greater than zero.").format(
						ge_item["item_code"]))
				# item_uom stays as ge_item["uom"] (the PO UOM) — no fallback.
			else:
				conversion_factor = _get_uom_conversion_to_kg(ge_item["item_code"], item_uom)
				if conversion_factor and flt(conversion_factor) > 0:
					received_qty = flt(weight_kg / conversion_factor, 3)
				else:
					frappe.throw(_(
						"Item {0} has PO UOM '{1}' but no KG conversion configured and no "
						"manual qty provided. Stores must use the 'Receive with Custom Qty' "
						"dialog on the Stores Receiving Dashboard to enter received qty in {1}."
					).format(ge_item["item_code"], item_uom))

		po_item = frappe.db.get_value("Purchase Order Item",
			{"parent": item_po_name, "item_code": ge_item["item_code"]},
			["name", "rate", "ts_delivery_location", "ts_item_remark",
			 "material_request", "material_request_item"],
			as_dict=True)

		rate = flt(po_item.rate) if po_item else 0
		if not rate and deduction_sheet and deduction_sheet.item_rate:
			rate = flt(deduction_sheet.item_rate)

		# v2.8.1.2: propagate PO HEADER project to PR item (uniform across rows).
		# Some PO items have project=NULL — ERPNext rejects mixed project values
		# in the same PR. Header-level project is the source of truth.
		item_po_project = frappe.db.get_value("Purchase Order", item_po_name, "project") or po.project or ""
		item_po_cc = frappe.db.get_value("Purchase Order", item_po_name, "cost_center") or po.cost_center

		pr_items.append({
			"item_code": ge_item["item_code"],
			"item_name": ge_item["item_name"],
			"qty": received_qty,
			"uom": item_uom,
			"stock_uom": item_uom,
			"rate": rate,
			"warehouse": accepted_warehouse or warehouse,
			"purchase_order": item_po_name,
			"purchase_order_item": po_item.name if po_item else None,
			"project": item_po_project,
			# Without it ERPNext fills the company default (Main).
			"cost_center": item_po_cc,
			"ts_delivery_location": (po_item.ts_delivery_location if po_item else "") or "",
			"ts_item_remark": (po_item.ts_item_remark if po_item else "") or "",
			# v2.9.8.35 — propagate MR link so MR per_received updates on PR submit.
			# This path bypasses ERPNext's make_purchase_receipt mapper, so we
			# must copy these fields explicitly.
			"material_request": (po_item.material_request if po_item else "") or "",
			"material_request_item": (po_item.material_request_item if po_item else "") or "",
		})

	_fill_from_inspection(pr_items, insp_gate, po.company)

	pr = frappe.get_doc({
		"doctype": "Purchase Receipt",
		"supplier": po.supplier,
		"supplier_name": po.supplier_name,
		"posting_date": getdate(),
		"company": po.company,
		"currency": po.currency,
		"buying_price_list": po.buying_price_list,
		"set_warehouse": warehouse,
		"items": pr_items,
		"ts_token": token.name,
		"ts_gate_entry": gate_entry["name"],
		"lr_no": gate_entry["lr_number"] or "",
		"lr_date": gate_entry["lr_date"],
		"transporter_name": gate_entry["transporter"] or "",
		"ts_stores_dashboard_source": "Section A",
		# v2.8.9 — WB net (kg) audit field for reconciliation when PO UOM is non-KG.
		"ts_wb_net_kg": net_weight_kg,
	})

	# v2.8.1.3: copy missing header fields that ERPNext's make_purchase_receipt
	# mapper would normally propagate (tax template, project, cost center, terms,
	# payment terms, addresses, contact, discount). We build PR programmatically
	# so these need explicit copying. taxes child table also copied below.
	# v2.8.2: `token` passed so RST Number flows through to PR.
	_copy_po_header_fields(pr, po, token)

	frappe.flags.in_stores_dashboard_mutation = True
	try:
		pr.flags.ignore_permissions = True
		pr.insert()
	finally:
		frappe.flags.in_stores_dashboard_mutation = False

	# Link token → PR (hide from Section A), defer status to on_submit hook
	token.db_set({"purchase_receipt": pr.name})

	esc = frappe.utils.escape_html
	try:
		pr.add_comment("Comment",
			_("Created via Stores Receiving Dashboard — Weighed token path. "
			  "Token: {0}. Gate Entry: {1}. Net Weight: {2} Kg. "
			  "Gross: {3} Kg, Tare: {4} Kg. Actor: {5}. "
			  "Draft PR created — please review quantities and submit.").format(
				esc(token.name), esc(gate_entry["name"]),
				net_weight_kg, flt(wb_log.gross_weight), flt(wb_log.tare_weight),
				esc(frappe.session.user),
			))
	except Exception as e:
		frappe.log_error(f"Audit comment failed on PR {pr.name}: {e}",
						 "stores_receiving_api.create_grn_for_weighed_token")

	frappe.db.commit()

	return {"purchase_receipt": pr.name, "docstatus": pr.docstatus}


@frappe.whitelist()
def get_token_uom_summary(token_name):
	"""v2.8.9 — return per-(PO, item) UOM summary so the Stores dashboard JS can
	decide whether to open the manual-qty dialog (any non-KG item → dialog).

	Read-only; gated by READ_ROLES. Returns a list of dicts, one per GE item:
	  {po_name, item_code, item_name, uom, ordered_qty, received_qty_so_far,
	   wb_net_kg, rate}
	plus a sidecar `wb_net_kg` on every row for convenience (same value repeated,
	matching the token's single weighbridge log).
	"""
	_check_read()

	if not token_name:
		frappe.throw(_("Token name is required"))

	token = frappe.db.get_value("TS Token", token_name,
		["name", "docstatus", "status", "purchase_receipt"], as_dict=True)
	if not token:
		frappe.throw(_("Token {0} not found").format(token_name))

	gate_entry = frappe.db.get_value("TS Gate Entry",
		{"token_number": token_name, "docstatus": 1},
		["name", "purchase_order"], as_dict=True)
	if not gate_entry:
		return {"token": token_name, "wb_net_kg": 0, "rows": []}

	wb = frappe.db.get_value("TS Weighbridge Log",
		{"token_number": token_name},
		["net_weight"], as_dict=True) or {}
	wb_net_kg = flt(wb.get("net_weight"))

	ge_items = frappe.db.get_all("TS Gate Entry Item",
		filters={"parent": gate_entry["name"]},
		fields=["item_code", "item_name", "ordered_qty", "uom", "purchase_order"])

	rows = []
	for it in ge_items:
		po_name = it.get("purchase_order") or gate_entry.get("purchase_order") or ""
		po_item = frappe.db.get_value("Purchase Order Item",
			{"parent": po_name, "item_code": it["item_code"]},
			["qty", "received_qty", "rate", "uom"],
			as_dict=True) or {}
		rows.append({
			"po_name": po_name,
			"item_code": it["item_code"],
			"item_name": it.get("item_name") or it["item_code"],
			"uom": it.get("uom") or po_item.get("uom") or "",
			"is_kg": _is_kg_uom(it.get("uom") or po_item.get("uom") or ""),
			"ordered_qty": flt(po_item.get("qty") or it.get("ordered_qty") or 0),
			"received_qty_so_far": flt(po_item.get("received_qty") or 0),
			"rate": flt(po_item.get("rate") or 0),
			"wb_net_kg": wb_net_kg,
		})

	return {
		"token": token_name,
		"wb_net_kg": wb_net_kg,
		"rows": rows,
		"any_non_kg": any(not r["is_kg"] for r in rows),
	}


def _get_uom_conversion_to_kg(item_code, uom):
	"""Get how many KG per 1 unit of the given UOM.

	Standalone version of TSToken._get_uom_conversion_to_kg — duplicated
	because the Token method is locked and instance-bound.
	"""
	if item_code:
		conversions = frappe.get_all("UOM Conversion Detail",
			filters={"parent": item_code},
			fields=["uom", "conversion_factor"])
		conv_map = {c.uom: flt(c.conversion_factor) for c in conversions}
		if uom in conv_map and "Kg" in conv_map:
			kg_factor = conv_map["Kg"]
			if kg_factor > 0:
				return conv_map[uom] / kg_factor

	global_factor = frappe.db.get_value("UOM Conversion Factor",
		{"from_uom": uom, "to_uom": "Kg"}, "value")
	if global_factor and flt(global_factor) > 0:
		return flt(global_factor)

	reverse_factor = frappe.db.get_value("UOM Conversion Factor",
		{"from_uom": "Kg", "to_uom": uom}, "value")
	if reverse_factor and flt(reverse_factor) > 0:
		return 1 / flt(reverse_factor)

	known = {"Quintal": 100, "MT": 1000, "Ton": 1000, "Gram": 0.001}
	return known.get(uom)


@frappe.whitelist(methods=["POST"])
def create_grn_for_non_weighing_token(token_name):
	"""Section B action — create PR for Non-RM no-weighing token.

	Uses PO ordered_qty (not weighbridge net weight).
	Hard-blocks on inspection status unless TS Settings.block_grn_on_inspection_pending is OFF.
	Idempotent via FOR UPDATE lock + purchase_receipt re-check.
	"""
	_check_mutate()

	if not token_name:
		frappe.throw(_("Token name is required"))

	# Lock the token row for update (idempotency against double-click)
	frappe.db.sql("SELECT name FROM `tabTS Token` WHERE name = %s FOR UPDATE", (token_name,))

	token = frappe.get_doc("TS Token", token_name)

	if token.entry_type != "Material":
		frappe.throw(_("Only Material tokens can have GRN created"))
	if token.docstatus == 2:
		frappe.throw(_("Cannot create GRN for a cancelled token"))
	if token.purchase_receipt:
		frappe.throw(_("Purchase Receipt {0} already exists for this token").format(token.purchase_receipt))
	if (token.status in (STATUS_GRN_CREATED, "Exited", "Campus Exited", "Plant Exited", "Cancelled")
			and not _released_non_rm_exit(token)):
		frappe.throw(_("Token status '{0}' does not allow GRN creation").format(token.status))

	# Find linked gate entry (must be Non-RM + not requiring weighing)
	ge_name = frappe.db.get_value("TS Gate Entry",
		{"token_number": token.name, "docstatus": 1},
		"name")
	if not ge_name:
		frappe.throw(_("No submitted Gate Entry found for this token"))
	gate_entry = frappe.get_doc("TS Gate Entry", ge_name)

	if (gate_entry.material_flow or "") != FLOW_NON_RM:
		frappe.throw(_("This action is only for Non-Raw Material gate entries. Use the Token form to create GRN for Raw Material."))
	if cint(gate_entry.get("requires_weighing") or 0) == 1:
		frappe.throw(_("This gate entry requires weighing. Complete weighbridge and use the Token form to create GRN."))

	if not gate_entry.purchase_order:
		frappe.throw(_("No Purchase Order linked in the Gate Entry"))
	refuse_mixed_truck(gate_entry.name, token.name)

	# Load PO — get_doc enforces user read permission via User Permissions.
	# We then explicitly check_permission to be explicit and future-proof.
	po = frappe.get_doc("Purchase Order", gate_entry.purchase_order)
	po.check_permission("read")
	if po.docstatus != 1:
		frappe.throw(_("Purchase Order {0} is not submitted").format(po.name))

	# v2.67.0 — requester-verification gate (fail-closed default ON)
	insp_gate = _inspection_gate(token.name)
	block_on_insp = insp_gate["enabled"]
	insp_label = insp_gate["label"]
	inspection_id = insp_gate["inspection"]

	# Build PR items from Gate Entry Items using ordered_qty
	ge_items = frappe.get_all("TS Gate Entry Item",
		filters={"parent": gate_entry.name},
		fields=["item_code", "item_name", "ordered_qty", "uom", "purchase_order"])

	if not ge_items:
		frappe.throw(_("No items found in Gate Entry"))

	# Pre-flight: verify every item still exists in Item master
	missing = [it["item_code"] for it in ge_items if not frappe.db.exists("Item", it["item_code"])]
	if missing:
		frappe.throw(_(
			"Cannot create GRN: the following items are missing from the Item master: {0}. "
			"Please ask IT Head / Item Manager to restore these items or correct the Purchase Order."
		).format(", ".join(missing)))

	warehouse, accepted_warehouse = _grn_warehouses(po)

	pr_items = []
	for ge_item in ge_items:
		item_po_name = ge_item.purchase_order or po.name
		po_item = frappe.db.get_value("Purchase Order Item",
			{"parent": item_po_name, "item_code": ge_item.item_code},
			["name", "rate", "uom", "stock_uom", "ts_delivery_location", "ts_item_remark",
			 "material_request", "material_request_item"],
			as_dict=True)

		rate = flt(po_item.rate) if po_item else 0
		uom = (po_item.uom if po_item and po_item.uom else ge_item.uom) or "Nos"
		stock_uom = (po_item.stock_uom if po_item and po_item.stock_uom else uom)
		delivery_location = (po_item.ts_delivery_location if po_item else "") or ""
		item_remark = (po_item.ts_item_remark if po_item else "") or ""

		# v2.8.1.2: propagate PO HEADER project (see Section A comment)
		item_po_project = frappe.db.get_value("Purchase Order", item_po_name, "project") or po.project or ""
		item_po_cc = frappe.db.get_value("Purchase Order", item_po_name, "cost_center") or po.cost_center

		pr_items.append({
			"item_code": ge_item.item_code,
			"item_name": ge_item.item_name,
			"qty": flt(ge_item.ordered_qty) or 0,
			"uom": uom,
			"stock_uom": stock_uom,
			"rate": rate,
			"warehouse": accepted_warehouse or warehouse,
			"purchase_order": item_po_name,
			"purchase_order_item": po_item.name if po_item else None,
			"project": item_po_project,
			# Without it ERPNext fills the company default (Main).
			"cost_center": item_po_cc,
			"ts_delivery_location": delivery_location,
			"ts_item_remark": item_remark,
			# v2.9.8.35 — propagate MR link so MR per_received updates on PR submit.
			"material_request": (po_item.material_request if po_item else "") or "",
			"material_request_item": (po_item.material_request_item if po_item else "") or "",
		})

	_fill_from_inspection(pr_items, insp_gate, po.company)

	pr = frappe.get_doc({
		"doctype": "Purchase Receipt",
		"supplier": po.supplier,
		"supplier_name": po.supplier_name,
		"posting_date": getdate(),
		"company": po.company,
		"currency": po.currency,
		"buying_price_list": po.buying_price_list,
		"set_warehouse": warehouse,
		"items": pr_items,
		"ts_token": token.name,
		"ts_gate_entry": gate_entry.name,
		"lr_no": gate_entry.lr_number or "",
		"lr_date": gate_entry.lr_date,
		"transporter_name": gate_entry.transporter or "",
		"ts_non_weighing_grn": 1,
		"ts_stores_dashboard_source": "Section B",
	})

	# v2.8.1.3: copy missing PO header fields (tax template, project, terms, etc.)
	# v2.8.2: `token` passed so RST Number flows through to PR.
	_copy_po_header_fields(pr, po, token)

	# ignore_permissions: caller already validated via _check_mutate() (MUTATE_ROLES)
	# and po.check_permission("read") above; Stores User has PR create via Custom DocPerm.
	# Setting flag for pr_before_save tamper guard to allow audit marker writes.
	frappe.flags.in_stores_dashboard_mutation = True
	try:
		pr.flags.ignore_permissions = True
		pr.insert()
		# NEVER auto-submit — user must review quantities on the PR form first.
	finally:
		frappe.flags.in_stores_dashboard_mutation = False

	# Link token → PR (so Section B hides it), but do NOT set status to
	# "GRN Created" yet. That happens in pr_on_submit_update_token() when
	# user reviews qty and submits the PR.
	token.db_set({"purchase_receipt": pr.name})

	# Audit comment — escape all string fields
	esc = frappe.utils.escape_html
	try:
		override_note = "NO (gate active)" if block_on_insp else "YES (gate disabled)"
		if insp_gate["fill"]:
			override_note += ". Accepted / rejected quantities split per the inspection"
		pr.add_comment("Comment",
			_("Created via Stores Receiving Dashboard — Non-RM no-weighing path. "
			  "Token: {0}. Gate Entry: {1}. Inspection: {2}{3}. "
			  "Inspection gate override: {4}. Actor: {5}. "
			  "Draft PR created — please review quantities and submit.").format(
				esc(token.name), esc(gate_entry.name), esc(insp_label),
				(" ({0})".format(esc(inspection_id)) if inspection_id else ""),
				override_note,
				esc(frappe.session.user),
			))
	except Exception as e:
		frappe.log_error(f"Audit comment failed on PR {pr.name}: {e}",
						 "stores_receiving_api.create_grn_for_non_weighing_token")

	frappe.db.commit()

	return {"purchase_receipt": pr.name, "docstatus": pr.docstatus}


@frappe.whitelist(methods=["POST"])
def create_grn_from_direct_po(po_name):
	"""Section C action — create PR for Approved Direct PO with no token.

	Uses ERPNext standard make_purchase_receipt helper.
	Validates CC is Direct PO, no un-cancelled PR exists (draft-race guard),
	docstatus=1, approval=Approved.
	"""
	_check_mutate()

	if not po_name:
		frappe.throw(_("Purchase Order name is required"))

	# Lock the PO row (idempotency)
	frappe.db.sql("SELECT name FROM `tabPurchase Order` WHERE name = %s FOR UPDATE", (po_name,))

	po = frappe.get_doc("Purchase Order", po_name)
	po.check_permission("read")

	if po.docstatus != 1:
		frappe.throw(_("Purchase Order {0} is not submitted").format(po_name))
	if (getattr(po, "ts_approval_status", None) or "") != "Approved":
		frappe.throw(_("Purchase Order {0} is not approved (status: {1})").format(
			po_name, getattr(po, "ts_approval_status", "")))
	if flt(po.per_received) >= 100:
		frappe.throw(_("Purchase Order {0} is already fully received").format(po_name))
	if po.status in ("Closed", "Completed"):
		frappe.throw(_("Purchase Order is {0} — cannot create GRN").format(po.status))

	# DRAFT-RACE GUARD: per_received only updates on PR submit, so a Draft PR
	# against this PO would be invisible to per_received check. Look for ANY
	# non-cancelled PR linked to this PO.
	existing = frappe.db.sql("""
		SELECT pr.name, pr.docstatus FROM `tabPurchase Receipt Item` pri
		INNER JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
		WHERE pri.purchase_order = %s AND pr.docstatus < 2
		LIMIT 1
	""", (po_name,), as_dict=True)
	if existing:
		frappe.throw(_("A Purchase Receipt ({0}) already exists for {1}. Refresh the dashboard.").format(
			existing[0]["name"], po_name))

	# Validate CC is Direct PO
	from trustbit_ethanol.ts_gate_entry.doctype.ts_cc_approval_config.ts_cc_approval_config import (
		get_cc_config,
	)
	cc_config = get_cc_config(po.cost_center)
	if not cc_config or cc_config.flow_type != FLOW_TYPE_DIRECT_PO:
		frappe.throw(_(
			"Cost Center '{0}' is not configured as Direct PO. "
			"Use the Token / Gate Entry flow for this purchase order."
		).format(po.cost_center or "(none)"))

	# Pre-flight: verify every item on the PO still exists in Item master.
	# make_purchase_receipt would raise an unhelpful 404 otherwise.
	missing = _get_missing_items_for_po(po_name)
	if missing:
		frappe.throw(_(
			"Cannot create GRN: the following items on this Purchase Order are missing from "
			"the Item master: {0}. Please ask IT Head / Item Manager to restore these items "
			"or cancel and re-create this Purchase Order with valid items."
		).format(", ".join(missing)))

	# Build PR via ERPNext helper
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
	pr = make_purchase_receipt(po_name)

	# Stamp audit fields (requires in_stores_dashboard_mutation flag for tamper guard)
	pr.ts_direct_po_grn = 1
	pr.ts_stores_dashboard_source = "Section C"

	frappe.flags.in_stores_dashboard_mutation = True
	try:
		pr.flags.ignore_permissions = True
		pr.insert()
		# NEVER auto-submit — user must review quantities on the PR form first.
	finally:
		frappe.flags.in_stores_dashboard_mutation = False

	# Audit comment — escape user-controlled strings
	esc = frappe.utils.escape_html
	try:
		pr.add_comment("Comment",
			_("Created via Stores Receiving Dashboard — Direct PO path. "
			  "PO: {0}. CC: {1}. Actor: {2}. "
			  "Draft PR created — please review quantities and submit.").format(
				esc(po_name), esc(po.cost_center or ""), esc(frappe.session.user)))
	except Exception as e:
		frappe.log_error(f"Audit comment failed on PR {pr.name}: {e}",
						 "stores_receiving_api.create_grn_from_direct_po")

	frappe.db.commit()

	return {"purchase_receipt": pr.name, "docstatus": pr.docstatus}


# ═══════════════════════════════════════════════════════════════════════
#  PR TAMPER GUARD — Lesson 162 pattern
# ═══════════════════════════════════════════════════════════════════════

_AUDIT_MARKER_FIELDS = ("ts_non_weighing_grn", "ts_direct_po_grn", "ts_stores_dashboard_source")


def pr_before_save_audit_guard(doc, method=None):
	"""Block client tampering of Stores Receiving Dashboard audit markers.

	Fields ts_non_weighing_grn / ts_direct_po_grn / ts_stores_dashboard_source
	must only be written by this API (which sets frappe.flags.in_stores_dashboard_mutation).
	Prevents a user with PR write from forging or stripping audit provenance.
	"""
	# Internal mutation — allow
	if getattr(frappe.flags, "in_stores_dashboard_mutation", False):
		return

	# Admin/SM bypass — allow (for support fixes)
	user_roles = set(frappe.get_roles(frappe.session.user))
	if "Administrator" in user_roles or frappe.session.user == "Administrator":
		return

	# v2.8.11.3 hotfix — amend flow exemption. ERPNext's amend creates a new
	# doc with field values copied from the cancelled source PR (including
	# our audit markers). is_new() is True but amended_from is set. The
	# markers are legitimate — inherited provenance from the original PR,
	# not user-forged. Allow.
	if doc.is_new() and doc.get("amended_from"):
		return

	# New doc: reject if any marker is set (only our API should set these)
	if doc.is_new():
		for f in _AUDIT_MARKER_FIELDS:
			if doc.get(f):
				frappe.throw(_("Field {0} is an audit marker and cannot be set directly.").format(f),
							 frappe.PermissionError)
		return

	# Existing doc: reject if any marker value changed
	for f in _AUDIT_MARKER_FIELDS:
		if doc.has_value_changed(f):
			frappe.throw(_("Field {0} is an audit marker and cannot be modified.").format(f),
						 frappe.PermissionError)


# ═══════════════════════════════════════════════════════════════════════
#  PR LIFECYCLE HOOKS — token status sync on submit/cancel/delete
# ═══════════════════════════════════════════════════════════════════════

def pr_on_submit_update_token(doc, method=None):
	"""When user submits a PR, update the linked TS Token to 'GRN Created'.

	The dashboard creates PRs as Draft. Token status stays unchanged until
	user reviews quantities and clicks Submit on the PR form. This hook
	fires on ALL PR submissions (dashboard-created and manual).
	"""
	token_name = doc.get("ts_token")
	if not token_name:
		return
	if not frappe.db.exists("TS Token", token_name):
		return

	# v2.30.0: never resurrect a RELEASED truck — its late GRN stamps grn_time
	# only; the exited status is terminal. Scoped to the stored release flags
	# (tamper-guarded, permanent): grain pre-GRN release OR the v2.29.12
	# Non-RM exit approval. Every other token keeps the exact pre-v2.30.0
	# behaviour (byte-parity — audit finding M1 + user bug report 7 Aug).
	tok_state = frappe.db.get_value(
		"TS Token", token_name,
		["status", "ts_pre_grn_exit_approved", "non_rm_exit_approved", "purchase_receipt"],
		as_dict=True, ignore=True)
	# v2.80.2: the same holds for a weighed truck G2 let out before its GRN.
	updates = {"grn_time": now_datetime()}
	# A GRN made from the PO for this truck: the first one submitted becomes the truck's GRN.
	if tok_state and not tok_state.purchase_receipt:
		updates["purchase_receipt"] = doc.name
	if not (tok_state and tok_state.status in _EXITED_TOKEN_STATUSES):
		updates["status"] = STATUS_GRN_CREATED
	frappe.db.set_value("TS Token", token_name, updates, update_modified=False)

	from trustbit_ethanol.ts_gate_entry.ts_grain_quality_grn import refresh_deduction_sheet
	refresh_deduction_sheet(doc)


def pr_on_cancel_clear_token(doc, method=None):
	"""When a PR is cancelled, revert the linked TS Token so it can be re-received."""
	token_name = doc.get("ts_token")
	if not token_name:
		return
	if not frappe.db.exists("TS Token", token_name):
		return

	# Only revert if this PR is still the one linked to the token
	current_pr = frappe.db.get_value("TS Token", token_name, "purchase_receipt")
	if current_pr != doc.name:
		return

	# Another submitted GRN of this truck (made from the PO) takes over; the truck stays where it is.
	other = frappe.get_all("Purchase Receipt", filters={"ts_token": token_name, "docstatus": 1,
		"is_return": 0, "name": ["!=", doc.name]}, pluck="name", order_by="creation asc", limit=1)
	if other:
		frappe.db.set_value("TS Token", token_name, "purchase_receipt", other[0], update_modified=False)
		return

	# v2.30.0: a RELEASED truck stays exited — clear the GRN linkage only, so it
	# returns to its queue (Section G for grain, Section B for approved Non-RM,
	# both "Exited — GRN pending").
	# v2.80.2: a WEIGHED exited truck also stays exited and returns to Section A
	# (_SQL_EXITED_WEIGHED). Every other exited token keeps the revert below.
	tok_state = frappe.db.get_value(
		"TS Token", token_name,
		["status", "ts_pre_grn_exit_approved", "non_rm_exit_approved"],
		as_dict=True, ignore=True)
	# v2.85.22: inside Cascade Delete an exited truck always stays exited.
	if (tok_state and tok_state.status in _EXITED_TOKEN_STATUSES
			and (frappe.flags.cascade_delete_mode
				or cint(tok_state.ts_pre_grn_exit_approved)
				or cint(tok_state.non_rm_exit_approved)
				or frappe.db.exists("TS Weighbridge Log", {"token_number": token_name, "tare_weight": [">", 0]}))):
		frappe.db.set_value("TS Token", token_name, {
			"purchase_receipt": "",
			"grn_time": None,
		}, update_modified=False)
		return

	# Find previous status (Non-RM without weighing → "PO Linked" or fallback)
	ge = frappe.db.get_value("TS Gate Entry",
		{"token_number": token_name, "docstatus": 1},
		["requires_weighing", "material_flow"], as_dict=True)

	if ge and ge.material_flow == FLOW_NON_RM and not cint(ge.requires_weighing):
		revert_status = "PO Linked"
	else:
		revert_status = "Tare Weighed"

	frappe.db.set_value("TS Token", token_name, {
		"status": revert_status,
		"purchase_receipt": "",
		"grn_time": None,
	}, update_modified=False)


def pr_after_delete_clear_token(doc, method=None):
	"""When a draft PR is deleted, clear the token reference so it reappears in dashboard.

	Runs on on_trash (before Frappe's link check); a failed delete rolls this back.
	"""
	token_name = doc.get("ts_token")
	if not token_name:
		return
	if not frappe.db.exists("TS Token", token_name):
		return

	current_pr = frappe.db.get_value("TS Token", token_name, "purchase_receipt")
	if current_pr != doc.name:
		return

	frappe.db.set_value("TS Token", token_name, {
		"purchase_receipt": "",
	}, update_modified=False)

	# Grain-deferred truck: the PO was put on the Gate Entry by the grain link step.
	# Take it off again (as unlink_grain_po does) so Stores can link a PO afresh.
	ge_name = frappe.db.get_value(
		"TS Gate Entry", {"token_number": token_name, "docstatus": 1, "ts_po_deferred": 1}, "name"
	)
	if not ge_name:
		return
	ge = frappe.get_doc("TS Gate Entry", ge_name)
	pr_pos = {row.purchase_order for row in doc.get("items") or [] if row.purchase_order}
	if not ge.purchase_order or ge.purchase_order not in pr_pos:
		return
	old_po = ge.purchase_order
	ge.po_list = []
	ge.po_items = []
	ge.purchase_order = None
	ge.supplier_name = None
	ge.flags.ignore_validate_update_after_submit = True
	ge.flags.ignore_permissions = True
	ge.save()
	ge.add_comment("Comment", _("Grain PO {0} unlinked: GRN {1} was deleted by {2}.").format(
		old_po, doc.name, frappe.session.user))
