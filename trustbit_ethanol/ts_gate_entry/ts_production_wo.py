# Copyright (c) 2026, Trustbit Technologies and contributors
# For license information, please see license.txt
#
# TS Production — Work-Order + Job-Card automation engine (Production Logging).
#
# Pure helper module (NO whitelisted endpoints — it is called only from the
# Store-Manager release gate in ts_production_release.py). Every method here was
# proven LIVE on demo on the no-ops BOM (BOM-10-02-0001-015) and the ops BOM
# (BOM-10-02-0001-001, 4 operations / 4 Job Cards).
#
# Verified facts baked in:
#   - Work Order MUST carry company = BOM.company (NOT the global default company),
#     wip + fg (+ scrap) warehouses, planned_start_date, AND a source_warehouse on
#     EVERY required item (BOM rows have a blank source).
#   - On submit, an operations BOM auto-creates one Job Card per operation.
#   - Raw-material RELEASE = "Material Transfer for Manufacture" Stock Entry; built
#     DRAFT (docstatus 0) so the Store Manager is the gate, submitted on approve.
#       * transfer_material_against == "Work Order" -> ONE WO-level transfer.
#       * transfer_material_against == "Job Card"   -> one transfer per Job Card.
#   - Job-Card auto-complete = append ONE time_logs row with
#     completed_qty (+ process_loss_qty) == for_quantity EXACTLY, from_time < to_time,
#     non-overlapping windows, submitted in sequence_id order.
#   - Manufacture SE = make_stock_entry(wo, "Manufacture", qty); WO auto-Completed
#     when produced_qty == qty; close_work_order only if not already Completed.
#
# Idempotency (Lesson 288): callers pre-flight ALL hard checks; every step here is
# re-runnable from a recoverable 'Released' state (skip already-Completed Job Cards,
# skip an already-submitted Manufacture SE) so a Work Order is never half-completed.

import contextlib

import frappe
from frappe import _
from frappe.utils import (flt, cint, now_datetime, add_to_date, get_datetime, getdate,
                          nowdate, escape_html)

RELEASE_PURPOSE = "Material Transfer for Manufacture"


# ─────────────────────────────────────────────────────────────────────────
#  POSTING DATE / TIME FOR BACK-DATED RUNS  (plan v6 §3.2, 14 Sep 2026)
# ─────────────────────────────────────────────────────────────────────────
# ERPNext resets posting_date/time to NOW on every save AND submit unless
# set_posting_time=1 (TransactionBase.validate_posting_time), so every chain Stock
# Entry is stamped explicitly. A run dated today posts at the current time (today's
# behaviour); a past date uses fixed end-of-day slots so release < manufacture <
# surplus on that day, and a successor is never at or before its predecessor
# (+1 s floor, capped at the end of that same day — never rolls to the next day).
_SLOT = {"release": "23:57:00", "manufacture": "23:58:00", "surplus": "23:59:00"}


def norm_time(v):
	"""A run's Run Time as 'HH:MM:SS', or None when blank (the text as given if it is not a time;
	_validate_production_date refuses that on save)."""
	if v is None or not str(v).strip():
		return None
	from frappe.utils import get_time
	try:
		return get_time(str(v).strip()).strftime("%H:%M:%S")
	except Exception:
		return str(v).strip()


def posting_slot(base_date, step, after_se=None, run_time=None, follow=False):
	"""(posting_date, posting_time) for a chain Stock Entry of a run dated base_date.
	run_time (2 Dec 2026) — the run's chosen Run Time fixes the release moment on any date.
	follow — the step posts 1 s after its predecessor (runs with a Run Time)."""
	d = getdate(base_date or nowdate())
	run_time = norm_time(run_time)
	if run_time and step == "release":
		dt = get_datetime("{0} {1}".format(d, run_time))
	elif d >= getdate(nowdate()):
		dt = now_datetime()
	else:
		dt = get_datetime("{0} {1}".format(d, _SLOT[step]))
	if after_se:
		pred = frappe.db.get_value("Stock Entry", after_se,
		                           ["posting_date", "posting_time"], as_dict=True)
		if pred and pred.posting_date:
			floor = get_datetime("{0} {1}".format(getdate(pred.posting_date),
			                                      pred.posting_time or "00:00:00"))
			if follow or dt <= floor:
				cap = get_datetime("{0} 23:59:59.999999".format(getdate(pred.posting_date)))
				dt = min(add_to_date(floor, seconds=1), cap)
	return dt.date(), dt.strftime("%H:%M:%S.%f")


def release_slot(se, base_date, run_time=None):
	"""(posting_date, posting_time) of a run's release Stock Entry. A past-dated run with no
	Run Time posts at 23:57, or 1 s after the latest entry of that day that brought one of its
	materials into the warehouse it takes them from, if that entry is later (2 Dec 2026: a run
	can use what another run of the same day made)."""
	at = posting_slot(base_date, "release", run_time=run_time)
	d = getdate(base_date or nowdate())
	if norm_time(run_time) or d >= getdate(nowdate()):
		return at
	pairs = {(r.item_code, r.s_warehouse) for r in (se.items or []) if r.item_code and r.s_warehouse}
	if not pairs:
		return at
	rows = frappe.db.sql("""
		SELECT item_code, warehouse, MAX(TIMESTAMP(posting_date, posting_time)) AS last_in
		FROM `tabStock Ledger Entry`
		WHERE is_cancelled = 0 AND actual_qty > 0 AND posting_date = %(d)s
		  AND voucher_no != %(se)s
		  AND item_code IN %(items)s AND warehouse IN %(whs)s
		GROUP BY item_code, warehouse""",
		{"d": d, "se": se.name or "", "items": tuple({p[0] for p in pairs}),
		 "whs": tuple({p[1] for p in pairs})}, as_dict=True)
	last = max((get_datetime(r.last_in) for r in rows if (r.item_code, r.warehouse) in pairs),
	           default=None)
	dt = get_datetime("{0} {1}".format(at[0], at[1]))
	if last and last >= dt:
		dt = min(add_to_date(last, seconds=1), get_datetime("{0} 23:59:59.999999".format(d)))
	return dt.date(), dt.strftime("%H:%M:%S.%f")


def stamp_posting(se, base_date, step, after_se=None, run_time=None, follow=False):
	"""Fix a Stock Entry's posting datetime so ERPNext keeps it through save + submit."""
	se.set_posting_time = 1
	se.posting_date, se.posting_time = posting_slot(base_date, step, after_se,
	                                                run_time=run_time, follow=follow)


def stamp_after(se, step, after_se, follow=False):
	"""Stamp a successor from its STORED predecessor Stock Entry (never re-reads the
	run). A predecessor without set_posting_time (pre-deploy draft, Multiple flow)
	leaves the successor untouched — today's behaviour, byte-identical."""
	pred = frappe.db.get_value("Stock Entry", after_se,
	                           ["posting_date", "set_posting_time"], as_dict=True)
	if not pred or not cint(pred.set_posting_time):
		return False
	stamp_posting(se, pred.posting_date, step, after_se, follow=follow)
	return True


