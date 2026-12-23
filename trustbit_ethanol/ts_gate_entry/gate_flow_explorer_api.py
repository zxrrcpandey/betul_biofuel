"""API for the Gate Flow Explorer page (v2.51.0).

get_flow  — read-only: flow map + live token counts + flag states.
set_flag  — POST-only (L175), System Manager ONLY (user decision 30 Aug 2026):
            guarded flag toggle with server-side in-flight race close and a
            Comment audit row on TS Settings written in the same transaction.

Singles discipline: values are read with get_single_value and written with
set_single_value ONLY — never a full TS Settings doc.save(), which would
materialise every unset Check as a stored 0, Version-silently (L350/L377,
the Aug 2026 Notification Center outage class).
"""

import frappe
from frappe import _
from frappe.utils import cint, escape_html

from trustbit_ethanol.ts_gate_entry import flow_map

PAGE_ROLES = {"System Manager", "Administrator", "IT Head", "CEO", "MD"}
# User decision 30 Aug 2026 (Q1): ONLY System Manager may toggle. This role
# allow-list is the ONLY write boundary — set_single_value bypasses permlevel,
# and System Manager holds no permlevel-1 write row on TS Settings anyway.
TOGGLE_ROLES = {"System Manager"}

TOGGLEABLE = frozenset(f for f, m in flow_map.FLAGS.items() if m["can_toggle"])


def _check_read():
	if not (PAGE_ROLES & set(frappe.get_roles(frappe.session.user))):
		frappe.throw(_("You do not have access to the Gate Flow Explorer."), frappe.PermissionError)


def _can_toggle():
	return bool(TOGGLE_ROLES & set(frappe.get_roles(frappe.session.user)))


def _counts():
	"""One GROUP BY over TS Token — the single source for every count shown."""
	rows = frappe.db.sql(
		"""SELECT status, COUNT(*) AS n FROM `tabTS Token`
		   WHERE docstatus < 2 GROUP BY status""",
		as_dict=True,
	)
	return {r.status: cint(r.n) for r in rows}


def _in_flight(fieldname, counts=None):
	meta = flow_map.FLAGS[fieldname]
	# PI-side gates act at billing, after exit — truck counts would be ~0 and
	# gut the typed-count friction, so those count draft Purchase Invoices.
	if meta.get("inflight_kind") == "draft_pi":
		return frappe.db.count("Purchase Invoice", {"docstatus": 0})
	# Grain hold: count the REAL hold predicate (deferred GE + no GRN), the
	# same population exit_hold_active() releases when the switch goes off.
	if meta.get("inflight_kind") == "grain_hold":
		return cint(frappe.db.sql(
			"""SELECT COUNT(*) FROM `tabTS Gate Entry` ge
			   JOIN `tabTS Token` t ON t.name = ge.token_number
			   WHERE ge.ts_po_deferred = 1 AND ge.docstatus = 1 AND t.docstatus < 2
			     AND (t.purchase_receipt IS NULL OR t.purchase_receipt = '')"""
		)[0][0])
	counts = counts if counts is not None else _counts()
	return sum(counts.get(s, 0) for s in meta["inflight_statuses"])


