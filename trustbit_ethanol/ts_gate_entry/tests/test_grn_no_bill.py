"""GRN without Supplier Invoice for ticked items — demo checks (everything rolled back).

Run from the sites dir:  env FRAPPE_SITE=<demo site> ../env/bin/python <this file>
"""
import os
import traceback

import frappe

SITE = os.environ.get("FRAPPE_SITE", "")
if not SITE or "erpbbpl" in SITE:
	raise SystemExit("demo site only")
frappe.init(site=SITE, sites_path=os.getcwd())
frappe.connect()
frappe.db.commit = lambda *a, **k: None  # the whole run is one rolled-back transaction

from frappe.utils import nowdate

from trustbit_ethanol.ts_gate_entry import ts_pr_bill_check as bc
from trustbit_ethanol.ts_gate_entry import ts_pi_supplier_invoice_validator as pv

RES = []


def ok(name, cond, extra=""):
	RES.append((name, bool(cond)))
	print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def throws(fn, needle=""):
	try:
		fn()
	except Exception as e:
		frappe.clear_messages()
		return needle.lower() in str(e).lower() or needle.lower() in type(e).__name__.lower()
	return False


def tick(code, v):
	frappe.db.set_value("Item", code, bc.NO_BILL_FIELD, v, update_modified=False)


def first_row_pr(po, token=None, qty=1):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
	pr = make_purchase_receipt(po)
	pr.items = pr.items[:1]
	pr.items[0].qty = qty
	pr.items[0].received_qty = qty
	pr.bill_no = ""
	pr.bill_date = None
	if token:
		pr.ts_token = token
	return pr


def tok(name):
	return frappe.db.get_value("TS Token", name, ["status", "purchase_receipt"], as_dict=True)