# ─────────────────────────────────────────────────────────────────────────
#  COST CENTRE RESOLUTION  (v2.21 UAT fix ② — department-wise via category)
# ─────────────────────────────────────────────────────────────────────────

def bom_config(bom, flow_type="Single"):
	"""Per-BOM release override (TS Settings child table `ts_production_bom_configs`,
	v2.41). SINGLE FLOW ONLY — Multiple/Connector runs and dept callers (no `bom` key /
	flow_type "Multiple") get the empty dict, reducing every caller's chain to its
	pre-v2.41 text. Reads the child table via frappe.db (NOT get_doc): the valuation
	preflight runs as the real user before system_session and Operators lack
	TS Settings read permission (L168)."""
	empty = {"source_warehouse": None, "cost_center": None,
	         "releaser_user": None, "releaser_role": None}
	if not bom or (flow_type or "Single") != "Single":
		return empty
	row = frappe.db.get_value(
		"TS Production BOM Config",
		{"parent": "TS Settings", "parentfield": "ts_production_bom_configs", "bom": bom},
		["source_warehouse", "cost_center", "releaser_user", "releaser_role"],
		as_dict=True, order_by="idx asc")
	if not row:
		return empty
	return {"source_warehouse": row.source_warehouse or None,
	        "cost_center": row.cost_center or None,
	        "releaser_user": row.releaser_user or None,
	        "releaser_role": row.releaser_role or None}


def _item_config_cost_center(bom, flow_type="Single"):
	"""Cost centre of the same item's row in the BOM-wise table, for a BOM that has no
	row of its own (a revised BOM gets a new name). Cost centre ONLY: the source
	warehouse and the releaser stay per BOM. Same company; the newest BOM's row wins; a
	row left blank on purpose is respected. Single flow only, like bom_config."""
	if not bom or (flow_type or "Single") != "Single":
		return None
	row = frappe.db.sql("""
		SELECT c.cost_center FROM `tabBOM` b
		JOIN `tabBOM` o ON o.item = b.item AND o.company = b.company
		JOIN `tabTS Production BOM Config` c ON c.bom = o.name
		     AND c.parent = 'TS Settings' AND c.parentfield = 'ts_production_bom_configs'
		JOIN `tabCost Center` cc ON cc.name = c.cost_center
		     AND cc.disabled = 0 AND cc.is_group = 0 AND cc.company = b.company
		WHERE b.name = %(bom)s AND NOT EXISTS (
			SELECT 1 FROM `tabTS Production BOM Config` x WHERE x.bom = b.name
			AND x.parent = 'TS Settings' AND x.parentfield = 'ts_production_bom_configs')
		ORDER BY o.creation DESC, c.idx LIMIT 1""", {"bom": bom})
	return row[0][0] if row else None


def resolve_production_cost_center(pe):
	"""The authoritative cost centre for a production run's Stock Entries.

	Department-wise (user decision): the run's main TS Production BOM Category
	carries a `cost_center`. Resolution order:
	  0. the per-BOM config row on TS Settings (v2.41, Single flow only); a BOM with
	     no row takes the cost centre of the same item's newest row;
	  1. the connector's main (is_production=1) category cost_center;
	  2. any active category whose BOM output item == the run's production item;
	  3. TS Settings.ts_production_mr_cost_center (the existing MR fallback);
	  4. the company's default cost centre.
	Returns a cost-centre name (may be the company default) or None if even that
	is unset — callers leave the SE row's own default in that case."""
	# 0) per-BOM config (needs pe.bom + pe.flow_type in the caller's field list)
	cc = bom_config(getattr(pe, "bom", None),
	                getattr(pe, "flow_type", None) or "Single")["cost_center"]
	if not cc:
		cc = _item_config_cost_center(getattr(pe, "bom", None), getattr(pe, "flow_type", None))
	# 1) connector main category — must not clobber step 0 (unreachable together
	# today: bom_connector is Multiple-only; belt-and-suspenders for desk/DB edits)
	conn = getattr(pe, "bom_connector", None)
	if not cc and conn:
		main_cat = frappe.db.get_value("TS BOM Connector", conn, "main_category")
		if main_cat:
			cc = frappe.db.get_value("TS Production BOM Category", main_cat, "cost_center")
	# 2) category whose BOM matches the run's item. A category has no BOM of its
	# own — the item -> category link is an active connector whose main BOM makes
	# this item (same main_category as step 1). No match falls through, never to
	# "the first production category" (that charged every run to one department).
	if not cc and getattr(pe, "production_item", None):
		row = frappe.db.sql("""
			SELECT cat.cost_center FROM `tabTS BOM Connector` con
			JOIN `tabBOM` b ON b.name = con.main_bom
			JOIN `tabTS Production BOM Category` cat ON cat.name = con.main_category
			WHERE con.active = 1 AND cat.active = 1
			  AND b.item = %s AND IFNULL(cat.cost_center, '') != ''
			ORDER BY con.creation LIMIT 1""", pe.production_item)
		if row:
			cc = row[0][0]
	# 3) the existing MR cost-centre setting
	if not cc:
		cc = frappe.db.get_single_value("TS Settings", "ts_production_mr_cost_center")
	# 4) company default
	if not cc and getattr(pe, "company", None):
		cc = frappe.get_cached_value("Company", pe.company, "cost_center")
	return cc or None


def apply_cost_center_to_se(se, cost_center):
	"""Force the resolved cost centre onto every Stock Entry row (authoritative
	header->rows, same discipline as the Material Issue fix, L301-304)."""
	if not cost_center:
		return
	for row in (se.items or []):
		row.cost_center = cost_center


# ─────────────────────────────────────────────────────────────────────────
#  BOM ATTRIBUTES (read up-front — drive the branching)
# ─────────────────────────────────────────────────────────────────────────

def read_bom_attrs(bom_name):
	"""Return {company, with_operations, transfer_material_against} for a BOM.
	Used to capture bom_with_operations + bom_transfer_material_against at draft."""
	row = frappe.db.get_value(
		"BOM", bom_name,
		["company", "with_operations", "transfer_material_against"],
		as_dict=True,
	) or {}
	return {
		"company": row.get("company"),
		"with_operations": cint(row.get("with_operations")),
		"transfer_material_against": row.get("transfer_material_against") or "Work Order",
	}


# ─────────────────────────────────────────────────────────────────────────
#  STEP 3-4 — CREATE + SUBMIT WORK ORDER
# ─────────────────────────────────────────────────────────────────────────

