"""Production Run Time + release time on an old day (2 Dec 2026) — demo-only test suite.

Every write happens inside one transaction that ends with rollback (nothing is kept).
Covers: posting_slot with a Run Time and with follow, release_slot (1 s after the latest
same-day inflow into the run's source warehouse, else 23:57), check_stock_available at that
moment, the shortage message, and the Run Time rules in _validate_production_date.

Usage:
    cd /home/frappe/frappe-bench/sites
    sudo -u frappe env FRAPPE_SITE=<demo site> ../env/bin/python \
        ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_production_run_time.py
Exit code: 0 = all passed, 1 = failures.
"""

import os
import sys

import frappe

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
RESULTS = []


def test(name, fn):
	try:
		fn()
		RESULTS.append((name, True, ""))
		print(f"  PASS  {name}")
	except Exception as e:  # noqa: BLE001 — a test harness reports every failure
		RESULTS.append((name, False, str(e)[:300]))
		print(f"  FAIL  {name} :: {str(e)[:300]}")


def _throws(fn, needle):
	try:
		fn()
	except frappe.ValidationError as e:
		assert needle in str(e), f"wrong message: {str(e)[:200]}"
		frappe.clear_messages()
		return
	raise AssertionError(f"did not throw ({needle})")


def run():
	from frappe.utils import add_days, nowdate, getdate, get_datetime, now_datetime, add_to_date
	from trustbit_ethanol.ts_gate_entry import ts_production_wo as wo
	from trustbit_ethanol.ts_gate_entry import ts_production_api as api

	frappe.set_user("Administrator")
	D = add_days(nowdate(), -1)
	company = frappe.db.get_value("Company", {"abbr": "BBPL"}, "name") or frappe.defaults.get_global_default("company")
	abbr = frappe.db.get_value("Company", company, "abbr")
	item = frappe.db.get_value("Item", {"is_stock_item": 1, "disabled": 0, "has_variants": 0,
	                                    "has_batch_no": 0, "has_serial_no": 0}, "name")
	other_item = frappe.db.get_value("Item", {"is_stock_item": 1, "disabled": 0, "has_variants": 0,
	                                          "has_batch_no": 0, "has_serial_no": 0,
	                                          "name": ["!=", item]}, "name")
	parent_wh = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1}, "name")
	wh = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "RT Test Source", "company": company,
	                     "parent_warehouse": parent_wh}).insert(ignore_permissions=True).name
	to_wh = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "RT Test Target", "company": company,
	                        "parent_warehouse": parent_wh}).insert(ignore_permissions=True).name

	def receipt(t, qty=100, it=None):
		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Material Receipt"
		se.company = company
		se.set_posting_time = 1
		se.posting_date, se.posting_time = D, t
		se.append("items", {"item_code": it or item, "qty": qty, "t_warehouse": wh, "basic_rate": 10,
		                    "allow_zero_valuation_rate": 1})
		se.flags.ignore_permissions = True
		se.insert()
		se.submit()
		return se

	def stub(it=None, name=None):
		se = frappe.new_doc("Stock Entry")
		se.name = name
		se.append("items", {"item_code": it or item, "s_warehouse": wh, "qty": 1})
		return se

	def draft_transfer(qty, run_time=None):
		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Material Transfer"
		se.company = company
		wo.stamp_posting(se, D, "release", run_time=run_time)
		se.append("items", {"item_code": item, "qty": qty, "s_warehouse": wh, "t_warehouse": to_wh})
		se.flags.ignore_permissions = True
		se.insert()
		return se

	t = lambda at: str(at[1])[:8]  # noqa: E731

	# ── A. posting_slot / norm_time ─────────────────────────────────────
	test("A1 old day, no Run Time -> 23:57", lambda: _eq(t(wo.posting_slot(D, "release")), "23:57:00"))
	test("A2 old day, Run Time 08:30 -> 08:30", lambda: _eq(t(wo.posting_slot(D, "release", run_time="08:30:00")), "08:30:00"))
	test("A3 Run Time only moves the release step", lambda: _eq(t(wo.posting_slot(D, "manufacture", run_time="08:30:00")), "23:58:00"))
	test("A4 today + Run Time 00:01 -> today 00:01", lambda: _eq(
		(str(wo.posting_slot(nowdate(), "release", run_time="00:01")[0]), t(wo.posting_slot(nowdate(), "release", run_time="00:01"))),
		(nowdate(), "00:01:00")))
	test("A5 today, no Run Time -> now", lambda: _assert(
		abs((get_datetime("{0} {1}".format(*wo.posting_slot(nowdate(), "release"))) - now_datetime()).total_seconds()) < 5))
	test("A6 norm_time forms", lambda: _eq(
		[wo.norm_time(v) for v in ("8:30", "08:30:00.000000", None, "", "  ")], ["08:30:00", "08:30:00", None, None, None]))

	# ── B. follow: successors 1 s after a Run-Time release ─────────────
	r0830 = receipt("08:30:00", qty=1, it=other_item)  # stands in for a release posted at 08:30
	test("B1 manufacture follows 08:30 release -> 08:30:01", lambda: _eq(
		t(wo.posting_slot(D, "manufacture", after_se=r0830.name, follow=True)), "08:30:01"))
	test("B2 without follow keeps 23:58 (unchanged behaviour)", lambda: _eq(
		t(wo.posting_slot(D, "manufacture", after_se=r0830.name)), "23:58:00"))

	# ── C. release_slot automatic time ─────────────────────────────────
	test("C1 nothing came in -> 23:57", lambda: _eq(t(wo.release_slot(stub(), D)), "23:57:00"))
	receipt("12:00:00", qty=5)
	test("C2 inflow at 12:00 (before 23:57) -> 23:57", lambda: _eq(t(wo.release_slot(stub(), D)), "23:57:00"))
	r2358 = receipt("23:58:00")
	test("C3 inflow at 23:58 -> 23:58:01 (today's PROD-2026-00002 case)", lambda: _eq(t(wo.release_slot(stub(), D)), "23:58:01"))
	test("C4 other item's inflow ignored -> 23:57", lambda: _eq(t(wo.release_slot(stub(other_item), D)), "23:57:00"))
	test("C5 Run Time wins over the automatic time", lambda: _eq(t(wo.release_slot(stub(), D, "10:00")), "10:00:00"))
	test("C6 today -> now (no automatic time)", lambda: _assert(
		abs((get_datetime("{0} {1}".format(*wo.release_slot(stub(), nowdate()))) - now_datetime()).total_seconds()) < 5))
	test("C7 its own voucher is not counted", lambda: _eq(t(wo.release_slot(stub(name=r2358.name), D)), "23:57:00"))

	# ── D. stock check at the release moment ────────────────────────────
	d_auto = draft_transfer(150)
	test("D1 old day, empty Run Time: 105 there after 23:58 -> 45 short", lambda: _short(
		wo.check_stock_available(d_auto.name, base_date=D), 105, "23:58"))
	d_ok = draft_transfer(100)
	test("D2 old day, empty Run Time: 100 needed, 105 there -> passes", lambda: _eq(
		wo.check_stock_available(d_ok.name, base_date=D), []))
	test("D3 Run Time 10:00: only 0 there -> short, time 10:00", lambda: _short(
		wo.check_stock_available(d_ok.name, base_date=D, run_time="10:00:00"), 0, "10:00"))
	test("D4 Run Time 13:00: 5 there -> short", lambda: _short(
		wo.check_stock_available(d_ok.name, base_date=D, run_time="13:00:00"), 5, "13:00"))
	test("D5 Run Time 23:59: passes", lambda: _eq(
		wo.check_stock_available(d_ok.name, base_date=D, run_time="23:59:00"), []))
	test("D6 submit-stage path (stamped draft, no base_date) uses the automatic time", lambda: _eq(
		wo.check_stock_available(d_ok.name), []))
	d_rt = draft_transfer(100, run_time="10:00:00")
	test("D7 draft stamped with Run Time 10:00", lambda: _eq(str(d_rt.posting_time)[:8], "10:00:00"))
	r2358.reload()
	r2358.cancel()
	test("D8 cancelled 23:58 inflow -> back to 23:57 and short", lambda: _short(
		wo.check_stock_available(d_ok.name, base_date=D), 5, "23:57"))

	# ── E. message ──────────────────────────────────────────────────────
	sh = [{"item_code": item, "warehouse": wh, "required": 100, "available": 5, "as_of": D, "as_of_time": "10:00"}]
	test("E1 message names the time", lambda: _throws(
		lambda: api.throw_stock_shortage(sh, D, run="PROD-X", stage="submit"), "at 10:00"))
	test("E2 run with a Run Time gets the Run Time hint at submit", lambda: _throws(
		lambda: api.throw_stock_shortage(sh, D, run="PROD-X", stage="submit", run_time="10:00:00"),
		"change its <b>Run Time</b>"))
	test("E3 no Run Time hint at release (run is locked then)", lambda: _not_in(
		lambda: api.throw_stock_shortage(sh, D, run="PROD-X", stage="approve", run_time="10:00:00"),
		"change its <b>Run Time</b>"))
	test("E5 run without a Run Time gets no Run Time hint", lambda: _not_in(
		lambda: api.throw_stock_shortage(sh, D, run="PROD-X", stage="submit"), "change its <b>Run Time</b>"))
	test("E4 old shape (no as_of_time) still works", lambda: _throws(
		lambda: api.throw_stock_shortage([dict(sh[0], as_of_time=None)], D), "Not enough Stock on"))

	# ── F. rules on the run ─────────────────────────────────────────────
	def pe(**kw):
		d = frappe.new_doc("TS Production Entry")
		d.update(dict({"company": company, "flow_type": "Single", "posting_date": D}, **kw))
		return d
	later = add_to_date(now_datetime(), hours=1)
	if later.date() == getdate(nowdate()):
		test("F1 today + future Run Time refused", lambda: _throws(
			lambda: api._validate_production_date(pe(posting_date=nowdate(), run_time=later.strftime("%H:%M:%S"))),
			"Pick an earlier time"))
	test("F2 old day + Run Time 23:00 accepted", lambda: api._validate_production_date(pe(run_time="23:00:00")))
	for bad in ("25:00", "8.30", "abc", "18:61", "1830"):
		test(f"F7 Run Time '{bad}' refused", lambda bad=bad: _throws(
			lambda: api._validate_production_date(pe(run_time=bad)), "24-hour time"))
	def _norm():
		d = pe(run_time=" 8:05 ")
		api._validate_production_date(d)
		_eq(d.run_time, "08:05:00")
	test("F8 ' 8:05 ' saved as 08:05:00", _norm)
	def _spaces():
		d = pe(run_time="   ")
		api._validate_production_date(d)
		_eq(d.run_time, None)
	test("F10 Run Time of spaces saved as empty", _spaces)
	test("F9 empty Run Time stays empty on a new run", lambda: _assert(
		not frappe.new_doc("TS Production Entry").get("run_time")))
	test("F3 Multiple + Run Time refused", lambda: _throws(
		lambda: api._validate_production_date(pe(flow_type="Multiple", posting_date=nowdate(), run_time="00:00:01")),
		"Multiple"))
	test("F4 today + past Run Time accepted", lambda: api._validate_production_date(
		pe(posting_date=nowdate(), run_time="00:00:01")))
	locked = frappe.db.get_value("TS Production Entry", {"ts_variance_status": ["!=", "Draft"]},
	                             ["name"], as_dict=True)
	if locked:
		def _change_time():
			d = frappe.get_doc("TS Production Entry", locked.name)
			d.run_time = "07:07:07"
			api._validate_production_date(d)
		test("F5 Run Time locked after Draft", lambda: _throws(_change_time, "Run Time cannot change"))
		test("F6 untouched locked run passes", lambda: api._validate_production_date(
			frappe.get_doc("TS Production Entry", locked.name)))

	# ── G. meta + page stamp ────────────────────────────────────────────
	meta = frappe.get_meta("TS Production Entry")
	test("G1 run_time is a Time field after posting_date", lambda: _eq(
		(meta.get_field("run_time").fieldtype,
		 [f.fieldname for f in meta.fields].index("run_time") - [f.fieldname for f in meta.fields].index("posting_date")),
		("Data", 1)))
	test("G2 run_time is not required", lambda: _eq(meta.get_field("run_time").reqd, 0))
	test("G3 page stamp", lambda: _eq(str(frappe.db.get_value("Page", "production-logging", "modified"))[:19],
	                                  frappe.get_file_json(frappe.get_app_path("trustbit_ethanol", "ts_gate_entry", "page",
	                                      "production_logging", "production_logging.json"))["modified"]))


def _eq(a, b):
	assert a == b, f"{a!r} != {b!r}"


def _assert(c):
	assert c


def _short(rows, available, time):
	assert rows, "expected a shortage"
	assert abs(rows[0]["available"] - available) < 1e-6, f"available {rows[0]['available']} != {available}"
	assert rows[0]["as_of_time"] == time, f"time {rows[0]['as_of_time']} != {time}"


def _not_in(fn, needle):
	try:
		fn()
	except frappe.ValidationError as e:
		assert needle not in str(e), "hint shown"
		frappe.clear_messages()
		return
	raise AssertionError("did not throw")


if __name__ == "__main__":
	frappe.init(site=SITE, sites_path=".")
	frappe.connect()
	if "erpbbpl" in SITE:
		print("Refusing to run on production.")
		sys.exit(1)
	try:
		run()
	finally:
		frappe.db.rollback()
	ok = sum(1 for r in RESULTS if r[1])
	print(f"\n{ok}/{len(RESULTS)} passed")
	sys.exit(0 if ok == len(RESULTS) else 1)
