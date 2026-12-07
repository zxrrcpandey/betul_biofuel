"""PO approval by Cost Center + amount (5 Dec 2026) — tests. DEMO ONLY.

Everything runs in one transaction that is rolled back at the end: the switch,
limit lines and test POs never persist. Notifications are replaced by a no-op.

Run (demo):
    cd /home/frappe/frappe-bench/sites && sudo -u frappe env FRAPPE_SITE=betulbiofuel.mkasystem.com \
        /home/frappe/frappe-bench/env/bin/python \
        ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_po_cost_center_way.py

Needs the 12 Cost Center way rules on the site (data step). Exit 0 = all pass.
"""
import os
import sys

import frappe

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
if SITE == "erpbbpl.com":
	sys.exit("Refused: this test writes (rolled back) and is for demo only.")
frappe.init(site=SITE)
frappe.connect()

from frappe.utils import cint, flt  # noqa: E402

from trustbit_ethanol.ts_gate_entry import ts_po_approval as t  # noqa: E402

RESULTS = {"pass": 0, "fail": 0, "fails": []}
PM, GPM, CEO, MD = "Purchase Manager", "Grain Purchase Manager", "CEO", "MD"
AMOUNTS = (49999, 50000, 99999.99, 100000, 500000, 1000000, 3000000)
LINES = (None, 0, 50000, 100000, 500000, 1000000)


def check(name, ok, info=""):
	if ok:
		RESULTS["pass"] += 1
	else:
		RESULTS["fail"] += 1
		RESULTS["fails"].append(f"{name} :: {info}")


def raises(fn):
	try:
		fn()
	except Exception:
		frappe.clear_messages()
		return True
	return False


def expected_roles(cat, amount, md):
	"""Section 6 of the plan, written independently of the engine."""
	if cat in ("Store", "Capex"):
		base = [CEO] if amount < 100000 else [PM, CEO]
	elif cat == "Grain":
		base = [GPM, CEO]
	else:
		base = [CEO]
	# a category whose Cost Center rule without the MD is switched off sends every PO to the MD (Grain, 8 Dec 2026)
	always_md = not frappe.db.exists("TS PO Approval Rule", {"purchase_category": cat, "for_cost_center_way": 1,
		"md_needed": 0, "is_active": 1})
	return base + [MD] if md or always_md else base


def expected_start(roles, user_roles):
	for i, r in enumerate(roles):
		if r not in user_roles:
			return i
	return len(roles) - 1


def item_for(cat):
	return frappe.db.sql("""SELECT i.name FROM `tabItem` i
		JOIN `tabTS Purchase Category Item` c ON c.item_group = i.item_group AND c.parent = %s
		WHERE i.disabled = 0 AND IFNULL(i.has_variants, 0) = 0
		  AND NOT EXISTS (SELECT 1 FROM `tabTS Purchase Category Item` o
			WHERE o.item_group = i.item_group AND o.parent != %s)
		LIMIT 1""", (cat, cat))


def user_with(have, lack):
	for u in frappe.get_all("User", filters={"enabled": 1, "user_type": "System User",
			"name": ["not in", ("Administrator", "Guest")]}, pluck="name"):
		roles = set(frappe.get_roles(u))
		if set(have) <= roles and not (set(lack) & roles):
			return u
	return None


def po_doc(item, amount, cc, company):
	d = frappe.new_doc("Purchase Order")
	d.company = company
	d.cost_center = cc
	d.append("items", {"item_code": item, "qty": 1, "rate": amount})
	d.grand_total = amount
	d.base_grand_total = amount
	return d


def set_line(cc, line):
	frappe.db.delete("TS PO Cost Center Limit", {"cost_center": cc})
	if line is not None:
		frappe.get_doc({"doctype": "TS PO Cost Center Limit", "cost_center": cc,
			"md_approval_from": line, "is_active": 1}).insert(ignore_permissions=True)


def switch(value):
	frappe.db.set_single_value("TS Settings", "ts_po_approval_basis", value)


# frozen copy of the Purchase Category way as on production 491a374 (rule lookup + category)
def old_find(category, amount):
	rules = frappe.get_all("TS PO Approval Rule", filters={"purchase_category": category, "is_active": 1},
		fields=["name", "min_amount", "max_amount", "priority"], order_by="priority asc")
	for rule in rules:
		if amount >= flt(rule.min_amount) and (flt(rule.max_amount) == 0 or amount <= flt(rule.max_amount)):
			return rule.name
	raise Exception("no rule")