def create_and_submit_work_order(pe, settings, skip_transfer=0):
	"""Build + submit a Work Order for a TS Production Entry. Returns the WO name.

	pe       : the TS Production Entry document
	settings : dict from ts_production_api._get_settings()
	skip_transfer: 1 for the Multiple flow (Phase D) — its raw material reaches WIP
	    via the auto-Material-Request's plain Material Transfer SE, which does NOT
	    count toward WO.material_transferred_for_manufacture; skip_transfer lets the
	    Manufacture SE post without transfer records (consumption is forced from WIP
	    by the distribution builder). Single flow stays 0 (unchanged).

	CRITICAL: company = BOM.company (verified blocker #1); per-item source_warehouse
	is assigned from the PE material row, else the release-source default, else WIP
	(verified blocker #2). required_items are overwritten from the PM's edited PE
	materials (drops PM-removed lines) — this honors the RELEASE only; the BOM still
	governs Manufacture-SE consumption (decision 2).
	"""
	bom = frappe.get_doc("BOM", pe.bom)
	company = bom.company  # NEVER the global default (verified)
	wip = settings.get("wip_warehouse")
	fg = settings.get("fg_warehouse")
	scrap = settings.get("byproduct_warehouse")
	# v2.41 — a BOM listed in TS Settings' per-BOM config releases from ITS warehouse
	cfg = bom_config(pe.bom, getattr(pe, "flow_type", None) or "Single")
	src_default = cfg["source_warehouse"] or settings.get("release_source_warehouse") or wip

	qty = flt(pe.actual_produced_qty)
	if qty <= 0:
		frappe.throw(_("Actual Produced Qty must be greater than zero to create a Work Order."))
	if not wip or not fg:
		frappe.throw(_("Configure the WIP and Finished-Goods warehouses in TS Settings first."),
					 title=_("Production Warehouses Not Set"))

	wo = frappe.new_doc("Work Order")
	wo.production_item = bom.item
	wo.bom_no = bom.name
	wo.company = company
	wo.qty = qty
	wo.fg_warehouse = fg
	wo.wip_warehouse = wip
	if scrap:
		wo.scrap_warehouse = scrap
	wo.use_multi_level_bom = 0
	wo.skip_transfer = cint(skip_transfer)
	# verified prerequisite; a back-dated run starts on its Production Date (cosmetic —
	# actual start/end derive natively from the stamped Stock Entries)
	# (Single runs only — the locked Multiple flow stays unchanged in v1)
	_pd = getattr(pe, "posting_date", None)
	_single = (getattr(pe, "flow_type", None) or "Single") != "Multiple"
	wo.planned_start_date = (get_datetime("{0} 00:00:00".format(getdate(_pd)))
	                         if _single and _pd and getdate(_pd) < getdate(nowdate()) else now_datetime())

	# Pull the operation/required-item structure from the BOM.
	if hasattr(wo, "set_work_order_operations"):
		wo.set_work_order_operations()
	wo.set_required_items()

	# Assign a source warehouse on EVERY required item (BOM rows are blank) and, if
	# the PM edited/removed material lines, mirror those edits onto the WO so the
	# RELEASE reflects the PM's request. PM-removed items are dropped from the WO.
	# Aggregate by item_code: a real client BOM can list the SAME item on two rows (e.g.
	# Formaldehyde twice on the RS BOM). The WO consolidates duplicates into ONE required
	# row, so mirror the SUM of the PM's actuals, not last-row-wins (22 Jul). frappe._dict
	# keeps the downstream `.actual_qty` / `.source_warehouse` attribute access working.
	pe_mat = {}
	for row in (pe.materials or []):
		if row.item_code and flt(row.actual_qty) > 0:
			agg = pe_mat.get(row.item_code)
			if agg is not None:
				agg.actual_qty = flt(agg.actual_qty) + flt(row.actual_qty)
			else:
				pe_mat[row.item_code] = frappe._dict(
					actual_qty=flt(row.actual_qty), source_warehouse=row.source_warehouse)
	keep = []
	for ri in (wo.required_items or []):
		pe_row = pe_mat.get(ri.item_code)
		if pe_mat and pe_row is None:
			# PM removed this line from the release request — drop it from the WO.
			continue
		if pe_row is not None:
			ri.required_qty = flt(pe_row.actual_qty)
			# Release always sources from the configured release warehouse (Stores);
			# the PM edits qty / removes lines, NOT the source warehouse. (pe_row.source
			# is a fetch_bom_standard artifact = wip, which must NOT drive the release.)
			ri.source_warehouse = src_default or pe_row.source_warehouse
		else:
			ri.source_warehouse = src_default or ri.source_warehouse
		keep.append(ri)
	if pe_mat:
		wo.required_items = keep

	wo.flags.ignore_permissions = True
	wo.insert()
	wo.submit()  # ops BOM -> Job Cards auto-create here
	# 20 Jul (team finding): WO.validate() re-normalizes required_items back to
	# BOM-scaled on insert, so the PM edits above were LOST for CONSUMPTION — the
	# Manufacture consumed BOM std (10) even when the PM entered 8/12. Mirror the
	# PM's actuals back via db_set (the proven dept-release _mirror_actuals
	# pattern; make_stock_entry reads DB values) so consumption = PM ACTUALS.
	if pe_mat:
		for ri in frappe.get_all("Work Order Item", filters={"parent": wo.name},
		                         fields=["name", "item_code"], limit=0):
			row = pe_mat.get(ri.item_code)
			if row is not None and flt(row.actual_qty) > 0:
				frappe.db.set_value("Work Order Item", ri.name,
				                    "required_qty", flt(row.actual_qty),
				                    update_modified=False)
	return wo.name


# ─────────────────────────────────────────────────────────────────────────
#  STEP 5 — BUILD DRAFT RELEASE SE (Material Transfer for Manufacture)
# ─────────────────────────────────────────────────────────────────────────

