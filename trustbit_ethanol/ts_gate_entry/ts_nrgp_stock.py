# Copyright (c) 2026, Trustbit Software and contributors
# NRGP stock leg (v2.54.0, Phase N2) — the ONE-WAY ledger exit for a
# Non-Returnable Gate Pass: a Material Issue posted at the G1 final exit.
#
# Differences from the RGP sibling (ts_rgp_stock) are deliberate:
# - Material ISSUE (s_warehouse only, stock leaves the books), never a
#   transfer — there is no return leg and no out-warehouse config; the line's
#   own warehouse is the source (made mandatory at submit, CONFLICT-2).
# - CONFLICT-1: every submitted Material Issue in this app must satisfy
#   ts_stock_issue_warning.require_issue_fields_on_submit — header
#   ts_set_cost_center plus per-row ts_delivery_location / ts_item_remark /
#   cost_center / project. A bare SE would fail-loud AT THE GATE with a
#   loaded truck, every time. Fields are stamped per the shipped
#   ts_production_dept precedent. (The same hook also runs the back-dated
#   production guard assert_issue_not_consumed — inert unless an active
#   production run overlaps the items; a throw there is a REAL conflict and
#   must block the exit.)
# - OBS-1 closed here (open RGP follow-up): conversion_factor computed per
#   row — a UOM differing from the stock UOM would otherwise move the wrong
#   ledger quantity.
#
# ignore_permissions on the Stock Entry is deliberate (L224 pattern): the
# acting G1 guard was authorized by the calling endpoint's role gate +
# has_permission fence; guards hold no Stock Entry DocPerms by design.

import frappe
from frappe import _
from frappe.utils import cstr, flt

# Reuse the shipped row filter (L-1): fieldnames on TS NRGP Item deliberately
# match TS RGP Item so this imports as-is.
from trustbit_ethanol.ts_gate_entry.ts_rgp_stock import _stock_rows


def make_issue_entry(doc):
	"""Called by ts_nrgp_gate G1-exit BEFORE the endorsement stamps (L288:
	side effect first, status last). Returns the SE name, or None when the
	pass has no stock lines (service/non-stock = register-only by design).
	Throws on any ledger failure so the gate action fails atomically —
	never a stamped exit with an unmoved ledger."""
	rows = _stock_rows(doc)
	if not rows:
		return None
	try:
		return _make_issue(doc, rows)
	except Exception as e:
		# defer_insert (security L-1, 15 Sep): the throw rolls back this
		# request's transaction INCLUDING a plain log row — the deferred queue
		# is Redis-backed and survives, so the gate failure keeps a traceback.
		frappe.log_error(title="NRGP issue-entry failed",
			message=frappe.get_traceback(), defer_insert=True)
		frappe.throw(
			_("Stock issue for this gate pass failed — the exit was NOT "
			  "endorsed. Check the stock balance/valuation of the pass items "
			  "at their warehouses. ({0})").format(cstr(e)[:120]))


def _make_issue(doc, rows):
	from erpnext.stock.get_item_details import get_conversion_factor

	dest = cstr(doc.party_name or doc.dispatch_to or doc.scenario)[:140]
	se = frappe.new_doc("Stock Entry")
	se.purpose = se.stock_entry_type = "Material Issue"
	se.company = doc.company
	# CONFLICT-1: header cost centre is authoritative for a Material Issue
	# (L301/302 — its before_validate force-applies it to every row) and
	# require_issue_fields_on_submit hard-requires it at submit.
	se.ts_set_cost_center = doc.cost_center
	se.ts_set_project = doc.project
	se.remarks = _("NRGP {0} — {1} dispatch to {2}").format(
		doc.name, cstr(doc.scenario), dest)
	for line, qty in rows:
		cf = 1.0
		try:
			cf = flt((get_conversion_factor(line.item_code, line.uom) or {}).get(
				"conversion_factor")) or 1.0
		except Exception:
			cf = 1.0
		row = {
			"item_code": line.item_code,
			"qty": qty,
			"uom": line.uom,
			"conversion_factor": cf,
			"s_warehouse": line.warehouse,
			"cost_center": doc.cost_center,
			"project": doc.project,
			# v2.17.1 row mandatories at submit (CONFLICT-1)
			"ts_delivery_location": dest,
			"ts_item_remark": _("NRGP {0} — {1}").format(
				doc.name, cstr(doc.scenario))[:140],
		}
		# Serials only when the FULL line qty moves (v15 builds a serial
		# bundle and validates count == qty) — with no partial lots on an
		# NRGP this is always true, but the guard mirrors the RGP rule.
		if cstr(line.serial_no_out).strip() and flt(qty) == flt(line.qty_out):
			row["serial_no"] = line.serial_no_out
		se.append("items", row)
	se.flags.ignore_permissions = True
	se.insert(ignore_permissions=True)
	se.submit()
	return se.name