def main():
	frappe.set_user("Administrator")
	# Fixture: a weighed truck waiting for its GRN, and the PO it brought.
	t = frappe.db.sql("""SELECT t.name, ge.name ge, ge.purchase_order po FROM `tabTS Token` t
		JOIN `tabTS Gate Entry` ge ON ge.token_number = t.name AND ge.docstatus = 1
		JOIN `tabPurchase Order` po ON po.name = ge.purchase_order AND po.docstatus = 1 AND po.per_received < 90
		JOIN `tabPurchase Order Item` poi ON poi.parent = po.name AND poi.idx = 1 AND poi.qty - poi.received_qty >= 3
		WHERE t.docstatus < 2 AND t.status = 'Tare Weighed' AND IFNULL(t.purchase_receipt, '') = ''
		  AND IFNULL(po.ts_confidential, 0) = 0 AND po.status NOT IN ('Closed', 'Completed', 'On Hold')
		ORDER BY (ge.material_flow = 'Raw Material') DESC, t.creation DESC LIMIT 1""", as_dict=True)[0]
	other = frappe.db.sql("""SELECT t.name FROM `tabTS Token` t JOIN `tabTS Gate Entry` ge ON ge.token_number = t.name
		AND ge.docstatus = 1 WHERE t.docstatus < 2 AND ge.purchase_order != %s AND t.entry_type = 'Material'
		AND NOT EXISTS (SELECT 1 FROM `tabTS Gate Entry Item` gi WHERE gi.parent = ge.name AND gi.purchase_order = %s)
		ORDER BY t.creation DESC LIMIT 1""", (t.po, t.po), pluck=True)[0]
	item = frappe.get_doc("Purchase Order", t.po).items[0].item_code
	print("fixture", t, "other token", other, "item", item)

	# 1. item helper
	tick(item, 1)
	ok("no_bill_items finds a ticked item", bc.no_bill_items([item, "x-none"]) == {item})
	tick(item, 0)
	ok("no_bill_items ignores an unticked item", bc.no_bill_items([item]) == set())

	# 2. submit rule on an unsaved GRN (rule only)
	pr = first_row_pr(t.po)
	ok("normal GRN without bill is refused", throws(lambda: bc.require_supplier_bill_on_submit(pr), "Supplier Invoice"))
	tick(item, 1)
	ok("all-ticked GRN without bill passes the rule", not throws(lambda: bc.require_supplier_bill_on_submit(pr)))
	normal = frappe.db.get_value("Item", {"disabled": 0, "has_variants": 0, bc.NO_BILL_FIELD: 0, "is_stock_item": 1}, "name")
	pr.append("items", dict(pr.items[0].as_dict(), name=None, idx=2, item_code=normal))
	err = ""
	try:
		bc.require_supplier_bill_on_submit(pr)
	except Exception as e:
		err = str(e)
		frappe.clear_messages()
	ok("mixed GRN without bill is refused and names the normal item", "Supplier Invoice" in err and normal in err, err[:120])
	pr.bill_no, pr.bill_date = "B-1", nowdate()
	ok("mixed GRN with bill passes", not throws(lambda: bc.require_supplier_bill_on_submit(pr)))

	# 3. Token on a GRN made from the PO
	bad = first_row_pr(t.po, token=other)
	ok("token of a truck that did not bring the PO is refused", throws(bad.insert, "did not bring"))
	weighed = frappe.db.get_value("TS Gate Entry", t.ge, ["requires_weighing", "material_flow"], as_dict=True)
	frappe.db.set_value("TS Gate Entry", t.ge, "requires_weighing", 1, update_modified=False)
	frappe.db.set_value("TS Token", t.name, "status", "Gross Weighed", update_modified=False)
	early = first_row_pr(t.po, token=t.name)
	ok("token before tare weight is refused", throws(early.insert, "after the tare"))
	frappe.db.set_value("TS Token", t.name, "status", "Tare Weighed", update_modified=False)
	frappe.db.set_value("TS Gate Entry", t.ge, "requires_weighing", weighed.requires_weighing, update_modified=False)

	pr1 = first_row_pr(t.po, token=t.name)
	pr1.insert()
	ok("right token saves and fills the Gate Entry", pr1.ts_gate_entry == t.ge, pr1.ts_gate_entry)
	ok("draft with token leaves the truck untouched", not tok(t.name).purchase_receipt)
	pr1.reload()
	pr1.ts_token = other
	ok("token cannot be changed once saved", throws(pr1.save, "cannot be changed"))
	pr1.reload()

	# 3b. a return never carries a Token (new or flipped)
	ret = first_row_pr(t.po, token=t.name)
	ret.is_return = 1
	ok("return with a Token is refused", throws(ret.insert, "never carries"))
	flip = frappe.get_doc("Purchase Receipt", pr1.name)
	flip.is_return = 1
	ok("GRN flipped to a return with its Token is refused", throws(flip.save, "never carries"))
	pr1.reload()

	# 4. submit without bill (item ticked) → truck gets this GRN
	err = ""
	try:
		pr1.submit()
	except Exception as e:
		err = str(e)[:200]
		frappe.clear_messages()
	ok("all-ticked GRN submits without bill", pr1.docstatus == 1, err)
	if pr1.docstatus == 1:
		s = tok(t.name)
		ok("first GRN becomes the truck's GRN", s.purchase_receipt == pr1.name and s.status == "GRN Created", str(s))
		pr2 = first_row_pr(t.po, token=t.name)
		pr2.insert()
		pr2.submit()
		ok("second GRN leaves the truck's GRN as is", tok(t.name).purchase_receipt == pr1.name)
		ok("second GRN filled the Gate Entry", pr2.ts_gate_entry == t.ge)

		# 5. Purchase Invoice: bill copied onto the no-bill GRN, taken back on cancel
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
		pi = make_purchase_invoice(pr2.name)
		pi.bill_no, pi.bill_date = "NB-TEST-1", nowdate()
		err = ""
		try:
			pi.insert()
			pi.submit()
		except Exception as e:
			err = str(e)[:200]
			frappe.clear_messages()
		ok("PI on a no-bill GRN submits (no match needed)", pi.docstatus == 1, err)
		if pi.docstatus == 1:
			b = frappe.db.get_value("Purchase Receipt", pr2.name, ["bill_no", "bill_date"], as_dict=True)
			ok("PI bill copied onto the GRN", b.bill_no == "NB-TEST-1" and str(b.bill_date) == nowdate(), str(b))
			pi.cancel()
			ok("PI cancel takes the copied bill back", not frappe.db.get_value("Purchase Receipt", pr2.name, "bill_no"))
		ok("GRN with its own bill keeps it (no copy over)", (lambda: (frappe.db.set_value("Purchase Receipt", pr1.name, "bill_no", "OWN", update_modified=False), pv.copy_bill_to_receipts(frappe._dict(name="X", is_return=0, bill_no="Z", bill_date=nowdate(), get=lambda k: [frappe._dict(purchase_receipt=pr1.name)] if k == "items" else 0)), frappe.db.get_value("Purchase Receipt", pr1.name, "bill_no") == "OWN")[-1])())
		frappe.db.set_value("Purchase Receipt", pr1.name, "bill_no", "", update_modified=False)

		# 6. cancel: another submitted GRN of the truck takes over
		pr1.reload()
		pr1.cancel()
		s = tok(t.name)
		ok("cancel of the truck's GRN hands it to the other GRN", s.purchase_receipt == pr2.name and s.status == "GRN Created", str(s))
		pr2.reload()
		pr2.cancel()
		s = tok(t.name)
		ok("cancel of the last GRN reverts the truck as before", not s.purchase_receipt and s.status == "Tare Weighed", str(s))

	# 7. normal PI strict match unchanged
	tick(item, 0)
	ok("PI rule: receipt with normal items still in the match", pv.no_bill_receipts([]) == set())
	pr3 = first_row_pr(t.po)
	pr3.insert()
	ok("normal GRN without bill is still refused at submit", throws(pr3.submit, "Supplier Invoice"))

	# 8. mixed truck refused on Stores screens
	ge = frappe.db.sql("""SELECT parent FROM `tabTS Gate Entry Item` GROUP BY parent
		HAVING COUNT(DISTINCT item_code) > 1 ORDER BY parent DESC LIMIT 1""", pluck=True)[0]
	codes = sorted(set(frappe.get_all("TS Gate Entry Item", filters={"parent": ge}, pluck="item_code")))
	saved = {c: frappe.db.get_value("Item", c, bc.NO_BILL_FIELD) for c in codes}
	for c in codes:
		tick(c, 0)
	ok("all-normal truck is not refused", not throws(lambda: bc.refuse_mixed_truck(ge, "TKN")))
	tick(codes[0], 1)
	ok("mixed truck is refused", throws(lambda: bc.refuse_mixed_truck(ge, "TKN"), "from the Purchase Order"))
	gtok = frappe.db.get_value("TS Gate Entry", ge, "token_number")
	if gtok:
		frappe.db.set_value("TS Token", gtok, {"status": "Tare Weighed", "purchase_receipt": ""}, update_modified=False)
		from trustbit_ethanol.ts_gate_entry.stores_receiving_api import create_grn_for_weighed_token
		err = ""
		try:
			create_grn_for_weighed_token(gtok)
		except Exception as e:
			err = str(e)[:400]
			frappe.clear_messages()
		ok("Stores dashboard Create GRN refuses the mixed truck", "from the Purchase Order" in err, err)
		tdoc = frappe.get_doc("TS Token", gtok)
		err = ""
		try:
			tdoc.create_grn()
		except Exception as e:
			err = str(e)[:400]
			frappe.clear_messages()
		ok("Token form Create GRN refuses the mixed truck", "from the Purchase Order" in err, err)
	for c in codes:
		tick(c, 1)
	ok("all-ticked truck is not refused", not throws(lambda: bc.refuse_mixed_truck(ge, "TKN")))
	for c, v in saved.items():
		tick(c, v or 0)
	src = open(frappe.get_app_path("trustbit_ethanol", "ts_gate_entry", "stores_receiving_api.py")).read()
	ok("both Stores dashboard creators call the refusal", src.count("refuse_mixed_truck(gate_entry.name, token.name)") == 2)
	src = open(frappe.get_app_path("trustbit_ethanol", "ts_gate_entry", "doctype", "ts_token", "ts_token.py")).read()
	ok("Token form Create GRN calls the refusal", "refuse_mixed_truck(gate_entry.name, self.name)" in src)

	# 9. Item tick: IT Head only
	it = frappe.get_doc("Item", item)
	it.set(bc.NO_BILL_FIELD, 0 if it.get(bc.NO_BILL_FIELD) else 1)
	users = {
		"stores": frappe.db.sql("""SELECT DISTINCT parent FROM `tabHas Role` WHERE role = 'Stores User' AND parenttype = 'User'
			AND parent NOT IN (SELECT parent FROM `tabHas Role` WHERE role IN ('IT Head', 'System Manager'))
			AND parent IN (SELECT name FROM tabUser WHERE enabled = 1) LIMIT 1""", pluck=True)[0],
		"sm": frappe.db.sql("""SELECT DISTINCT parent FROM `tabHas Role` WHERE role = 'System Manager' AND parenttype = 'User'
			AND parent NOT IN (SELECT parent FROM `tabHas Role` WHERE role = 'IT Head') AND parent != 'Administrator'
			AND parent IN (SELECT name FROM tabUser WHERE enabled = 1) LIMIT 1""", pluck=True)[0],
		"it": frappe.db.sql("""SELECT DISTINCT parent FROM `tabHas Role` WHERE role = 'IT Head' AND parenttype = 'User'
			AND parent != 'Administrator' AND parent IN (SELECT name FROM tabUser WHERE enabled = 1) LIMIT 1""", pluck=True)[0],
	}
	for k, refused in (("stores", True), ("sm", True), ("it", False)):
		frappe.set_user(users[k])
		r = throws(lambda: bc.guard_no_bill_tick(it), "IT Head")
		ok(f"tick change by {k} ({users[k]}) {'refused' if refused else 'allowed'}", r == refused)
	frappe.set_user(users["it"])
	err = ""
	try:
		it.save()
	except Exception as e:
		err = str(e)[:150]
		frappe.clear_messages()
	ok("IT Head saves the tick through the Item form", not err, err)
	frappe.set_user(users["stores"])
	it.reload()
	it.set(bc.NO_BILL_FIELD, 0 if it.get(bc.NO_BILL_FIELD) else 1)
	ok("Stores user cannot save the tick", throws(it.save))

	# 10. Token picker (as a Stores user, through the desk search)
	from frappe.desk.search import search_widget
	rows = search_widget("TS Token", txt="", query="trustbit_ethanol.ts_gate_entry.ts_pr_bill_check.token_query",
		filters={"purchase_orders": [t.po]}, page_length=50)
	names = [r[0] if isinstance(r, (list, tuple)) else r.get("name") for r in (rows or [])]
	ok("picker lists the truck of this PO", t.name in names, str(names[:5]))
	ok("picker leaves out a truck of another PO", other not in names)
	ok("picker with no PO lists nothing", not bc.token_query("TS Token", "", "name", 0, 20, {}))
	frappe.set_user("Administrator")


try:
	main()
except Exception:
	traceback.print_exc()
	RES.append(("run finished", False))
finally:
	frappe.db.rollback()
	frappe.set_user("Administrator")
	p = sum(1 for _, c in RES if c)
	print(f"\nRESULT {p}/{len(RES)}")
	frappe.destroy()