def build_draft_release_se(wo_name, settings, pe=None):
	"""Build the DRAFT raw-material release Stock Entry(ies) for a submitted WO.
	Returns the Stock Entry name (docstatus 0). Branches on transfer_material_against.

	Built DRAFT so the Store Manager is the submission gate (Pattern C).

	DECISION 2: the PM's EDITED material lines drive the RELEASE quantity. The WO
	required_items get re-normalized back to BOM-1x by Work Order.validate() on
	insert(), so the in-memory override there is lost — we instead apply the PM's
	actual_qty to the release Stock-Entry rows DIRECTLY here, and drop PM-removed
	lines. This is what makes over-release (-> surplus -> auto-return) actually work."""
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	wo = frappe.get_doc("Work Order", wo_name)
	# v2.41 — same per-BOM override the WO builder used (pe absent => empty config)
	cfg = (bom_config(getattr(pe, "bom", None), getattr(pe, "flow_type", None) or "Single")
	       if pe is not None else {"source_warehouse": None, "cost_center": None})
	src_default = (cfg["source_warehouse"]
	               or settings.get("release_source_warehouse") or settings.get("wip_warehouse"))

	# SUM duplicates (same item on 2+ BOM rows) so the RELEASE transfers the same total
	# the WO consolidates + consumes — last-row-wins here would under-transfer to WIP and
	# starve the Manufacture (22 Jul, matches the create_and_submit_work_order aggregation).
	pm_qty = {}
	if pe is not None:
		for r in (pe.materials or []):
			if r.item_code and flt(r.actual_qty) > 0:
				pm_qty[r.item_code] = pm_qty.get(r.item_code, 0.0) + flt(r.actual_qty)

	def _assign_sources(se):
		kept = []
		for row in se.items:
			if pm_qty:
				if row.item_code not in pm_qty:
					continue  # PM removed this material from the release request
				cf = flt(row.conversion_factor) or 1.0
				row.qty = pm_qty[row.item_code]
				row.transfer_qty = flt(row.qty) * cf
			if not row.s_warehouse:
				row.s_warehouse = src_default
			kept.append(row)
		if pm_qty:
			se.items = kept
		# v2.21 ② department-wise cost centre on every release row
		if pe is not None:
			apply_cost_center_to_se(se, resolve_production_cost_center(pe))
			# v6 — the DRAFT carries the run's Production Date so dept-slot re-saves
			# and the Store Manager's submit keep it (re-stamped at approval)
			stamp_posting(se, getattr(pe, "posting_date", None), "release",
			              run_time=getattr(pe, "run_time", None))
		se.flags.ignore_permissions = True
		se.insert()  # DRAFT — docstatus 0
		return se.name

	# Both transfer modes are covered by ONE WO-level "Material Transfer for Manufacture"
	# Stock Entry that includes every required item — the Store Manager submits it once.
	# For tma == "Work Order" the Job Cards carry no items, so a WO-level transfer is the
	# only path. For tma == "Job Card", ERPNext's make_stock_entry still maps every
	# required item (the per-card for_quantity is satisfied once the WO-level transfer is
	# submitted), and the reference ops BOMs all use tma == "Work Order".
	se = frappe.get_doc(make_stock_entry(wo_name, RELEASE_PURPOSE, flt(wo.qty)))
	return _assign_sources(se)


@contextlib.contextmanager
def system_session():
	"""Run the automated completion chain's privileged ERPNext-doc operations as
	Administrator, restoring the real user in finally (Lesson 176-style).

	The chain is AUTHORIZED upstream at the Store-Manager approval gate
	(approve_release / complete_released_production enforce role + has_permission +
	separation-of-duties). The docs it then drives — Work Order, Job Card, Stock
	Entry and, via Stock Entry.on_submit, the NESTED Project cost roll-up
	(update_cost_in_project -> Project.save) — each enforce their OWN doctype
	permissions, which a Stores Manager does not hold. In Frappe v15 a nested doc's
	permission check honors neither the parent's doc-level nor the global
	ignore_permissions flag (only the doc's own flag / the Administrator bypass), so
	the only reliable lever is to act AS Administrator for the mechanical steps. The
	caller writes its audit fields (released_by / posted_by = the real actor) OUTSIDE
	this block, so attribution is preserved."""
	if frappe.session.user == "Administrator":
		# Already elevated (e.g. the _is_admin recovery path) — true no-op so nesting
		# can never restore the wrong user.
		yield
		return
	prev_user = frappe.session.user
	# frappe.set_user (v15) ALSO overwrites session.sid with the USERNAME and wipes
	# session.data — in a web request that corrupts the live session record if the
	# worker dies mid-block (seen 9 Jul: a supervisor restart mid-request left a
	# session that 417'd every visit, even incognito, until the hourly sweep).
	# Snapshot and restore the trampled fields so the session survives intact.
	prev_sid = frappe.session.get("sid")
	prev_data = frappe.session.get("data")
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(prev_user)
		if prev_sid is not None:
			frappe.session["sid"] = prev_sid
		if prev_data is not None:
			frappe.session["data"] = prev_data


def _auto_qi_for_se(se):
	"""Clear the BOM-level QC gate on an automated Stock Entry.

	When a BOM carries inspection_required=1, ERPNext copies it onto the WO's Stock
	Entries and then BLOCKS the submit until EVERY inward row (t_warehouse, non-scrap)
	has a submitted, Accepted Quality Inspection (controllers/stock_controller.py).
	This automated flow has no manual QC step, so we auto-create + auto-accept one QI
	per such row — from the item's QI template, else the BOM's — force-accepting every
	reading (manual_inspection skips the min/max auto-evaluation) and linking it back.
	Uses native `Quality Inspection` only (NOT the app's hooked `TS Quality Inspection`).
	Idempotent: rows that already carry a QI are skipped. Returns the QI names made."""
	if not se.get("inspection_required"):
		return []
	bom_no = se.get("bom_no")
	if not bom_no and se.get("work_order"):
		bom_no = frappe.db.get_value("Work Order", se.work_order, "bom_no")
	bom_tmpl = frappe.db.get_value("BOM", bom_no, "quality_inspection_template") if bom_no else None

	made = []
	for row in se.items:
		# Mirror ERPNext's gate: only INWARD, non-scrap rows missing a QI need one.
		if not row.t_warehouse or row.get("is_scrap_item") or row.quality_inspection:
			continue
		tmpl = frappe.db.get_value("Item", row.item_code, "quality_inspection_template") or bom_tmpl
		qi = frappe.new_doc("Quality Inspection")
		qi.update({
			"inspection_type": "Incoming",
			"reference_type": "Stock Entry",
			"reference_name": se.name,
			"item_code": row.item_code,
			"sample_size": flt(row.qty) or 1.0,
			"report_date": se.posting_date if cint(se.get("set_posting_time")) else frappe.utils.nowdate(),
			"inspected_by": frappe.session.user,
		})
		if tmpl:
			qi.quality_inspection_template = tmpl
			qi.get_item_specification_details()
			for rd in qi.readings:
				rd.manual_inspection = 1  # skip auto min/max evaluation -> keep Accepted
				rd.status = "Accepted"
		qi.status = "Accepted"
		qi.flags.ignore_permissions = True
		qi.insert(ignore_permissions=True)
		qi.submit()
		# Link row -> QI in the DB (what the submit gate checks). QI.on_submit also
		# back-references the SE row, bumping its timestamp, so we reload below.
		frappe.db.set_value("Stock Entry Detail", row.name, "quality_inspection",
							qi.name, update_modified=False)
		made.append(qi.name)
	if made:
		se.reload()  # refresh: QI submits bumped the SE timestamp + linked the rows
	return made


def submit_release_se(se_name, base_date=None, run_time=None):
	"""Submit the DRAFT release SE (Store-Manager approve step). WO -> In Process."""
	se = frappe.get_doc("Stock Entry", se_name)
	if se.docstatus == 0:
		_auto_qi_for_se(se)  # auto-accept QI per inward row when the BOM requires it
		# v6 — re-stamp at approval (after the QI reload): a run dated today posts at
		# the approval time, after any same-day GRN; a past date lands on D 23:57.
		# base_date = the run's locked Production Date (the draft's own date is desk-editable).
		if base_date:
			se.set_posting_time = 1
			se.posting_date, se.posting_time = release_slot(se, base_date, run_time)
		elif cint(se.get("set_posting_time")):
			se.posting_date, se.posting_time = release_slot(se, se.posting_date, run_time)
		se.flags.ignore_permissions = True
		_submit_from_page(se)  # caller runs this inside system_session() (Administrator)
	return se.name


