"""MST report tests. CP1: masters, month sheet, Create forms, form access. Demo only; every write is
rolled back at the end (real MST masters are switched off inside the transaction, then restored).

Usage (same shape as test_regression.py):
    cd /home/frappe/frappe-bench/sites && sudo -u frappe ../env/bin/python \
        ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_mst_report.py
Exit code: 0 = all passed, 1 = failures.
"""

import os
import sys

import frappe

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
RESULTS = []
FORM, SHEET = "TS MST Form", "TS MST Sheet"
REFUSED = (frappe.ValidationError, frappe.PermissionError, frappe.DuplicateEntryError)


def test(name, fn):
	try:
		fn()
		RESULTS.append((name, True, ""))
		print(f"  PASS  {name}")
	except Exception as e:  # noqa: BLE001 — a test harness reports every failure
		RESULTS.append((name, False, str(e)[:300]))
		print(f"  FAIL  {name} :: {type(e).__name__} {str(e)[:300]}")
	finally:
		frappe.set_user("Administrator")
		frappe.clear_messages()


def check(cond, msg="check failed"):
	if not cond:
		raise AssertionError(msg)


def refused(fn):
	try:
		fn()
	except REFUSED:
		frappe.clear_messages()
		return
	raise AssertionError("was not refused")


def new(d, **kw):
	return frappe.get_doc(d).insert(**kw)


def dept(name, **kw):
	return new({"doctype": "TS MST Department", "department_name": name, **kw})


def head(no, name, department=None, **kw):
	return new({"doctype": "TS MST Cost Head", "head_no": no, "head_name": name, "department": department, **kw})


def user(tag, roles):
	return new({"doctype": "User", "email": f"mst.cp1.{tag}@example.com", "first_name": f"MST {tag}",
		"send_welcome_email": 0, "roles": [{"role": r} for r in roles]}, ignore_permissions=True).name


def run():
	frappe.init(site=SITE)
	frappe.connect()
	frappe.set_user("Administrator")
	from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_sheet import ts_mst_sheet as sh_mod

	try:
		_run(sh_mod)
	finally:
		frappe.set_user("Administrator")
		frappe.db.rollback()
	failed = [r for r in RESULTS if not r[1]]
	print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
	sys.exit(1 if failed else 0)