@frappe.whitelist()
def get_flow():
	"""Full render payload. Strictly side-effect-free."""
	_check_read()
	counts = _counts()
	# Discard empty strings: "".split("\n") -> {""} is TRUTHY and would flip the
	# fail-soft guards below into drop-everything (live-data audit 30 Aug, LOW).
	meta_options = {
		o for o in (frappe.get_meta("TS Token").get_field("status").options or "").split("\n") if o
	}

	today = frappe.utils.today()  # Python-side date, never SQL NOW() (UTC skew)
	dropped = []
	lanes = []
	for lane in flow_map.LANES:
		nodes = []
		for n in lane["nodes"]:
			# Fail-soft against live meta (the status Property Setter is
			# INSERT-only, L340 family): unknown statuses are dropped, never thrown.
			if meta_options and n["status"] not in meta_options:
				dropped.append(n["status"])
				continue
			mode = n.get("count_mode", "live")
			if mode == "none":
				count = 0
			elif mode == "today":
				# Terminal statuses: an all-time total labelled "in plant" lies
				# (ui-audit H1) — show only today's completions.
				count = frappe.db.count("TS Token", {
					"status": n["status"], "docstatus": ("<", 2), "modified": (">=", today)})
			else:
				count = counts.get(n["status"], 0)
			nodes.append(dict(n, count=count))
		kept = {n["status"] for n in nodes}
		edges = [e for e in lane["edges"] if e["frm"] in kept and e["to"] in kept]
		lanes.append({"key": lane["key"], "label": lane["label"], "nodes": nodes, "edges": edges})

	flags = {}
	for fieldname, meta in flow_map.FLAGS.items():
		flags[fieldname] = {
			"label": meta["label"], "desc": meta["desc"],
			"impact_on": meta["impact_on"], "impact_off": meta["impact_off"],
			"warning": meta["warning"],
			"value": cint(frappe.db.get_single_value("TS Settings", fieldname)),
			"in_flight": _in_flight(fieldname, counts),
			"inflight_label": meta.get("inflight_label", "trucks in the plant right now"),
			"inflight_kind": meta.get("inflight_kind", "tokens"),
			"inflight_statuses": meta["inflight_statuses"],
			"can_toggle": bool(meta["can_toggle"] and _can_toggle()),
			"locked": not meta["can_toggle"],
		}

	phantom = [
		{"status": s, "count": counts.get(s, 0)}
		for s in flow_map.PHANTOM_STATUSES
		if not meta_options or s in meta_options
	]

	return {
		"flow_version": flow_map.FLOW_VERSION,
		"lanes": lanes,
		"cluster": flow_map.CLUSTER,
		"phantom": phantom,
		"flags": flags,
		"dropped": sorted(set(dropped)),
		"can_toggle": _can_toggle(),
	}


@frappe.whitelist(methods=["POST"])
def set_flag(fieldname, value, confirmed_in_flight):
	"""Guarded flag toggle. Refuses without writing unless the caller's typed
	in-flight count still matches the live count (race close)."""
	_check_read()
	if not _can_toggle():
		return {"ok": 0, "reason": "not_permitted"}
	# Honour a site-level revocation of SM write on TS Settings (L224 hardening).
	frappe.has_permission("TS Settings", "write", throw=True)
	# Exact-match against the hardcoded set — no normalisation, throw not soft-return.
	if not isinstance(fieldname, str) or fieldname not in TOGGLEABLE:
		frappe.throw(_("Unknown or non-toggleable flag."))

	value = 1 if cint(value) else 0
	# Writer-vs-writer serialisation (L362): read the current value THROUGH a
	# row lock, so two concurrent toggles cannot both see the same "old" and
	# double-write the audit trail. Missing row = unset Check = 0 (L171/172).
	row = frappe.db.sql(
		"""SELECT `value` FROM `tabSingles`
		   WHERE doctype = 'TS Settings' AND field = %s FOR UPDATE""",
		fieldname,
	)
	old = cint(row[0][0]) if row else 0
	live = _in_flight(fieldname)
	if cint(confirmed_in_flight) != live:
		return {"ok": 0, "reason": "count_changed", "in_flight_total": live}
	if old == value:
		return {"ok": 1, "reason": "unchanged", "value": value}

	# Audit FIRST, same transaction: if this insert raises, the toggle rolls
	# back with it. Deliberately NOT fail-soft (an unlogged flag flip is worse
	# than a refused one); the emergency path is the TS Settings form itself.
	frappe.get_doc({
		"doctype": "Comment",
		"comment_type": "Info",
		"reference_doctype": "TS Settings",
		"reference_name": "TS Settings",
		"content": escape_html(
			f"[GFE] {fieldname}: {old} → {value} · in-flight {live} · by {frappe.session.user}"
		),
	}).insert(ignore_permissions=True)
	frappe.db.set_single_value("TS Settings", fieldname, value)

	return {"ok": 1, "old": old, "value": value, "in_flight": live}