def _submit_from_page(se):
	"""Submit a run's Work Order entry as Production Logging itself — the only caller
	assert_posted_by_production_logging() lets through. The flag never outlives the call."""
	frappe.flags.ts_production_posting = True
	try:
		se.submit()
	finally:
		frappe.flags.ts_production_posting = False


def assert_posted_by_production_logging(se):
	"""Stock Entry before_submit (13 Nov) — the two Work Order entries of a Single-flow
	run (release = material into WIP, Manufacture = consumption + output) are posted by
	the Production Logging buttons only. Submitted from the Stock Entry / Work Order form
	the release skips the department releases, the releaser and the stock check and
	leaves the run parked at 'Pending Stores Release'; a form-built Manufacture entry does
	not follow the Production Manager's kept lines. Multiple-flow runs post their own.
	ERPNext's "Material Consumption for Manufacture" entry is refused the same way: it
	uses up the run's raw material in WIP, so the page's Manufacture entry has nothing
	left to consume and the run can never be completed (demo, PROD-2026-00940)."""
	if (se.get("purpose") not in (RELEASE_PURPOSE, "Manufacture",
	                              "Material Consumption for Manufacture")
			or not se.get("work_order") or frappe.flags.ts_production_posting):
		return
	for run in frappe.get_all("TS Production Entry", filters={"work_order": se.work_order},
	                          fields=["name", "flow_type"], limit=5):
		if (run.flow_type or "Single") != "Multiple":
			frappe.throw(
				_("Stock Entry {0} belongs to Production {1}. Post it from the Production "
				  "Logging page (Release / Complete) — it cannot be submitted from this "
				  "form.").format(escape_html(se.get("name") or ""), escape_html(run.name)),
				title=_("Use Production Logging"))


def released_value(se_name):
	"""Total value of raw material released to WIP (for WIP reconciliation)."""
	se = frappe.get_doc("Stock Entry", se_name)
	return flt(sum(flt(r.amount) for r in (se.items or [])))


# ─────────────────────────────────────────────────────────────────────────
#  STEP 7a — AUTO-COMPLETE JOB CARDS (operations BOMs)
# ─────────────────────────────────────────────────────────────────────────

def _free_job_card_slot(jc, start):
	"""`start` if the card's workstation is free for the 30-minute completing log, else
	the latest earlier start that ERPNext's own overlap check accepts.

	The log is stamped an hour back from "now", so a second run of the same BOM completed
	within half an hour asked for the slot the first run's card already held, and ERPNext
	refused the save: "From Time and To Time of … is overlapping with …" (demo 13 Nov,
	PROD-2026-00940 and 00944). A pending run's scheduled slot collides the same way."""
	for _i in range(100):
		hit = jc.get_overlap_for(frappe._dict(
			from_time=start, to_time=add_to_date(start, minutes=30), parent=jc.name))
		if not hit or not hit.get("from_time"):
			break
		start = add_to_date(get_datetime(hit.get("from_time")), minutes=-35)
	return start


def auto_complete_job_cards(wo_name, free_slot=False):
	"""Auto-complete every Open Job Card of a Work Order, in sequence_id order.

	VERIFIED approach: append ONE time_logs row per card with
	completed_qty (+ process_loss_qty) == for_quantity EXACTLY, from_time < to_time,
	non-overlapping windows across cards (staggered) -> save -> submit.

	Idempotent: a Job Card already Completed is skipped; only appends a time log when
	total_completed_qty < for_quantity. Capacity OverlapError fallback ladder per
	Risk #4 (stagger windows; LAST resort = temporary disable_capacity_planning,
	reverted in try/finally).

	free_slot (13 Nov, Single flow): move a card's log back to a free slot when its
	workstation is already taken at that time. False -> exactly as before."""
	job_cards = frappe.get_all(
		"Job Card",
		filters={"work_order": wo_name},
		fields=["name", "sequence_id", "creation"],
		order_by="sequence_id asc, creation asc",
	)
	if not job_cards:
		return 0  # no-ops BOM — nothing to do

	completed = 0
	# Staggered, non-overlapping 30-minute windows; start an hour ago so to_time < now.
	cursor = add_to_date(now_datetime(), hours=-1)
	for jc_row in job_cards:
		jc = frappe.get_doc("Job Card", jc_row["name"])
		if jc.docstatus == 1 or jc.status == "Completed":
			# Advance the cursor so subsequent windows stay non-overlapping.
			cursor = add_to_date(cursor, minutes=35)
			continue

		for_qty = flt(jc.for_quantity)
		already = flt(jc.total_completed_qty)
		loss = flt(jc.process_loss_qty)
		remaining = for_qty - already - loss
		if remaining > 0:
			from_time = _free_job_card_slot(jc, cursor) if free_slot else cursor
			to_time = add_to_date(from_time, minutes=30)
			jc.append("time_logs", {
				"from_time": from_time,
				"to_time": to_time,
				"completed_qty": remaining,  # completed + loss == for_quantity exactly
			})
			cursor = add_to_date(to_time, minutes=5)  # gap so the next card never overlaps
			jc.flags.ignore_permissions = True
			jc.save()

		_submit_job_card_with_capacity_fallback(jc.name)
		completed += 1

	return completed


def _submit_job_card_with_capacity_fallback(jc_name):
	"""Submit a Job Card; on a capacity/overlap error, retry with staggered windows,
	then as a LAST resort temporarily disable capacity planning (reverted)."""
	jc = frappe.get_doc("Job Card", jc_name)
	if jc.docstatus == 1:
		return
	jc.flags.ignore_permissions = True
	try:
		jc.submit()
		return
	except Exception as e:
		msg = str(e).lower()
		is_capacity = ("overlap" in msg) or ("capacity" in msg) or ("workstation" in msg)
		if not is_capacity:
			raise

	# Retry 1 — push the time window further back so it cannot overlap a neighbour.
	try:
		jc.reload()
		if jc.time_logs:
			tl = jc.time_logs[-1]
			new_from = add_to_date(get_datetime(tl.from_time), hours=-6)
			tl.from_time = new_from
			tl.to_time = add_to_date(new_from, minutes=30)
			jc.flags.ignore_permissions = True
			jc.save()
		jc.submit()
		return
	except Exception as e2:
		msg2 = str(e2).lower()
		if not (("overlap" in msg2) or ("capacity" in msg2) or ("workstation" in msg2)):
			raise

	# LAST resort — temporarily disable capacity planning, ALWAYS reverted.
	prev = frappe.db.get_single_value("Manufacturing Settings", "disable_capacity_planning")
	try:
		frappe.db.set_single_value("Manufacturing Settings", "disable_capacity_planning", 1)
		frappe.clear_cache(doctype="Manufacturing Settings")
		jc.reload()
		jc.flags.ignore_permissions = True
		jc.submit()
	finally:
		frappe.db.set_single_value("Manufacturing Settings", "disable_capacity_planning", cint(prev))
		frappe.clear_cache(doctype="Manufacturing Settings")