def old_category(doc):
	codes = [i.item_code for i in (doc.get("items") or []) if i.item_code]
	groups = set(frappe.get_all("Item", filters={"name": ["in", codes]}, pluck="item_group")) if codes else set()
	if not groups:
		raise Exception("no groups")
	cats = {r[0] for r in frappe.db.sql(
		"SELECT parent FROM `tabTS Purchase Category Item` WHERE item_group IN %s", [list(groups)])}
	if not cats:
		d = frappe.db.get_single_value("TS Settings", "default_po_category")
		if d:
			return d
		raise Exception("no category")
	if len(cats) == 1:
		return cats.pop()
	best, most = None, 0
	for c in cats:
		n = frappe.db.count("TS PO Approval Step", {"parent": old_find(c, flt(doc.grand_total))})
		if n > most:
			best, most = c, n
	return best or list(cats)[0]


def main():
	t._send_approval_notification = lambda *a, **k: None  # no messages leave the test
	frappe.set_user("Administrator")
	cc_rules = frappe.get_all("TS PO Approval Rule", filters={"for_cost_center_way": 1}, pluck="name")
	check("12 Cost Center rules on the site", len(cc_rules) == 12, len(cc_rules))

	company = frappe.db.get_value("Cost Center", "Mechanical + Services - BBPL", "company") or \
		frappe.db.get_value("Company", {}, "name")
	cc = frappe.db.get_value("Cost Center", {"is_group": 0, "company": company, "disabled": 0}, "name")
	items = {c: (item_for(c) or [[None]])[0][0] for c in ("Store", "Capex", "Grain", "Coal")}
	for c, i in items.items():
		check(f"an item maps to {c} only", bool(i), c)
	users = {
		# IT Head + System Manager read the master by design: a plain user holds neither
		"plain": user_with([], [PM, GPM, CEO, MD, "IT Head", "System Manager"]),
		"pm": user_with([PM], [GPM, CEO, MD]),
		"exec": user_with([CEO, MD], []),
	}
	for k, u in users.items():
		check(f"user found: {k}", bool(u), k)

	# ── A. Cost Center way matrix: 4 categories x 7 amounts x 6 lines x 3 creators = 504 ──
	switch("Cost Center")
	for line in LINES:
		set_line(cc, line)
		for cat, item in items.items():
			if not item:
				continue
			for amount in AMOUNTS:
				md = 1 if line is None or amount >= line else 0
				roles = expected_roles(cat, amount, md)
				for who, user in users.items():
					if not user:
						continue
					frappe.set_user(user)
					name = f"CC {cat} {amount} line={line} {who}"
					try:
						doc = po_doc(item, amount, cc, company)
						r = t._route_po(doc)
						rule = frappe.get_doc("TS PO Approval Rule", r["rule"])
						steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
						got = [s.role for s in steps]
						tgt = t._get_target_step_with_skip(steps, user)
						start = expected_start(roles, set(frappe.get_roles(user)))
						pv = t._po_route_preview(doc)
						ok = (cint(rule.for_cost_center_way) == 1 and got == roles
							and tgt.step_order == steps[start].step_order
							and r["basis"] == ("Cost Center (no line)" if line is None else "Cost Center")
							and flt(r["line"]) == flt(line or 0)
							and pv and len(pv["route"]) == len(roles) - start
							and (MD in got) == (MD in roles))  # over the line, or a category that always needs the MD
						check(name, ok, f"got {got} start {tgt.step_order} want {roles}@{start} {r}")
					except Exception as e:
						frappe.clear_messages()
						check(name, False, repr(e)[:200])
					finally:
						frappe.set_user("Administrator")

	# ── B. Purchase Category way parity: new code (Cost Center rules present) == frozen prod code ──
	switch("")
	pos = frappe.get_all("Purchase Order", filters={"docstatus": ["<", 2]}, pluck="name", limit=400)
	new_picks = {}
	for n in pos:
		d = frappe.get_doc("Purchase Order", n)
		try:
			new_picks[n] = t._route_po(d)["rule"]
		except Exception:
			frappe.clear_messages()
			new_picks[n] = "ERROR"
	matrix_new = {}
	for cat, item in items.items():
		for amount in AMOUNTS:
			try:
				matrix_new[(cat, amount)] = t._route_po(po_doc(item, amount, cc, company))["rule"]
			except Exception:
				frappe.clear_messages()
				matrix_new[(cat, amount)] = "ERROR"
	frappe.db.sql("SAVEPOINT parity")
	frappe.db.sql("UPDATE `tabTS PO Approval Rule` SET is_active = 0 WHERE for_cost_center_way = 1")
	for n in pos:
		d = frappe.get_doc("Purchase Order", n)
		try:
			old = old_find(old_category(d), flt(d.grand_total))
		except Exception:
			frappe.clear_messages()
			old = "ERROR"
		check(f"parity PO {n}", old == new_picks[n], f"old {old} new {new_picks[n]}")
	for (cat, amount), new in matrix_new.items():
		try:
			old = old_find(old_category(po_doc(items[cat], amount, cc, company)), amount)
		except Exception:
			old = "ERROR"
		check(f"parity matrix {cat} {amount}", old == new, f"old {old} new {new}")
	frappe.db.sql("ROLLBACK TO SAVEPOINT parity")
	check("parity: new picks never a Cost Center rule",
		not any(v in cc_rules for v in list(new_picks.values()) + list(matrix_new.values())))

	# ── C. Guards, edge cases, security ──
	switch("Cost Center")
	set_line(cc, 100000)
	item = items["Store"]
	blank = po_doc(item, 5000, None, company)
	check("blank cost centre refused (Cost Center way)", raises(lambda: t._cc_route_checks(blank)))
	check("blank cost centre: no line -> MD", MD in [s.role for s in frappe.get_doc(
		"TS PO Approval Rule", t._route_po(blank)["rule"]).approval_steps])
	switch("")
	check("blank cost centre allowed (Purchase Category way)", not raises(lambda: t._cc_route_checks(blank)))
	switch("Cost Center")
	mr = frappe.db.sql("""SELECT m.name, m.cost_center FROM `tabMaterial Request` m
		WHERE IFNULL(m.cost_center, '') != '' AND m.docstatus < 2 LIMIT 1""", as_dict=True)
	if mr:
		other = frappe.db.get_value("Cost Center", {"is_group": 0, "name": ["!=", mr[0].cost_center]}, "name")
		d = po_doc(item, 5000, other, company)
		d.items[0].material_request = mr[0].name
		check("PO on another cost centre than its MR refused", raises(lambda: t._cc_route_checks(d)))
		d.cost_center = mr[0].cost_center
		check("PO on its MR's cost centre passes", not raises(lambda: t._cc_route_checks(d)))
	else:
		check("an MR with a cost centre exists", False)

	# item rows must carry the header cost centre (Cost Center way); a blank row is left alone
	row_cc = frappe.db.get_value("Cost Center", {"is_group": 0, "company": company, "name": ["!=", cc]}, "name")
	d = po_doc(item, 5000, cc, company)
	d.append("items", {"item_code": item, "qty": 1, "rate": 10, "cost_center": row_cc})
	check("row on another cost centre refused", raises(lambda: t._cc_route_checks(d)))
	d.items[1].cost_center = cc
	check("rows on the header cost centre pass", not raises(lambda: t._cc_route_checks(d)))
	d.items[1].cost_center = None
	check("blank row cost centre passes", not raises(lambda: t._cc_route_checks(d)))
	d.items[1].cost_center = row_cc
	switch("")
	check("row on another cost centre allowed (Purchase Category way)", not raises(lambda: t._cc_route_checks(d)))
	switch("Cost Center")

	grp = frappe.db.get_value("Cost Center", {"is_group": 1}, "name")
	check("group cost centre: no line -> MD", t._route_po(po_doc(item, 5000, grp, company))["basis"] == "Cost Center (no line)")
	check("limit on a group cost centre refused", raises(lambda: frappe.get_doc({"doctype": "TS PO Cost Center Limit",
		"cost_center": grp, "md_approval_from": 1}).insert(ignore_permissions=True)))
	other_cc = frappe.db.get_value("Cost Center", {"is_group": 0, "name": ["!=", cc]}, "name")
	check("negative limit refused", raises(lambda: frappe.get_doc({"doctype": "TS PO Cost Center Limit",
		"cost_center": other_cc, "md_approval_from": -1}).insert(ignore_permissions=True)))
	check("second line for the same cost centre refused", raises(lambda: frappe.get_doc({
		"doctype": "TS PO Cost Center Limit", "cost_center": cc, "md_approval_from": 5}).insert(ignore_permissions=True)))
	frappe.db.set_value("TS PO Cost Center Limit", {"cost_center": cc}, "is_active", 0)
	check("switched-off line = no line -> MD", t._route_po(po_doc(item, 10, cc, company))["basis"] == "Cost Center (no line)")
	frappe.db.set_value("TS PO Cost Center Limit", {"cost_center": cc}, "is_active", 1)
	usd = po_doc(item, 2000, cc, company)
	usd.base_grand_total = 166000  # foreign currency: the rupee figure decides
	check("foreign currency compared in rupees", MD in [s.role for s in frappe.get_doc(
		"TS PO Approval Rule", t._route_po(usd)["rule"]).approval_steps])
	check("Decided-by note names the cost centre and line",
		"needs the MD from" in t._route_note(None, "Cost Center", 100000, cc))
	check("Decided-by note for line 0", "every PO to the MD" in t._route_note(None, "Cost Center", 0, cc))

	# rule checks
	def bad_rule(md, roles):
		d = frappe.new_doc("TS PO Approval Rule")
		d.update({"purchase_category": "Store", "rule_name": f"zz test {md}{len(roles)}", "for_cost_center_way": 1,
			"md_needed": md, "is_active": 0, "min_amount": 0, "max_amount": 0})
		for i, r in enumerate(roles, 1):
			d.append("approval_steps", {"step_order": i, "role": r, "role_label": r,
				"action_type": "Final Approve" if i == len(roles) else "Review"})
		d.insert(ignore_permissions=True)
	check("MD-needed rule without MD last refused", raises(lambda: bad_rule(1, [CEO])))
	check("no-MD rule with an MD step refused", raises(lambda: bad_rule(0, [CEO, MD])))
	r0 = frappe.get_doc("TS PO Approval Rule", cc_rules[0])
	r0.for_cost_center_way = 0
	check("Cost Center way flag cannot change after saving", raises(lambda: r0.save(ignore_permissions=True)))

	# status options: every status a Cost Center rule can write is a PO status
	opts = (frappe.get_meta("Purchase Order").get_field("ts_approval_status").options or "").split("\n")
	for s in frappe.get_all("TS PO Approval Step", filters={"parent": ["in", cc_rules]}, fields=["role_label", "role"]):
		check(f"status Pending {s.role_label or s.role} allowed", f"Pending {s.role_label or s.role}" in opts)

	# a saved PO: stamps zeroed on insert, guarded after, cost centre frozen while pending
	wh = frappe.db.get_value("Warehouse", {"is_group": 0, "company": company}, "name")
	sup = frappe.db.get_value("Supplier", {"disabled": 0}, "name")
	po = frappe.get_doc({"doctype": "Purchase Order", "supplier": sup, "company": company,
		"schedule_date": "2026-12-31", "cost_center": cc, "ts_route_basis": "Cost Center", "ts_md_line_used": 99,
		"items": [{"item_code": item, "qty": 1, "rate": 150000, "schedule_date": "2026-12-31", "warehouse": wh}]})
	po.insert(ignore_permissions=True)
	check("forged stamps on insert saved blank", (po.ts_route_basis or "") == "" and flt(po.ts_md_line_used) == 0,
		(po.ts_route_basis, po.ts_md_line_used))

	def hook_as(user, mutate):
		d = frappe.get_doc("Purchase Order", po.name)
		d.load_doc_before_save()
		mutate(d)
		frappe.set_user(user)
		try:
			return raises(lambda: t.po_before_save(d, None))
		finally:
			frappe.set_user("Administrator")
	if users["plain"]:
		check("stamp edit by a user refused", hook_as(users["plain"], lambda d: setattr(d, "ts_route_basis", "Cost Center")))

	# submit for approval through the engine as a buyer (budget divert bypassed)
	if users["plain"]:
		frappe.set_user(users["plain"])
		try:
			t._start_po_approval_chain(frappe.get_doc("Purchase Order", po.name))
		finally:
			frappe.set_user("Administrator")
		p = frappe.get_doc("Purchase Order", po.name)
		check("routed: status Pending Purchase Manager", p.ts_approval_status == "Pending Purchase Manager", p.ts_approval_status)
		check("routed: stamps written", p.ts_route_basis == "Cost Center" and flt(p.ts_md_line_used) == 100000,
			(p.ts_route_basis, p.ts_md_line_used))
		check("routed: rule is a Cost Center rule with the MD", p.ts_approval_rule == "Store-CC From 1L MD", p.ts_approval_rule)
		ctx = t._get_po_approval_context(p, frappe.get_single("TS Settings"))
		check("form note after routing", "needs the MD from" in (ctx.get("route_note") or ""), ctx.get("route_note"))
		check("no preview once routed", ctx.get("route_preview") is None)
		other = frappe.db.get_value("Cost Center", {"is_group": 0, "company": company, "name": ["!=", cc]}, "name")
		check("cost centre change while pending refused (buyer)",
			hook_as(users["plain"], lambda d: setattr(d, "cost_center", other)))
		if users["exec"]:
			check("cost centre change while pending refused (CEO+MD)",
				hook_as(users["exec"], lambda d: setattr(d, "cost_center", other)))
		check("cost centre change while pending allowed (Administrator)",
			not hook_as("Administrator", lambda d: setattr(d, "cost_center", other)))
		# item rows: a kept row keeps its cost centre, a new row takes the PO's
		row_cc = lambda v: lambda d: setattr(d.items[0], "cost_center", v)  # noqa: E731
		add_row = lambda v: lambda d: d.append("items", {"item_code": d.items[0].item_code, "qty": 1,  # noqa: E731
			"rate": 0, "cost_center": v})
		check("pending, nothing changed: save allowed (buyer)", not hook_as(users["plain"], lambda d: None))
		check("row cost centre change while pending refused (buyer)", hook_as(users["plain"], row_cc(other)))
		if users["exec"]:
			check("row cost centre change while pending refused (CEO+MD)", hook_as(users["exec"], row_cc(other)))
		check("row cost centre change while pending allowed (Administrator)", not hook_as("Administrator", row_cc(other)))
		check("new row on another cost centre while pending refused", hook_as(users["plain"], add_row(other)))
		check("new row on the PO's cost centre while pending allowed", not hook_as(users["plain"], add_row(cc)))
		check("new row with blank cost centre while pending allowed", not hook_as(users["plain"], add_row(None)))
		# a row saved on its own skips the PO's save hook: the submit hook is the backstop
		def submit_with(v):
			d = frappe.get_doc("Purchase Order", po.name)
			d.items[0].cost_center = v
			return raises(lambda: t.po_before_submit_block_hold(d))
		check("submit refused: Cost Center PO with a row on another cost centre", submit_with(other))
		check("submit allowed: every row on the PO's cost centre", not submit_with(cc))
		check("submit allowed: row with blank cost centre", not submit_with(None))
		switch("")
		check("routed Cost Center PO still frozen after the switch goes back",
			hook_as(users["plain"], lambda d: setattr(d, "cost_center", other)))
		frappe.db.set_value("Purchase Order", po.name, "ts_route_basis", "")
		check("Purchase Category way PO: cost centre change while pending allowed (as today)",
			not hook_as(users["plain"], lambda d: setattr(d, "cost_center", other)))
		check("Purchase Category way PO: row cost centre change while pending allowed (as today)",
			not hook_as(users["plain"], row_cc(other)))
		check("Purchase Category way PO: submit with a row on another cost centre allowed (as today)",
			not submit_with(other))

	# POST only
	for fn in (t.submit_for_approval, t.resubmit_document):
		key = getattr(fn, "__func__", fn)
		check(f"{fn.__name__} is POST only", frappe.allowed_http_methods_for_whitelisted_func.get(key) == ["POST"])
	# rights on the new master
	for who, ptype, want in (("plain", "read", False), ("pm", "write", False), ("exec", "write", True)):
		if users[who]:
			check(f"master {ptype} for {who} = {want}",
				bool(frappe.has_permission("TS PO Cost Center Limit", ptype, user=users[who])) == want)

	# quiet preview on a PO whose category cannot be found
	frappe.db.set_single_value("TS Settings", "default_po_category", "")  # rolled back
	frappe.clear_messages()
	odd = po_doc(None, 10, cc, company)
	odd.items[0].item_code = None
	check("preview of an unroutable PO is quiet", t._po_route_preview(odd) is None and not frappe.message_log)


