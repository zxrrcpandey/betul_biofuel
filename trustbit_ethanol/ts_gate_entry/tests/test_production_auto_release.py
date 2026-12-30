"""Automatic raw-material release on Submit (18 Dec 2026) — demo-only test suite.

frappe.db.commit is replaced by a no-op and each case ends with a rollback, so nothing is kept.
Usage (from sites/): sudo -u frappe env FRAPPE_SITE=<demo site> ../env/bin/python <this file>
Exit code: 0 = all passed, 1 = failures.
"""

import os
import sys

import frappe
from frappe.utils import add_days, flt, nowdate

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
RESULTS = []
PM = OTHER = None  # two production users without an admin or Stores role, picked in run()


def run():
	global PM, OTHER
	from trustbit_ethanol.ts_gate_entry import ts_production_api as api
	from trustbit_ethanol.ts_gate_entry import ts_production_release as rel
	from trustbit_ethanol.ts_gate_entry import ts_production_dept_release as dept

	users = [u for u, in frappe.db.sql("""SELECT e.owner FROM `tabTS Production Entry` e JOIN tabUser u ON u.name = e.owner
		WHERE u.enabled = 1 GROUP BY e.owner ORDER BY COUNT(*) DESC""")]
	PM, OTHER = [u for u in users if rel._is_production_manager(u) and not rel._is_admin(u)
	             and not rel._is_store_manager(u)][:2]
	claimed = dept._warehouse_to_category()
	stores = api._get_settings()["release_source_warehouse"]
	bom = None
	steam_wh = next(w for w, c in claimed.items() if "Steam" in c)
	# a Single-flow BOM with a steam item: the RS BOM of the newest run that used a department warehouse
	src = frappe.db.sql("""SELECT r.name, r.bom FROM `tabTS Production Entry` r
		JOIN `tabTS Production Material` m ON m.parent = r.name
		JOIN `tabBOM` b ON b.name = r.bom AND b.is_active = 1 AND b.docstatus = 1
		WHERE m.source_warehouse = %s AND IFNULL(r.flow_type, 'Single') = 'Single'
		ORDER BY r.creation DESC LIMIT 1""", steam_wh, as_dict=True)[0]
	bom = src.bom
	tmpl = frappe.get_doc("TS Production Entry", src.name)
	print("template", src.name, bom)

	def switch(on):
		frappe.db.set_single_value("TS Settings", "ts_production_auto_release", on)
		frappe.clear_document_cache("TS Settings", "TS Settings")

	def stock(rows):
		"""Receive enough of every material in its own warehouse, 3 days ago."""
		se = frappe.new_doc("Stock Entry")
		se.purpose = se.stock_entry_type = "Material Receipt"
		se.company, se.set_posting_time = tmpl.company, 1
		se.posting_date, se.posting_time = add_days(nowdate(), -3), "01:00:00"
		for m in rows:
			se.append("items", {"item_code": m["item_code"], "qty": flt(m["actual_qty"]) * 5 + 10,
			                    "uom": m["uom"], "t_warehouse": m["source_warehouse"], "basic_rate": 10})
		se.flags.ignore_permissions = True
		se.insert()
		se.submit()

	def make(owner=None, distribution=0, days=0, give_stock=True, short=None):
		frappe.set_user("Administrator")
		mats = [{"item_code": m.item_code, "actual_qty": m.actual_qty, "uom": m.uom,
		         "source_warehouse": m.source_warehouse if m.source_warehouse in claimed else stores}
		        for m in tmpl.materials if flt(m.actual_qty) > 0]
		if short:
			stock(mats)
			m = next(m for m in mats if m["source_warehouse"] == short)
			m["actual_qty"] = flt(frappe.db.get_value("Bin", {"item_code": m["item_code"], "warehouse": short},
			                                          "actual_qty")) + 100
		elif give_stock:
			stock(mats)
		frappe.set_user(owner or PM)
		return frappe.get_doc({"doctype": "TS Production Entry", "bom": bom, "standard_batches": 1,
			"actual_produced_qty": tmpl.actual_produced_qty, "posting_date": add_days(nowdate(), days),
			"ts_byproduct_distribution": distribution, "materials": mats,
			"byproducts": [{"item_code": b.item_code, "actual_qty": b.actual_qty, "uom": b.uom,
			                "rate": b.rate, "target_warehouse": b.target_warehouse} for b in tmpl.byproducts],
		}).insert()

	def slots(d):
		return frappe.get_all("TS Production Release Slot", {"production_entry": d.name},
		                      ["name", "status", "released_by", "released_at", "notified_at", "category"])

	def bells(d):
		names = [d.name] + [s.name for s in slots(d)]
		return frappe.db.count("Notification Log", {"document_name": ["in", names]})

	def throws(fn, exc=frappe.ValidationError):
		try:
			fn()
		except exc as e:
			return str(e)
		raise AssertionError("did not throw")

	def off_keeps_gate():
		switch(0)
		d = make()
		out = rel.submit_for_release(d.name)
		d.reload()
		assert out["ts_variance_status"] == d.ts_variance_status == "Pending Stores Release", out
		assert slots(d) and all(s.status == "Pending" for s in slots(d)), slots(d)
		assert frappe.db.get_value("Stock Entry", d.release_stock_entry, "docstatus") == 0
		frappe.set_user(PM)
		throws(lambda: rel.approve_release(d.name), frappe.PermissionError)

	def on_completes():
		switch(1)
		d = make()
		out = rel.submit_for_release(d.name)
		d.reload()
		assert out["auto_released"] and out["ok"] and out["ts_variance_status"] == "Completed", out
		assert d.ts_variance_status == "Completed" and d.released_by == d.submitted_by == PM
		s = slots(d)
		assert s and all(x.status == "Released" and x.released_by == PM and x.released_at
		                 and not x.notified_at for x in s), s
		se = frappe.get_doc("Stock Entry", d.release_stock_entry)
		assert se.docstatus == 1
		want = {m.item_code: flt(m.actual_qty) for m in d.materials}
		assert {r.item_code: flt(r.qty) for r in se.items} == want, "quantities differ"
		steam = [r for r in se.items if r.s_warehouse == steam_wh]
		assert steam, "steam did not come from the Boiler warehouse"
		mfg = frappe.get_doc("Stock Entry", d.linked_stock_entry)
		assert mfg.docstatus == 1 and mfg.purpose == "Manufacture"
		assert frappe.db.count("Stock Ledger Entry", {"voucher_no": se.name, "is_cancelled": 0}) == 2 * len(se.items)
		assert frappe.session.user == PM, frappe.session.user
		assert not frappe.db.exists("Notification Log", {"document_name": d.name, "subject": ["like", "Release pending%"]})
		assert frappe.db.exists("Comment", {"reference_name": d.name, "content": ["like", "%Automatic release on Submit%"]})

	def on_distribution():
		switch(1)
		d = make(distribution=1)
		out = rel.submit_for_release(d.name)
		assert out["ok"] and out["ts_variance_status"] == "Awaiting Distribution", out
		assert not frappe.db.exists("Stock Entry", {"work_order": out["work_order"], "purpose": "Manufacture"})
		d.reload()
		fg = api._get_settings()["fg_warehouse"]
		rows = [{"item_code": d.production_item, "warehouse": fg, "qty": d.actual_produced_qty, "uom": d.production_uom}]
		rows += [{"item_code": b.item_code, "warehouse": b.target_warehouse or fg, "qty": b.actual_qty, "uom": b.uom}
		         for b in d.byproducts if flt(b.actual_qty) > 0]
		assert rel.complete_single_distribution(d.name, frappe.as_json(rows))["ts_variance_status"] == "Completed"

	def on_backdated():
		switch(1)
		d = make(days=-1)
		out = rel.submit_for_release(d.name)
		d.reload()
		for n in (d.release_stock_entry, d.linked_stock_entry):
			assert str(frappe.db.get_value("Stock Entry", n, "posting_date")) == add_days(nowdate(), -1), n
		assert out["back_dated"] and out["ok"]

	def short_of(wh):
		def fn():
			switch(1)
			d = make(short=wh)
			before = {k: frappe.db.count(k) for k in ("Work Order", "Stock Entry", "TS Production Release Slot")}
			frappe.db.savepoint("before_submit")
			real, frappe.db.rollback = frappe.db.rollback, (lambda **k: ROLLBACK(save_point="before_submit"))
			try:
				msg = throws(lambda: rel.submit_for_release(d.name))
			finally:
				frappe.db.rollback = real
			assert "Not enough Stock" in msg and "Submit & Release" in msg, msg[:300]
			assert "not today" not in msg, "same-day run must not say 'not today'"
			assert frappe.db.get_value("TS Production Entry", d.name, "ts_variance_status") == "Draft"
			after = {k: frappe.db.count(k) for k in before}
			assert before == after, (before, after)
		return fn

	def chain_failure_reports_released():
		switch(1)
		d = make()
		eng = rel.wo_engine
		real = eng.submit_manufacture_se
		real_rb = frappe.db.rollback
		def boom(*a, **k):
			frappe.db.savepoint("chain")
			frappe.db.rollback = lambda **kw: ROLLBACK(save_point="chain")
			frappe.throw("planted failure")
		eng.submit_manufacture_se = boom
		try:
			out = rel.submit_for_release(d.name)
		finally:
			eng.submit_manufacture_se, frappe.db.rollback = real, real_rb
		assert out["auto_released"] and not out["ok"] and out["ts_variance_status"] == "Released", out
		assert any("planted failure" in str(m) for m in frappe.message_log), "user not told"
		frappe.clear_messages()
		# the submitter can retry, another production user cannot
		frappe.set_user(OTHER)
		throws(lambda: rel.complete_released_production(d.name), frappe.PermissionError)
		frappe.set_user(PM)
		assert rel.complete_released_production(d.name)["ts_variance_status"] == "Completed"
		assert frappe.db.count("Stock Entry", {"work_order": out["work_order"], "purpose": "Manufacture", "docstatus": 1}) == 1

	def second_submit_refused():
		switch(1)
		d = make()
		rel.submit_for_release(d.name)
		assert "Only a Draft" in throws(lambda: rel.submit_for_release(d.name))

	def waiting_run_untouched():
		switch(0)
		d = make()
		rel.submit_for_release(d.name)
		switch(1)
		d.reload()
		assert d.ts_variance_status == "Pending Stores Release"
		frappe.set_user(PM)
		throws(lambda: rel.approve_release(d.name), frappe.PermissionError)  # still the Stores gate

	def outsider_refused():
		switch(1)
		d = make()
		frappe.set_user("G1 TEST" if frappe.db.exists("User", "G1 TEST") else "Guest")
		throws(lambda: rel.submit_for_release(d.name), frappe.PermissionError)

	def multiple_refused():
		switch(1)
		d = make()
		frappe.db.set_value("TS Production Entry", d.name, "flow_type", "Multiple")
		assert "Multiple-flow" in throws(lambda: rel.submit_for_release(d.name))

	def slot_failure_undoes_submit():
		switch(1)
		d = make()
		real = dept.build_release_slots
		dept.build_release_slots = lambda *a, **k: 1 / 0
		try:
			throws(lambda: rel.submit_for_release(d.name), ZeroDivisionError)
		finally:
			dept.build_release_slots = real

	def setting_is_read():
		switch(0)
		assert api.get_production_settings()["auto_release"] is False and api._submit_label() == "Submit for Release"
		switch(1)
		assert api.get_production_settings()["auto_release"] is True and api._submit_label() == "Submit & Release"
		f = frappe.get_meta("TS Settings").get_field("ts_production_auto_release")
		assert f and f.permlevel == 1 and not f.default

	def field_missing_is_off_without_popup():
		real = api.SETTING_AUTO_RELEASE
		frappe.clear_messages()
		api.SETTING_AUTO_RELEASE = "ts_no_such_field"
		try:
			assert api._setting("ts_no_such_field") is None and frappe.message_log  # the popup this avoids
			frappe.clear_messages()
			assert api.get_production_settings()["auto_release"] is False
			d = make()
			assert rel.submit_for_release(d.name)["ts_variance_status"] == "Pending Stores Release"
			assert not any("ts_no_such_field" in str(m) for m in frappe.message_log), frappe.message_log
		finally:
			api.SETTING_AUTO_RELEASE = real

	def awaiting(**k):
		switch(1)
		d = make(distribution=1, **k)
		assert rel.submit_for_release(d.name)["ts_variance_status"] == "Awaiting Distribution"
		d.reload()
		return d

	def split(d, wh):
		rows = [{"item_code": d.production_item, "warehouse": wh, "qty": d.actual_produced_qty}]
		rows += [{"item_code": b.item_code, "warehouse": wh, "qty": b.actual_qty} for b in d.byproducts if flt(b.actual_qty) > 0]
		return rel.complete_single_distribution(d.name, frappe.as_json(rows))

	def mine(d):
		return next((r for r in rel.get_awaiting_distributions() if r.name == d.name), None)

	def output_warehouse_is_remembered():
		d = awaiting()
		leaf = frappe.get_all("Warehouse", {"company": d.company, "is_group": 0, "disabled": 0}, pluck="name", order_by="name")
		wh = next(w for w in leaf[5:] if w != mine(d).fg_warehouse)
		assert split(d, wh)["ts_variance_status"] == "Completed"
		r = mine(awaiting())
		assert r.fg_warehouse == wh and all(b.target_warehouse == wh for b in r.byproducts), r
		frappe.db.set_value("Warehouse", wh, "disabled", 1)
		r = mine(r)
		assert r.fg_warehouse != wh and all(b.target_warehouse != wh for b in r.byproducts), "a closed warehouse was offered"
		assert rel._usable_warehouse("No Such Warehouse", d.company) is None and rel._usable_warehouse(None, d.company) is None

	def similar_runs_are_listed():
		switch(1)
		d1 = make()
		day = str(d1.posting_date)
		names = lambda **k: [r.name for r in rel.get_similar_runs(bom, **k)]
		assert d1.name not in names(posting_date=day), "a Draft is not a submitted run"
		rel.submit_for_release(d1.name)
		d2 = make()
		hit = next(r for r in rel.get_similar_runs(bom, day, d2.name) if r.name == d1.name)
		assert hit.by and "owner" not in hit and flt(hit.actual_produced_qty) == flt(d1.actual_produced_qty), hit
		assert d1.name in names() and d1.name not in names(posting_date=day, exclude=d1.name)
		assert d1.name not in names(posting_date=add_days(day, -1))
		assert rel.submit_for_release(d2.name)["ok"], "it is only a warning"
		frappe.set_user("Guest")
		throws(lambda: rel.get_similar_runs(bom), frappe.PermissionError)

	def shortage_names_the_waiting_run():
		d = awaiting()
		wh = api._get_settings()["fg_warehouse"]
		short = lambda day, w=wh: throws(lambda: api.throw_stock_shortage(
			[{"item_code": d.production_item, "warehouse": w, "required": 5, "available": 0}], day, run=d.name))
		msg = short(nowdate())
		assert "Distribute Output" in msg and "Made in the plant" not in msg and msg.count(d.name) >= 2, msg
		assert d.name not in short(add_days(nowdate(), -1)).split("Then open run")[0], "a later run cannot help an older day"
		split(d, wh)
		assert d.name not in short(nowdate()).split("Then open run")[0]

	def release_cannot_be_cancelled_while_waiting():
		d = awaiting()
		frappe.set_user("Administrator")
		frappe.db.savepoint("c")
		msg = throws(lambda: frappe.get_doc("Stock Entry", d.release_stock_entry).cancel())
		ROLLBACK(save_point="c")
		assert "Distribute Output" in msg and "Production Cascade Delete" in msg, msg
		assert frappe.db.get_value("Stock Entry", d.release_stock_entry, "docstatus") == 1
		frappe.flags.production_cascade_mode = True
		try:
			frappe.get_doc("Stock Entry", d.release_stock_entry).cancel()  # the cascade still can
		finally:
			frappe.flags.production_cascade_mode = False

	def completed_run_cancels_as_before():
		switch(1)
		d = make()
		rel.submit_for_release(d.name)
		d.reload()
		frappe.set_user("Administrator")
		frappe.get_doc("Stock Entry", d.linked_stock_entry).cancel()
		assert frappe.db.get_value(rel.DOCTYPE, d.name, "ts_variance_status") == "Cancelled"
		frappe.get_doc("Stock Entry", d.release_stock_entry).cancel()

	def creators_see_their_own_runs():
		d, other = awaiting(), awaiting()
		user = next(u for u in frappe.get_all("User", {"enabled": 1, "user_type": "System User"}, pluck="name", order_by="name")
		            if not rel._is_admin(u) and not rel._is_production_manager(u))
		frappe.db.set_value(rel.DOCTYPE, d.name, "owner", user, update_modified=False)
		frappe.set_user(user)
		assert mine(d) and not mine(other), rel.get_awaiting_distributions()
		assert all(r.owner == user for r in rel.get_awaiting_distributions())
		frappe.set_user(PM)
		assert mine(d) and mine(other)

	def bom_locked_after_draft():
		switch(0)
		other = frappe.db.get_value("BOM", {"name": ["!=", bom], "docstatus": 1, "company": tmpl.company}, "name")
		company = frappe.db.get_value("Company", {"name": ["!=", tmpl.company]}, "name")
		d = make()
		d.reload()
		d.bom = other
		d.save()  # a Draft run may change its BOM
		d.bom = bom
		d.save()
		rel.submit_for_release(d.name)
		for status in ("Pending Stores Release", "Released", "Awaiting Distribution", "Completed", "Rejected"):
			for flow in ("Single", "Multiple"):
				frappe.db.set_value(rel.DOCTYPE, d.name, {"ts_variance_status": status, "flow_type": flow})
				for user in (PM, "Administrator"):
					frappe.set_user(user)
					for value in (other, None):
						d = frappe.get_doc(rel.DOCTYPE, d.name)
						d.bom = value
						assert "The BOM is locked" in throws(d.save), (status, flow, user, value)
					d = frappe.get_doc(rel.DOCTYPE, d.name)
					d.company = company
					d.save()  # BOM unchanged: still saves, and the read-only company is put back
					assert frappe.db.get_value(rel.DOCTYPE, d.name, ["bom", "company"]) == (bom, tmpl.company)
		frappe.db.set_value(rel.DOCTYPE, d.name, {"ts_variance_status": "Draft", "flow_type": "Single"})
		d = frappe.get_doc(rel.DOCTYPE, d.name)
		d.bom = other
		d.save()  # Draft again (Revise & Reopen): free again

	def quantities_locked_after_draft():
		d = make(distribution=1)
		d.reload()
		d.actual_produced_qty = flt(d.actual_produced_qty) - 1  # a Draft may change
		d.save()
		switch(1)
		rel.submit_for_release(d.name)
		for user in (PM, "Administrator"):
			frappe.set_user(user)
			d.reload()
			d.actual_produced_qty = flt(d.actual_produced_qty) + 1
			assert "Produced quantities are locked" in throws(d.save)
			d.reload()
			if d.byproducts:
				d.byproducts[0].actual_qty = flt(d.byproducts[0].actual_qty) + 1
				assert "Produced quantities are locked" in throws(d.save)
				d.reload()
			d.append("byproducts", {"item_code": d.materials[0].item_code, "actual_qty": 1})
			assert "Produced quantities are locked" in throws(d.save)
			d.reload()
			d.flow_type = "Multiple"  # does not open the lock
			d.actual_produced_qty = flt(d.actual_produced_qty) + 1
			assert "locked" in throws(d.save)
			d.reload()
			d.batch_ref = "ok"
			d.save()  # other fields still save

	def single_row_save_is_refused():
		from frappe.client import save
		d, draft = awaiting(), make()
		for user in (PM, "Administrator"):
			frappe.set_user(user)
			for row in (d.materials[0], d.byproducts[0]):
				before = frappe.db.get_value(row.doctype, row.name, ["actual_qty", "parent"])
				for parent in (d.name, draft.name):  # also not by moving the row to a Draft run
					fresh = frappe.get_doc(row.doctype, row.name).as_dict()
					fresh.update(actual_qty=flt(row.actual_qty) + 5, parent=parent)
					assert "locked" in throws(lambda: save(frappe.as_json(fresh)))
				assert frappe.db.get_value(row.doctype, row.name, ["actual_qty", "parent"]) == before
				assert "locked" in throws(lambda: frappe.delete_doc(row.doctype, row.name, ignore_permissions=True))
		frappe.set_user(PM)
		draft.reload()
		draft.byproducts[0].actual_qty = flt(draft.byproducts[0].actual_qty) + 1
		draft.remove(draft.materials[-1])
		draft.save()  # a Draft run still saves and removes its rows
		frappe.set_user("Administrator")
		frappe.delete_doc(rel.DOCTYPE, draft.name)
		assert not frappe.db.exists("TS Production Material", {"parent": draft.name})

	for fn, name in [(off_keeps_gate, "switch off: Stores + department gate as before"),
			(on_completes, "switch on: released + completed, steam from Boiler, right user, no bells"),
			(on_distribution, "switch on: pauses for output warehouses"), (on_backdated, "switch on: old date"),
			(short_of(stores), "short in Stores: nothing posted, Draft"),
			(short_of(steam_wh), "short steam: nothing posted, Draft"),
			(chain_failure_reports_released, "completion fails: Released, told, submitter retries once"),
			(second_submit_refused, "second submit refused"), (waiting_run_untouched, "waiting run untouched"),
			(outsider_refused, "user without access refused"), (multiple_refused, "Multiple flow refused"),
			(slot_failure_undoes_submit, "department split fails: submit fails"), (setting_is_read, "setting"),
			(field_missing_is_off_without_popup, "field missing: off, no popup"),
			(output_warehouse_is_remembered, "output warehouse: last used one offered, never a closed one"),
			(similar_runs_are_listed, "same BOM + day: listed as a warning, Submit still works"),
			(shortage_names_the_waiting_run, "shortage: names the run waiting for its output"),
			(release_cannot_be_cancelled_while_waiting, "waiting run: its release cannot be cancelled, cascade can"),
			(completed_run_cancels_as_before, "completed run: cancel works as before"),
			(creators_see_their_own_runs, "creator sees own waiting runs only, PM sees all"),
			(bom_locked_after_draft, "BOM locked after Draft, both flows"),
			(quantities_locked_after_draft, "produced quantities locked after Draft"),
			(single_row_save_is_refused, "one row saved on its own: refused after Draft")]:
		try:
			fn()
			RESULTS.append(True)
			print("  PASS ", name)
		except Exception as e:  # noqa: BLE001
			RESULTS.append(False)
			print("  FAIL ", name, "::", type(e).__name__, str(e)[:500])
			if os.environ.get("TB"):
				print(frappe.get_traceback()[-1800:])
		finally:
			ROLLBACK()
			frappe.clear_messages()
			frappe.set_user("Administrator")
			frappe.clear_document_cache("TS Settings", "TS Settings")


if __name__ == "__main__":
	if "erpbbpl" in SITE:
		sys.exit("demo only")
	frappe.init(site=SITE)
	frappe.connect()
	ROLLBACK = frappe.db.rollback
	frappe.db.commit = lambda *a, **k: None
	frappe.sendmail = lambda *a, **k: None
	try:
		run()
	finally:
		ROLLBACK()
		frappe.destroy()
	print(f"{sum(RESULTS)}/{len(RESULTS)} passed")
	sys.exit(0 if RESULTS and all(RESULTS) else 1)