# ─────────────────────────────────────────────────────────────────────────
#  STEP 8-9 — MANUFACTURE SE + CLOSE WORK ORDER
# ─────────────────────────────────────────────────────────────────────────

def _cap_byproduct_rates(se):
	"""Keep the finished-good cost from going negative when by-products out-value inputs.

	ERPNext derives the Manufacture FG basic_rate as (consumed_raw_value − scrap_value)
	/ fg_qty and REFUSES a negative basic_rate (NonNegativeError). When a BOM's
	by-products (scrap items, e.g. DDGS/DWGS) are worth more in total than the raw
	material consumed, the FG cost goes negative and the submit is blocked.

	Per the chosen policy: value by-products at their BOM Scrap Item rates, but if their
	total would exceed ~99% of the consumed input value, scale them DOWN so the FG cost
	floors at ~1% of input (strictly positive). set_basic_rate_manually=1 makes ERPNext
	keep our rates instead of re-valuing the scrap rows from the item master at submit."""
	scrap_rows = [d for d in se.items if d.get("is_scrap_item")]
	fg_qty = sum(flt(d.transfer_qty) for d in se.items if d.is_finished_item)
	if not scrap_rows or fg_qty <= 0:
		return
	outgoing = sum(flt(d.transfer_qty) * flt(d.basic_rate) for d in se.items if d.s_warehouse)
	if outgoing <= 0:
		return
	bom_no = se.get("bom_no") or (se.get("work_order") and frappe.db.get_value("Work Order", se.work_order, "bom_no"))
	bom_rates = {}
	if bom_no:
		for s in frappe.get_all("BOM Scrap Item", filters={"parent": bom_no}, fields=["item_code", "rate"]):
			bom_rates[s.item_code] = flt(s.rate)
	# 1) seed each by-product at its BOM scrap rate (fallback: its current build rate)
	for d in scrap_rows:
		d.set_basic_rate_manually = 1
		d.basic_rate = bom_rates.get(d.item_code, flt(d.basic_rate))
		d.basic_amount = flt(d.transfer_qty) * flt(d.basic_rate)
	# 2) cap so by-products never exceed ~99% of the input value (FG cost stays > 0)
	scrap_cost = sum(flt(d.basic_amount) for d in scrap_rows)
	max_scrap = outgoing * 0.99
	if scrap_cost > max_scrap:
		scale = max_scrap / scrap_cost
		for d in scrap_rows:
			d.basic_rate = flt(d.basic_rate) * scale
			d.basic_amount = flt(d.transfer_qty) * flt(d.basic_rate)
		# The cap is a DATA-ANOMALY signal (by-products worth more than the inputs),
		# not a routine event — make it visible (non-blocking toast) AND leave a
		# permanent note on the Production Entry so the team reviews that BOM.
		msg = _(
			"By-product valuation was auto-capped on this run: the BOM by-products "
			"totalled {0} but the raw material consumed was only {1}, so they were "
			"scaled down (×{2}) to {3} to keep the finished-good cost positive. Please "
			"review this BOM's scrap rates / raw-material valuations — by-products "
			"should not normally cost more than the inputs."
		).format(
			round(scrap_cost, 2), round(outgoing, 2), round(scale, 3), round(max_scrap, 2)
		)
		frappe.msgprint(msg, title=_("By-product valuation capped"), indicator="orange")
		pe = se.get("work_order") and frappe.db.get_value(
			"TS Production Entry", {"work_order": se.work_order}, "name"
		)
		if pe:
			try:
				frappe.get_doc("TS Production Entry", pe).add_comment("Comment", msg)
			except Exception:
				frappe.clear_messages()


def se_ledger_rows(se_name):
	"""(live, expected) stock-ledger rows of a submitted Stock Entry — one per item row
	and side (source / target). live < expected means the entry was saved HALF POSTED:
	the material left the source warehouse but the receipt never reached stock."""
	legs = frappe.db.sql(
		"""SELECT SUM(IF(IFNULL(s_warehouse, '') != '', 1, 0)
		            + IF(IFNULL(t_warehouse, '') != '', 1, 0))
		   FROM `tabStock Entry Detail`
		   WHERE parent = %s AND IFNULL(transfer_qty, 0) != 0""", (se_name,))
	live = frappe.db.count("Stock Ledger Entry", {
		"voucher_type": "Stock Entry", "voucher_no": se_name, "is_cancelled": 0})
	return cint(live), cint(legs[0][0]) if legs else 0


def _consume_from_wo_rows(se):
	"""Consume what the Production Manager kept and entered — the Work Order rows.

	ERPNext builds a Manufacture entry from the Work Order rows only while Manufacturing
	Settings has "Allow Continuous Material Consumption" ticked (with backflush = BOM).
	Without the tick it rebuilds the FULL BOM scaled to the produced qty: a material the
	PM removed comes back and edited quantities are ignored (tester report 12 Nov 2026 —
	the tick was missing on the live server). When ERPNext took that full-BOM path, swap
	its raw-material rows for the ones ERPNext's own Work-Order builder gives, so the
	result no longer depends on the tick. No-op when the Work Order rows were used."""
	ms = "Manufacturing Settings"
	if (frappe.db.get_single_value(ms, "backflush_raw_materials_based_on") != "BOM"
			or cint(frappe.db.get_single_value(ms, "material_consumption")) == 1):
		return
	outputs = [r for r in se.items if cint(r.is_finished_item) or cint(r.is_scrap_item)]
	se.set("items", [])
	se.get_unconsumed_raw_materials()   # one row per Work Order line, out of WIP
	se.extend("items", outputs)         # finished good + by-products, untouched
	for i, r in enumerate(se.items, start=1):
		r.idx = i
	# same tail as ERPNext's get_items(): stock, then rates (the by-product cap reads them)
	se.set_actual_qty()
	se.validate_customer_provided_item()
	se.calculate_rate_and_amount(raise_error_if_no_rate=False)