def _run(sh_mod):
	frappe.db.sql("update `tabTS MST Cost Head` set disabled = 1")
	frappe.db.sql("update `tabTS MST Department` set disabled = 1, is_all_heads = 0")
	company, abbr = frappe.db.get_value("Company", {}, ["name", "abbr"])
	a, b = dept("ZT Dept A"), dept("ZT Dept B")
	h1 = head(901, "ZT Coal", a.name, budget_basis="Per Litre", default_budget=5,
		maps=[{"map_type": "Cost Center", "cost_center": frappe.db.get_value("Cost Center", {"is_group": 0})}])
	head(902, "ZT Process", a.name, budget_basis="Per Litre", default_budget=2)
	head(903, "ZT Electrical", b.name, budget_basis="Fixed Monthly", default_budget=150000)
	head(904, "ZT Capex", b.name, section="Non-Ethanol")
	grain = head(905, "ZT Grain", a.name, section="Excluded", budget_basis="Per Litre", default_budget=9)
	coord, dept_a = user("coord", ["Accounts User"]), user("depta", ["TS MST User"])
	no_up, ceo = user("noup", ["TS MST User"]), user("ceo", ["CEO"])
	new({"doctype": "User Permission", "user": dept_a, "allow": "TS MST Department", "for_value": a.name,
		"apply_to_all_doctypes": 0, "applicable_for": FORM})

	# masters
	test("dept: department with heads cannot become the single form",
		lambda: refused(lambda: (a.reload(), setattr(a, "is_all_heads", 1), a.save())))
	allh = dept("ZT All heads", is_all_heads=1)
	test("dept: name with / refused", lambda: refused(lambda: dept("ZT X/Y")))
	test("dept: second single-form department refused", lambda: refused(lambda: dept("ZT All 2", is_all_heads=1)))
	test("head: name with | refused", lambda: refused(lambda: head(906, "ZT A|B", a.name)))
	test("head: Head No. 0 refused", lambda: refused(lambda: head(0, "ZT Zero", a.name)))
	test("head: no department refused", lambda: refused(lambda: head(907, "ZT Nodept")))
	test("head: single-form department refused", lambda: refused(lambda: head(908, "ZT On all", allh.name)))

	def t_excluded():
		grain.reload()
		assert grain.department is None and grain.budget_basis == "None" and grain.default_budget == 0
	test("head: Excluded clears department and budget", t_excluded)
	cc = h1.maps[0].cost_center
	test("map: same cost center twice in a head refused", lambda: refused(lambda: head(909, "ZT Dup", a.name,
		maps=[{"map_type": "Cost Center", "cost_center": cc}, {"map_type": "Cost Center", "cost_center": cc}])))
	test("map: cost center already on another head refused", lambda: refused(lambda: head(910, "ZT Taken", a.name,
		maps=[{"map_type": "Cost Center", "cost_center": cc}])))

	def t_item_rule():
		item = frappe.db.get_value("Item", {"disabled": 0})
		h = head(911, "ZT Item rule", a.name, maps=[{"map_type": "Item", "item_code": item, "cost_center": cc}])
		assert h.maps[0].cost_center is None and h.maps[0].item_code == item
	test("map: item rule drops a stray cost center", t_item_rule)

	# sheet
	frappe.set_user(coord)
	s = new({"doctype": SHEET, "company": company, "month": "2099-01-17", "litres": 1000, "last_fetch_note": "x",
		"grain_amount": 99, "budgets": [{"cost_head": "ZT Coal", "budget": 6, "default_budget": 1},
		{"cost_head": "ZT Grain", "budget": 1}], "sheet_lines": [{"item_name": "forged", "qty": 1}]})
	frappe.set_user("Administrator")

	def t_name():
		assert s.name == f"MST-{abbr}-2099-01", s.name
		assert str(s.month) == "2099-01-01" and str(s.from_date) == "2099-01-01" and str(s.to_date) == "2099-01-31"
	test("sheet: name, month on the 1st, from/to", t_name)

	def t_budgets():
		rows = {r.cost_head: r for r in s.budgets}
		assert set(rows) == {"ZT Coal", "ZT Process", "ZT Electrical", "ZT Capex", "ZT Item rule"}, set(rows)
		assert rows["ZT Coal"].budget == 6 and rows["ZT Coal"].default_budget == 5, "default comes from the master"
		assert rows["ZT Process"].budget == 2 and rows["ZT Capex"].budget == 0
	test("sheet: budgets from the master, excluded head left out, typed budget kept", t_budgets)
	test("sheet: server fields and lines ignored on insert",
		lambda: check(s.last_fetch_note is None and not s.grain_amount and not s.sheet_lines))
	test("sheet: second sheet for the same month refused", lambda: refused(lambda: new(
		{"doctype": SHEET, "company": company, "month": "2099-01-05"})))

	def t_update():
		d = frappe.get_doc(SHEET, s.name)
		coal = next(r for r in d.budgets if r.cost_head == "ZT Coal")
		coal.budget, coal.default_budget, coal.cost_head = 7, 99, "ZT Process"
		d.remove(next(r for r in d.budgets if r.cost_head == "ZT Electrical"))
		d.append("budgets", {"cost_head": "ZT Grain", "budget": 3})
		d.last_fetch_by, d.grain_lines = "Administrator", 5
		d.append("sheet_lines", {"item_name": "forged"})
		d.save()
		d.reload()
		rows = {r.cost_head: r for r in d.budgets}
		assert rows["ZT Coal"].budget == 7 and rows["ZT Coal"].default_budget == 5, "only budget is editable"
		assert "ZT Electrical" in rows and "ZT Grain" not in rows and len(d.budgets) == 5
		assert not d.last_fetch_by and not d.grain_lines and not d.sheet_lines
	test("sheet: update keeps only budget edits; rows and server fields restored", t_update)
	test("sheet: budget rows keep owner and creation after a save", lambda: check(not frappe.db.count(
		"TS MST Sheet Head", {"parent": s.name, "owner": ("is", "not set")})))

	def t_rows_alone():  # REST /api/resource/<child>/<row> saves or deletes the row by itself
		frappe.set_user(coord)
		row = frappe.get_doc("TS MST Sheet Head", frappe.db.get_value("TS MST Sheet Head", {"parent": s.name}))
		row.default_budget = 1
		refused(row.save)
		refused(row.delete)
		refused(lambda: new({"doctype": "TS MST Sheet Head", "parent": s.name, "parenttype": SHEET,
			"parentfield": "budgets", "cost_head": "ZT Coal", "budget": 1}))
		frappe.set_user("Administrator")
		m = frappe.get_doc("TS MST Cost Head Map", h1.maps[0].name)
		m.cost_center = None
		refused(m.save)
		refused(lambda: new({"doctype": "TS MST Line", "parent": s.name, "parenttype": SHEET,
			"parentfield": "sheet_lines", "item_name": "forged"}))
	test("child rows: saving, adding or deleting a row on its own is refused", t_rows_alone)

	# create forms
	test("create_forms is POST-only",
		lambda: check(frappe.allowed_http_methods_for_whitelisted_func[sh_mod.create_forms] == ["POST"]))
	test("create_forms: department user refused", lambda: (frappe.set_user(dept_a), refused(lambda: sh_mod.create_forms(s.name))))
	test("create_forms: CEO (read only) refused", lambda: (frappe.set_user(ceo), refused(lambda: sh_mod.create_forms(s.name))))

	def t_create():
		frappe.set_user(coord)
		assert sh_mod.create_forms(s.name) == 2
		assert sh_mod.create_forms(s.name) == 0, "second press makes nothing"
		forms = frappe.get_all(FORM, filters={"sheet": s.name}, fields=["name", "department", "status"], order_by="name")
		assert [f.name for f in forms] == [f"{s.name}-ZT Dept A", f"{s.name}-ZT Dept B"], forms
		assert {f.status for f in forms} == {"Not started"}
	test("create_forms: one form per department with heads, safe to press twice", t_create)

	def t_version_locked():
		d = frappe.get_doc(SHEET, s.name)
		d.version = "Single form"
		refused(d.save)
	test("sheet: way of filling locked once forms exist", t_version_locked)

	def t_single():
		s2 = new({"doctype": SHEET, "company": company, "month": "2099-02-01", "version": "Department forms"})
		s2.version = "Single form"
		s2.save()  # free while it has no forms
		assert sh_mod.create_forms(s2.name) == 1
		assert frappe.get_all(FORM, filters={"sheet": s2.name}, pluck="department") == ["ZT All heads"]
	test("create_forms: single form = the all-heads department", t_single)

	def t_duplicate():
		c = frappe.copy_doc(frappe.get_doc(SHEET, s.name))
		c.month = "2099-03-01"
		c.insert()
		assert next(r for r in c.budgets if r.cost_head == "ZT Coal").budget == 7 and c.version == "Department forms"
		assert not c.sheet_lines and not c.last_fetch_at
	test("sheet: Duplicate carries budgets and version, not lines", t_duplicate)

	# form access
	fa, fb = f"{s.name}-ZT Dept A", f"{s.name}-ZT Dept B"
	test("form: hand-made form refused (even Administrator)", lambda: refused(lambda: new(
		{"doctype": FORM, "sheet": s.name, "department": allh.name})))
	test("form: delete refused", lambda: refused(lambda: frappe.delete_doc(FORM, fa)))
	test("form: no role can create, delete or export", lambda: check(not [p for p in frappe.get_meta(FORM).permissions
		if p.create or p.delete or p.export]))

	def t_list():
		frappe.set_user(dept_a)
		assert frappe.get_list(FORM, filters={"sheet": s.name}, pluck="name") == [fa]
		assert frappe.has_permission(FORM, "read", doc=fa) and not frappe.has_permission(FORM, "read", doc=fb)
		assert not frappe.has_permission(SHEET, "read", doc=s.name), "department users only select sheets"
	test("form: department user sees only its own form", t_list)

	def t_tamper():
		frappe.set_user(dept_a)
		d = frappe.get_doc(FORM, fa)
		d.status, d.completed_by, d.red_count, d.total_amount = "Complete", dept_a, 5, 9
		d.append("lines", {"item_name": "typed early", "qty": 1, "rate": 1})
		d.save()
		d.reload()
		assert d.status == "Not started" and not d.completed_by
		assert not d.red_count and not d.total_amount and not d.lines
	test("form: own form saves; control fields and lines restored", t_tamper)

	def t_move_dept():
		frappe.set_user(dept_a)
		d = frappe.get_doc(FORM, fa)
		d.department = "ZT Dept B"
		refused(d.save)
	test("form: department user cannot re-point its form", t_move_dept)

	def t_coord_dept():
		frappe.set_user(coord)
		d = frappe.get_doc(FORM, fa)
		d.department, d.sheet = "ZT Dept B", f"MST-{abbr}-2099-02"  # a real sheet, so link checks pass
		d.save()
		d.reload()
		assert d.department == "ZT Dept A" and d.sheet == s.name
		assert str(d.month) == "2099-01-01" and d.company == company
	test("form: coordinator cannot re-point a form either", t_coord_dept)

	def t_sheet_swap():
		frappe.set_user(dept_a)
		d = frappe.get_doc(FORM, fa)
		d.sheet = f"MST-{abbr}-2099-02"  # its month would be fetched in before validate runs
		d.save()
		d.reload()
		assert d.sheet == s.name and str(d.month) == "2099-01-01" and d.company == company
	test("form: department user sending another sheet keeps month and company", t_sheet_swap)

	def t_up_other_doctype():
		frappe.set_user("Administrator")
		new({"doctype": "User Permission", "user": no_up, "allow": "TS MST Department", "for_value": a.name,
			"apply_to_all_doctypes": 0, "applicable_for": "TS MST Cost Head"})
		frappe.set_user(no_up)
		refused(lambda: frappe.get_doc(FORM, fa).save())
	test("form: a User Permission for another doctype does not let a user save", t_up_other_doctype)
	test("form: other department's form refused",
		lambda: (frappe.set_user(dept_a), refused(lambda: frappe.get_doc(FORM, fb).save())))
	test("form: TS MST User with no User Permission cannot save",
		lambda: (frappe.set_user(no_up), refused(lambda: frappe.get_doc(FORM, fa).save())))
	test("form: CEO reads, cannot write", lambda: (frappe.set_user(ceo), check(frappe.has_permission(FORM, "read", doc=fa)),
		refused(lambda: frappe.get_doc(FORM, fa).save())))
	test("form: coordinator saves any form", lambda: (frappe.set_user(coord), frappe.get_doc(FORM, fb).save()))

	def t_rename():  # Document.rename with validate_rename=false skips Frappe's own write/allow_rename checks
		import json

		from frappe import handler

		class Req:
			method = "GET"
		old_req = getattr(frappe.local, "request", None)
		frappe.local.request, frappe.local.response = Req(), frappe._dict(docs=[])
		try:
			for who, dt, dn in ((dept_a, FORM, fa), (dept_a, "TS MST Department", a.name), (ceo, SHEET, s.name),
					(dept_a, "TS MST Cost Head", "ZT Coal")):
				frappe.db.savepoint("mst_rename")
				frappe.set_user(who)
				try:
					handler.run_doc_method(method="rename", dt=dt, dn=dn,
						args=json.dumps({"name": dn + " X", "validate_rename": False}))
					raise AssertionError(f"{dt} was renamed")
				except frappe.PermissionError:
					pass
				finally:
					frappe.set_user("Administrator")
					frappe.db.rollback(save_point="mst_rename")
					frappe.clear_messages()
				check(frappe.db.exists(dt, dn) and not frappe.db.exists(dt, dn + " X"), f"{dt} changed")
		finally:
			frappe.local.request = old_req
	test("rename: a reader cannot rename a form, department, sheet or head", t_rename)

	def t_name_set():
		d = frappe.get_doc({"doctype": "TS MST Department", "name": "ZT Forced", "department_name": "ZT Real"})
		d.flags.name_set = True  # what the v2 API sets when a request carries a name
		d.insert()
		check(d.name == "ZT Real", d.name)
	test("names: a name sent with a new department is ignored", t_name_set)


if __name__ == "__main__":
	run()