def order_watch():
	"""Step 2: Order Watch on invented orders (pure, no database)."""
	from datetime import date, datetime, timedelta

	from trustbit_ethanol.ts_gate_entry import ts_order_watch_rules as ow

	t0, day = datetime(2026, 11, 2, 10, 0), timedelta(days=1)
	setup = datetime(2026, 4, 1, 12, 0)

	def tbl(rows):
		return {n: {"cat": n.split("-")[0], "low": lo, "high": hi, "on": 1, "creation": setup, "owner": "a",
			"steps": [{"name": f"{n}#{i}", "step_order": i, "role": r} for i, r in enumerate(roles, 1)]}
			for n, (lo, hi, roles) in rows.items()}
	cat_tbl = tbl({"Store-Under 6L": (0, 599999, [CEO]), "Store-Above 6L": (600000, 0, [PM, CEO, MD]),
		"Coal-Under 30L": (0, 2999999, [CEO]), "Coal-Above 30L": (3000000, 0, [CEO, MD])})
	cc_tbl = tbl({"Store-CC Under 1L": (0, 99999.99, [CEO]), "Store-CC From 1L": (100000, 0, [PM, CEO]),
		"Coal-CC": (0, 0, [CEO])})
	h, hc = ow.history(cat_tbl), ow.history(cc_tbl)

	def world():
		return {"today": date(2026, 11, 14), "from_date": date(2026, 10, 1), "to_date": date(2026, 11, 14),
			"lines": ow.lines_of(cat_tbl.values()), "orders": {}, "items": [], "mr_items": {}, "logs": {},
			"rule_steps": {n: x["steps"] for n, x in list(cat_tbl.items()) + list(cc_tbl.items())}, "receipts": {},
			"gate_first": {}, "allowance_edits": [], "allowance_now": {}, "stock_allowance": 10.0, "item_receipts": {},
			"line_history": h["lines"], "rule_history": dict(h["rules"], **hc["rules"]), "history_gaps": h["gaps"],
			"cc_line_history": hc["lines"], "change_roles": {}}

	def add(w, name, v, at, sup="Sup A", cat="Store", cc=None, line=None, docstatus=0, item="ITM-A", rule=None):
		basis = "" if cc is None else ("Cost Center" if line is not None else "Cost Center (no line)")
		w["orders"][name] = dict(name=name, company="Co", supplier=sup, category=cat, currency="INR",
			company_currency="INR", conversion_rate=1.0, grand_total=v, base_grand_total=v, base_net_total=v,
			creation=at, transaction_date=at.date(), docstatus=docstatus,
			status="To Receive and Bill" if docstatus else "Draft",
			approval_status="Approved" if docstatus else "Pending CEO", per_received=0,
			approval_rule=rule or (f"{cat}-CC" if cc and cat == "Coal" else f"{cat}-CC Under 1L" if cc else f"{cat}-Under 6L"),
			submitted_by="buyer", submitted_by_role="Purchase User", self_skip_impossible=0, amount_at_submission=v,
			approved_date=at + timedelta(hours=1) if docstatus else None, md_approved=False,
			final_approved_at=at + timedelta(hours=1) if docstatus else None, final_approver_role="CEO" if docstatus else None,
			entered_role="Purchase User", route_basis=basis, md_line_used=line or 0, cost_center=cc or "")
		w["items"].append(dict(po=name, item_code=item, item_name=item, stock_qty=1, qty=1, base_rate=v,
			base_net_amount=v, material_request=None, material_request_item=None))
		w["logs"][name] = [dict(action="Submitted", action_by="buyer", action_by_role="", action_date=at, po_amount=v,
			step_order=1)] + ([dict(action="Final Approved", action_by="ceo", action_by_role="", action_date=at + timedelta(hours=1),
				po_amount=v, step_order=1)] if docstatus else [])

	def pts(res, chk):
		return [p for p in res["points"] if chk in p["checks"]]

	# 1. two orders of one cost centre pass its line together -> one split group on that line
	w = world()
	add(w, "P1", 60000, t0, cc="Mech", line=100000)
	add(w, "P2", 60000, t0 + day, cc="Mech", line=100000)
	r30 = pts(ow.find_points(w), "R30")
	check("OW: cost centre split found", len(r30) == 1 and set(r30[0]["orders"]) == {"P1", "P2"}, r30)
	check("OW: measured on the recorded line", r30 and r30[0]["line"] == 100000, r30 and r30[0]["line"])
	check("OW: line sentence names the cost centre", r30 and "cost centre Mech" in (r30[0]["line_used"] or ""),
		r30 and r30[0]["line_used"])
	# 2. two cost centres are never one group
	w = world()
	add(w, "P1", 60000, t0, cc="Mech", line=100000)
	add(w, "P2", 60000, t0 + day, cc="Elec", line=100000)
	check("OW: different cost centres not grouped", not pts(ow.find_points(w), "R30"))
	# 3. one cost centre, line changed between them -> not one group
	w = world()
	add(w, "P1", 60000, t0, cc="Mech", line=100000)
	add(w, "P2", 90000, t0 + day, cc="Mech", line=200000)
	check("OW: different recorded lines not grouped", not pts(ow.find_points(w), "R30"))
	# 4. Cost Center orders never mix with category orders; the category group still forms
	w = world()
	add(w, "P1", 350000, t0)
	add(w, "P2", 350000, t0 + day)
	add(w, "P3", 60000, t0 + day, cc="Mech", line=100000)
	r30 = pts(ow.find_points(w), "R30")
	check("OW: category group unchanged beside CC orders", len(r30) == 1 and set(r30[0]["orders"]) == {"P1", "P2"}
		and r30[0]["line"] == 600000, r30)
	# 5. approved without the MD although over its cost centre line -> R36
	w = world()
	add(w, "P1", 250000, t0, cat="Coal", cc="Coal", line=200000, docstatus=1)
	r36 = pts(ow.find_points(w), "R36")
	check("OW: over the cost centre line without the MD -> R36", len(r36) == 1 and r36[0]["line"] == 200000, r36)
	w["orders"]["P1"].update(route_basis="", md_line_used=0, approval_rule="Coal-Under 30L")
	check("OW: same order the category way -> no R36 (Coal line 30L)", not pts(ow.find_points(w), "R36"))
	# 6. no line: every order needs the MD; the sentence says so
	w = world()
	add(w, "P1", 5000, t0, cc="DG", line=None, docstatus=1)
	r36 = pts(ow.find_points(w), "R36")
	check("OW: no line, approved without the MD -> R36", len(r36) == 1, r36)
	check("OW: no-line sentence", r36 and "had no line" in (r36[0]["line_used"] or ""), r36 and r36[0]["line_used"])
	# 7. record-gap check and limit-change pools leave Cost Center orders out
	w = world()
	add(w, "P1", 60000, t0, cc="Mech", line=100000, docstatus=1, rule="Store-CC Not A Rule")
	res = ow.find_points(w)
	check("OW: CC order not in the record-gap check", not res["gaps"], res["gaps"])
	check("OW: no CC category in the limits card", {x["category"] for x in res["limits"]} == {"Store", "Coal"},
		res["limits"])
	# 8. ranked list: no "needs the MD only from" mark for a CC order
	w = world()
	add(w, "P1", 700000, t0, cat="Coal", cc="Coal", line=800000, docstatus=1)
	marks = [m for r in ow.find_points(w)["ranked"] for m in r["marks"]]
	check("OW: no category mark on a CC order", not any("needs the MD only from" in m for m in marks), marks)
	# 9. review line of the Cost Center rules (1 lakh) groups CC orders by category
	w = world()
	add(w, "P1", 60000, t0, cc="Mech", line=500000)
	add(w, "P2", 60000, t0 + day, cc="Mech", line=500000)
	pm = pts(ow.find_points(w), "R38/R30")
	check("OW: review-line group on the Cost Center rules", len(pm) == 1 and pm[0]["line"] == 100000, pm)
	# 10. parity: a world with no CC order gives the same points with or without the CC history
	w = world()
	add(w, "P1", 350000, t0)
	add(w, "P2", 350000, t0 + day)
	a = ow.find_points(w)
	w2 = dict(w)
	w2.pop("cc_line_history")
	check("OW: no CC order -> same points without the CC history", a == ow.find_points(w2))


try:
	main()
	order_watch()
finally:
	frappe.db.rollback()
	frappe.set_user("Administrator")
	print(f"\nPO approval by Cost Center: {RESULTS['pass']} passed, {RESULTS['fail']} failed")
	for f in RESULTS["fails"][:40]:
		print("  FAIL", f)
	frappe.destroy()
sys.exit(1 if RESULTS["fail"] else 0)