def submit_manufacture_se(wo_name, company=None, bp_split=None, fg_split=None, after_se=None,
                          follow=False):
	"""Create + submit the Manufacture Stock Entry (consumes the Work Order rows = the
	PM's kept lines and quantities out of WIP, produces FG + by-products). WO
	auto-Completes when produced_qty == qty.
	Idempotent: returns an existing submitted Manufacture SE if one already exists.

	bp_split (23 Jul, single-flow Post Distribution): optional
	{item_code: [(qty, warehouse), ...]} — replaces that by-product's single scrap
	row with one row per (qty, warehouse). The caller (complete_single_distribution)
	has already validated sums == actual + warehouse sanity server-side. None ->
	behavior byte-identical to before.

	fg_split (23 Jul): same shape, for the FINISHED GOOD — the PM picks the FG's
	warehouse(s) instead of the TS Settings default. ERPNext supports this natively:
	validate_finished_goods only rejects multiple DISTINCT finished item codes, and
	get_basic_rate_for_manufactured_item has an explicit same-item branch that divides
	the consumed cost by the TOTAL finished qty — so every split row carries the same
	correct per-unit valuation and total value is conserved (the Multiple flow has
	used this shape since v2.19)."""
	from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry

	existing = frappe.get_all(
		"Stock Entry",
		filters={"work_order": wo_name, "purpose": "Manufacture", "docstatus": 1},
		pluck="name",
	)
	if existing:
		# 13 Nov — an entry that failed halfway through posting was once saved as
		# "submitted" with only its outgoing rows. Never complete a run on top of it.
		live, expected = se_ledger_rows(existing[0])
		if live < expected:
			frappe.throw(_(
				"Manufacture Stock Entry {0} is only half posted ({1} of {2} stock ledger "
				"rows) — the finished good never reached stock. IT must repair this entry "
				"before the run can be completed.").format(existing[0], live, expected),
				title=_("Half-Posted Stock Entry"))
		return existing[0]

	wo = frappe.get_doc("Work Order", wo_name)
	remaining = flt(wo.qty) - flt(wo.produced_qty)
	if remaining <= 0:
		# Already fully produced — nothing to manufacture (recovery re-run).
		return None

	se = frappe.get_doc(make_stock_entry(wo_name, "Manufacture", remaining))
	se.company = company or wo.company
	# v6 — same day as the submitted release SE, one slot later (unchanged when the
	# release SE was not stamped: pre-deploy draft)
	if after_se:
		stamp_after(se, "manufacture", after_se, follow=follow)
	# 13 Nov — raw material = the Work Order rows, whatever the ERPNext setting says
	_consume_from_wo_rows(se)
	# 20 Jul — by-product ACTUALS: the native mapper builds scrap rows BOM-scaled;
	# the PM's edited by-product qty/warehouse (run.byproducts) must win — same
	# actuals-first rule as materials.
	# 22 Jul — actual_qty > 0 OVERRIDES the BOM-scaled qty; <= 0 KEEPS the native
	# BOM-scaled row (never silently DROP the by-product — a run created via the desk
	# form leaves actual_qty=0 on every by-product row, and clearing the page input
	# reads as 0; dropping there posted zero DDGS to stock with no warning). A supplied
	# target_warehouse is honoured either way.
	_pe_bp = frappe.get_all("TS Production Entry", filters={"work_order": wo_name},
	                        pluck="name", limit=1)
	entered = set()  # 13 Nov — by-products with a quantity recorded on the run (any line)
	if _pe_bp:
		_bp_rows = frappe.get_doc("TS Production Entry", _pe_bp[0]).byproducts or []
		bp = {r.item_code: r for r in _bp_rows}
		entered = {r.item_code for r in _bp_rows if flt(r.actual_qty) > 0}
		if bp:
			for row in se.items:
				if getattr(row, "is_scrap_item", 0) and row.item_code in bp:
					r = bp[row.item_code]
					if flt(r.actual_qty) > 0:
						cf = flt(row.conversion_factor) or 1.0
						row.qty = flt(r.actual_qty)
						row.transfer_qty = flt(r.actual_qty) * cf
					if r.get("target_warehouse"):
						row.t_warehouse = r.target_warehouse
	# 13 Nov — a by-product the BOM scales to nothing (a 1 L run of a 160,000 L BOM gives
	# 0.00025 MT DDGS) and for which the run recorded no quantity: ERPNext builds that row
	# with quantity 0 and then refuses it, so the run could never be completed (demo,
	# PROD-2026-00943). Only that untouched zero row is left out. A quantity that was
	# entered (on any line of the run) or split and cannot be posted is still refused by
	# ERPNext, never dropped.
	for row in [r for r in se.items if cint(r.get("is_scrap_item")) and not flt(r.qty)
	            and r.item_code not in entered and not (bp_split or {}).get(r.item_code)]:
		se.remove(row)
	# Post Distribution (23 Jul): split each listed by-product across warehouses —
	# first split line reuses the existing scrap row, extras are appended copies.
	if bp_split:
		extras = []
		for row in se.items:
			splits = bp_split.get(row.item_code) if getattr(row, "is_scrap_item", 0) else None
			if not splits:
				continue
			cf = flt(row.conversion_factor) or 1.0
			q0, wh0 = splits[0]
			row.qty = flt(q0)
			row.transfer_qty = flt(q0) * cf
			row.t_warehouse = wh0
			for q, wh in splits[1:]:
				extras.append({
					"item_code": row.item_code, "qty": flt(q),
					"transfer_qty": flt(q) * cf, "uom": row.uom,
					"stock_uom": row.stock_uom, "conversion_factor": cf,
					"t_warehouse": wh, "is_scrap_item": 1,
					"basic_rate": flt(row.basic_rate),
				})
		for x in extras:
			se.append("items", x)
	# Finished-good split: first line reuses the native FG row (keeps bom_no / flags),
	# extras are appended as same-item finished rows at their own warehouses.
	if fg_split:
		fg_extras = []
		for row in se.items:
			splits = fg_split.get(row.item_code) if getattr(row, "is_finished_item", 0) else None
			if not splits:
				continue
			cf = flt(row.conversion_factor) or 1.0
			q0, wh0 = splits[0]
			row.qty = flt(q0)
			row.transfer_qty = flt(q0) * cf
			row.t_warehouse = wh0
			for q, wh in splits[1:]:
				fg_extras.append({
					"item_code": row.item_code, "qty": flt(q),
					"transfer_qty": flt(q) * cf, "uom": row.uom,
					"stock_uom": row.stock_uom, "conversion_factor": cf,
					"t_warehouse": wh, "is_finished_item": 1,
				})
			break  # exactly one finished item per Manufacture SE (ERPNext invariant)
		for x in fg_extras:
			se.append("items", x)
	_cap_byproduct_rates(se)  # keep FG cost >= 0 when by-products out-value the inputs
	# v2.21 ② department-wise cost centre — resolve from the run linked to this WO
	# (bom + flow_type feed the v2.41 per-BOM step 0 of the resolver)
	_pe = frappe.get_all("TS Production Entry", filters={"work_order": wo_name},
	                     fields=["name", "bom", "flow_type", "bom_connector",
	                             "production_item", "company"], limit=1)
	if _pe:
		apply_cost_center_to_se(se, resolve_production_cost_center(frappe._dict(_pe[0])))
	se.flags.ignore_permissions = True
	se.insert()
	_auto_qi_for_se(se)  # auto-accept QI per inward row when the BOM requires it
	_submit_from_page(se)  # caller runs this inside system_session() (Administrator)
	return se.name


def manufacture_consumed_value(se_name):
	"""Total value of raw material consumed by the Manufacture SE (incoming-side
	finished/scrap rows excluded; only the consumed source rows)."""
	if not se_name:
		return 0.0
	se = frappe.get_doc("Stock Entry", se_name)
	total = 0.0
	for r in (se.items or []):
		if cint(r.is_finished_item) or cint(r.is_scrap_item):
			continue
		if r.s_warehouse and not r.t_warehouse:
			total += flt(r.amount)
	return flt(total)


def close_work_order_if_needed(wo_name):
	"""Close the WO if it is not already Completed/Closed. Best-effort — a WO that
	auto-reached Completed needs no explicit close (verified)."""
	from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

	status = frappe.db.get_value("Work Order", wo_name, "status")
	if status in ("Completed", "Closed", "Cancelled"):
		return
	try:
		close_work_order(wo_name, "Closed")
	except Exception:
		# A WO with a Job Card still In Process can't close — the caller stays at
		# 'Released' and the operator retries via complete_released_production.
		frappe.clear_messages()
		raise


# ─────────────────────────────────────────────────────────────────────────
#  AUTO-RETURN SURPLUS WIP -> STORES  (decision 4)
# ─────────────────────────────────────────────────────────────────────────

def auto_return_surplus(wo_name, settings, after_se=None, follow=False):
	"""After completion, if leftover released raw material sits in the WIP warehouse
	(released − BOM-consumed > 0), create + submit a Material Transfer (WIP -> Stores
	source) to zero it. Returns (return_se_name | None, returned_items list).

	Driven by the WO's required_items: transferred_qty is what was released; the
	Manufacture SE consumed the BOM-scaled qty. The per-item surplus is the leftover
	WIP balance attributable to this run."""
	wip = settings.get("wip_warehouse")
	# v2.41 — surplus returns to the SAME warehouse it was released from: the per-BOM
	# config warehouse when set (fetch the run FIRST; it also feeds the CC below).
	_pe = frappe.get_all("TS Production Entry", filters={"work_order": wo_name},
	                     fields=["name", "bom", "flow_type", "bom_connector",
	                             "production_item", "company"], limit=1)
	cfg = (bom_config(_pe[0].bom, _pe[0].flow_type or "Single")
	       if _pe else {"source_warehouse": None, "cost_center": None})
	dest = (cfg["source_warehouse"]
	        or settings.get("release_source_warehouse") or settings.get("wip_warehouse"))
	if not wip or not dest or wip == dest:
		# No distinct WIP/Stores pair to move between — nothing to return.
		return None, []

	wo = frappe.get_doc("Work Order", wo_name)
	surplus = []
	# Round each leftover to the stock float precision BEFORE the >0 test: a
	# sub-precision residue (e.g. 0.0003 at precision 3) would build an SE row that
	# rounds to 0.000 → "Qty in Stock UOM can not be zero" → the completion chain
	# aborts at 'Released' with material stuck in WIP, and every retry fails the
	# same way. Dust below stock precision CANNOT be moved by ERPNext at all, so
	# skipping it is the only recoverable behavior (v2.41 audit find, pre-existing).
	prec = cint(frappe.db.get_single_value("System Settings", "float_precision")) or 3
	for ri in (wo.required_items or []):
		leftover = flt(flt(ri.transferred_qty) - flt(ri.consumed_qty), prec)
		if leftover > 0:
			surplus.append({
				"item_code": ri.item_code,
				"qty": leftover,
				"s_warehouse": ri.source_warehouse or wip,  # leftover is held in WIP
			})
	if not surplus:
		return None, []

	se = frappe.new_doc("Stock Entry")
	se.purpose = "Material Transfer"
	se.stock_entry_type = "Material Transfer"
	se.company = wo.company
	se.set_posting_time = 1
	# v6 — one slot after the submitted Manufacture SE (the locked Multiple-flow caller
	# passes no predecessor -> unchanged)
	if after_se:
		stamp_after(se, "surplus", after_se, follow=follow)
	for row in surplus:
		se.append("items", {
			"item_code": row["item_code"],
			"qty": row["qty"],
			"s_warehouse": wip,          # surplus sits in WIP
			"t_warehouse": dest,         # return to the Stores source warehouse
		})
	# v2.21 ② department-wise cost centre on the surplus-return rows too (the run was
	# already fetched above for the v2.41 per-BOM destination)
	if _pe:
		apply_cost_center_to_se(se, resolve_production_cost_center(frappe._dict(_pe[0])))
	se.flags.ignore_permissions = True
	se.insert()
	se.submit()          # caller runs this inside system_session() (Administrator)
	return se.name, surplus


# ─────────────────────────────────────────────────────────────────────────
#  PRE-FLIGHT — STOCK AVAILABILITY (BEFORE any submit; Lesson 288)
# ─────────────────────────────────────────────────────────────────────────

def check_stock_available(se_name, base_date=None, run_time=None):
	"""Return a list of {item_code, warehouse, required, available} for release-SE
	rows that lack physical stock in their source warehouse, so the caller can BLOCK
	before submitting (avoids NegativeStockError mid-chain). Empty list = all OK.

	v6 — for a stamped Stock Entry the stock is ALSO checked as of the moment the entry
	WILL post: the slot recomputed now, never the stored draft stamp (at SM approval the
	draft still carries the PM-submit time; the re-stamp happens in submit_release_se).
	available = min(current Bin, balance at that moment). Native NegativeStockError
	stays the final authority."""
	se = frappe.get_doc("Stock Entry", se_name)
	if se.docstatus == 1:
		# 13 Nov — already posted: its material has left the source warehouse, so asking
		# for the same quantity again reported a false shortage (submit_release_se skips
		# a posted entry the same way).
		return []
	at = None
	if base_date:
		at = release_slot(se, base_date, run_time)
	elif cint(se.get("set_posting_time")) and se.posting_date:
		at = release_slot(se, se.posting_date, run_time)
	shortages = []
	seen = {}
	for row in (se.items or []):
		if not row.item_code or not row.s_warehouse:
			continue
		key = (row.item_code, row.s_warehouse)
		seen[key] = seen.get(key, 0.0) + flt(row.qty)
	for (item_code, wh), req in seen.items():
		actual = flt(frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": wh}, "actual_qty"
		))
		if at:
			from erpnext.stock.stock_ledger import get_previous_sle
			prev = get_previous_sle({
				"item_code": item_code, "warehouse": wh,
				"posting_date": at[0], "posting_time": at[1],
				"posting_datetime": get_datetime("{0} {1}".format(at[0], at[1])),
			})
			actual = min(actual, flt((prev or {}).get("qty_after_transaction")))
		if actual < req - 1e-9:
			shortages.append({
				"item_code": item_code,
				"warehouse": wh,
				"required": req,
				"available": actual,
				"as_of": str(at[0]) if at else None,
				"as_of_time": str(at[1])[:5] if at else None,
			})
	return shortages
