"""Grain quality split on the GRN — demo checks (everything rolled back).

Run from the sites dir:  env FRAPPE_SITE=<demo site> ../env/bin/python <this file>
Needs the fields of ts_grain_quality_grn.seed_fields().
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
frappe.flags.mute_emails = True
frappe.enqueue = lambda *a, **k: None
frappe.publish_realtime = lambda *a, **k: None

from frappe.utils import add_days, add_to_date, flt, now_datetime, nowdate, random_string

from trustbit_ethanol.ts_gate_entry import stores_receiving_api as sr
from trustbit_ethanol.ts_gate_entry import ts_grain_defer as gd
from trustbit_ethanol.ts_gate_entry import ts_grain_quality_grn as gq

RES = []


def ok(name, cond, extra=""):
	RES.append((name, bool(cond)))
	print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if not cond else ""))


def refused(name, fn, needle):
	frappe.db.savepoint("r")
	msg = "no error"
	try:
		fn()
	except Exception as e:
		msg = f"{type(e).__name__}: {e}"
	frappe.db.rollback(save_point="r")
	frappe.clear_messages()
	ok(name, needle.lower() in msg.lower(), msg[:300])


def switch(on):
	frappe.db.set_single_value("TS Settings", gq.SWITCH, on)


def qi(token, decision="Accept"):
	d = frappe.new_doc("TS Quality Inspection")
	d.update({"token_number": token, "decision": decision, "item_category": "Grain", "total_deduction_pct": 2})
	d.name = "TESTQI-" + random_string(8)
	d.docstatus = 1
	d.db_insert()
	return d.name


def suggest(qi_name, pct, submit=True):
	s = frappe.new_doc("TS Deduction Suggestion")
	s.quality_inspection = qi_name
	s.actual_pct = pct
	s.actual_reason = "test"
	s.insert()
	if submit:
		s.submit()
	return s


def rows(pr):
	return [(flt(i.qty, 3), i.warehouse, i.get(gq.MARK) or 0) for i in pr.items]


def bin_qty(item, wh):
	return flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": wh}, "actual_qty"))


def msgs():
	out = " ".join(str(m.get("message") if isinstance(m, dict) else m) for m in frappe.local.message_log)
	frappe.clear_messages()
	return out


def user_with(role, without):
	for u in frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent"):
		if frappe.db.get_value("User", u, "enabled") and not set(without) & set(frappe.get_roles(u)):
			return u


def bill(doc):
	doc.bill_no, doc.bill_date = "GQ-TEST-1", add_days(nowdate(), -5)
	return doc


def invoice(pr, **kw):
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
	pi = bill(make_purchase_invoice(pr.name))
	pi.update(kw)
	pi.insert()
	frappe.clear_messages()
	pi.submit()
	pi.reload()
	return pi


def sheet_checks(pr, q, s, item):
	"""Deduction Sheet of a two-row truck: 2% of 20 Quintal, plus 100 + 100 + dhalta by hand."""
	po, rate = pr.items[0].purchase_order, flt(pr.items[0].rate)
	name = frappe.db.get_value("TS Deduction Sheet", {"quality_inspection": q, "docstatus": ["<", 2]}, "name")
	quality = flt(sum(flt(i.net_amount) for i in pr.items if i.get(gq.MARK)), 2)
	d = frappe.get_doc("TS Deduction Sheet", name) if name else frappe.get_doc({"doctype": "TS Deduction Sheet",
		"quality_inspection": q, "deduction_suggestion": s.name, "purchase_order": po}).insert()
	d.purchase_order = po
	frappe.db.delete("TS PO Deduction Override", {"parent": po, "parenttype": "Purchase Order"})
	for code, r, rt in (("BROKERAGE", 5, "Per Qtl"), ("DHALTA", 0.45, "Per Qtl"), ("CHARGE X", 5, "Per Qtl")):
		o = frappe.new_doc("TS PO Deduction Override")
		o.update({"parent": po, "parenttype": "Purchase Order", "parentfield": "ts_deduction_overrides", "deduction_code": code,
			"deduction_label": code.title(), "default_rate": r, "default_rate_type": rt})
		o.db_insert()
	d.save()
	frappe.db.delete("TS Deduction Line", {"parent": d.name, "deduction_type": ["!=", "Quality Deduction"]})
	frappe.db.set_value("TS Deduction Sheet", d.name, {"item_code": None, "rate_per_quintal": 0, "grn_amount": 1, "purchase_order": None})
	frappe.set_user(user_with("Stores User", ["Accounts User", "Accounts Manager", "System Manager", "Grain Manager"]))
	gq.refresh_deduction_sheet(pr)
	frappe.set_user("Administrator"); d.reload()
	ok("GRN submit: the sheet fills itself, no Refresh needed", len(d.deductions) == 4 and d.item_code == item
		and flt(d.grn_amount) == flt(pr.net_total) and all(flt(r.actual_amount) for r in d.deductions), [(r.deduction_type, r.actual_amount) for r in d.deductions])
	frappe.db.savepoint("ord")
	other = frappe.db.get_value("Purchase Order", {"name": ["!=", po], "docstatus": 1}, "name")
	frappe.db.set_value("TS Deduction Sheet", d.name, "purchase_order", other)
	frappe.db.set_value("TS Deduction Line", {"parent": d.name, "deduction_type": "Brokerage"}, {"actual_amount": 5, "is_overridden": 1})
	gq.refresh_deduction_sheet(pr); d.reload()
	ok("sheet of a wrong order takes the GRN's order and its deductions", d.purchase_order == po and len(d.deductions) == 4
		and not any(flt(r.actual_amount) == 5 for r in d.deductions), (d.purchase_order, [(r.deduction_type, r.actual_amount) for r in d.deductions]))
	frappe.db.rollback(save_point="ord"); d.reload()
	hand = next(r for r in d.deductions if r.deduction_type == "Brokerage"); hand.actual_amount, hand.is_overridden = 77, 1
	d.save(); gq.refresh_deduction_sheet(pr); d.reload()
	ok("  an amount changed by hand stays", any(flt(r.actual_amount) == 77 for r in d.deductions))
	frappe.db.savepoint("bad")
	real = gq.frappe.get_doc
	def broken(*a, **k):
		if a and a[0] == "TS Deduction Sheet":
			raise frappe.ValidationError("test")
		return real(*a, **k)
	frappe.get_doc, log, frappe.log_error = broken, frappe.log_error, lambda *a, **k: None
	try:
		gq.refresh_deduction_sheet(pr); e = ""
	except Exception as x:
		e = repr(x)
	finally:
		frappe.get_doc, frappe.log_error = real, log
	ok("  a sheet that fails does not stop the GRN", not e, e)
	frappe.db.rollback(save_point="bad"); frappe.clear_messages()
	d.set("deductions", []); d.item_code = d.rate_per_quintal = d.grn_reference = d.grn_amount = None
	d.net_qty_kg = 2000
	frappe.db.delete("TS Deduction Line", {"parent": d.name, "deduction_type": ["!=", "Quality Deduction"]})
	n = gq.deduction_note([pr.name])
	ok("sheet drafted before the order was linked: it says so", "Not worked out yet" in n and all(x in n for x in ("Brokerage", "Dhalta", "Charge X")) and "Nothing else" not in n, n)
	d.append("deductions", {"deduction_type": "Quality Deduction", "rate": 2, "rate_type": "Percentage"})
	d.save(); d.reload()
	ok("  and the order's deductions come on the next save", len(d.deductions) == 4, [r.deduction_type for r in d.deductions])
	kinds = {r.deduction_type: r for r in d.deductions}
	ok("sheet: item taken from the GRN", d.item_code == item and flt(d.rate_per_quintal) > 0, (d.item_code, d.rate_per_quintal))
	want = flt(20 * 0.45 * flt(d.rate_per_quintal) / 100, 2)
	ok("sheet: Dhalta is worked out", abs(flt(kinds["Dhalta"].actual_amount) - want) < 0.02 and want > 0, (kinds["Dhalta"].actual_amount, want))
	ok("sheet: quality equals the Non Accepted row", flt(kinds["Quality Deduction"].actual_amount) == quality, (kinds["Quality Deduction"].actual_amount, quality))
	kinds["Quality Deduction"].update({"actual_amount": 1, "is_overridden": 1})
	d.append("deductions", {"deduction_type": "Quality", "rate": 9, "rate_type": "Percentage", "actual_amount": 50, "is_overridden": 1})
	d.append("deductions", {"deduction_type": "Quality Deduction", "rate": 9, "rate_type": "Percentage", "actual_amount": 999, "is_overridden": 1})
	d.save(); d.reload()
	got = [flt(r.actual_amount) for r in d.deductions if r.deduction_type.startswith("Quality")]
	ok("sheet: changed or doubled quality goes back", got == [quality], got)
	d.set("deductions", [r for r in d.deductions if r.deduction_type != "Quality Deduction"]); d.save(); d.reload()
	got = [flt(r.actual_amount) for r in d.deductions if r.deduction_type == "Quality Deduction"]
	ok("sheet: removed quality row comes back", got == [quality], got)
	x = next(r for r in d.deductions if r.deduction_type == "Brokerage"); x.actual_amount, x.is_overridden = 90, 1
	d.save(); d.reload()
	ok("sheet: other deductions can still be changed", any(r.deduction_type == "Brokerage" and flt(r.actual_amount) == 90 for r in d.deductions))
	d.invoice_qty = d.item_rate = 1
	refused("sheet: the old Calculate button is refused", d.calculate_deductions, "Refresh from Sources")
	d.reload()
	for r in d.deductions:  # round figures for the checks after this: 325 by hand
		if r.deduction_type != "Quality Deduction":
			frappe.db.set_value(r.doctype, r.name, "actual_amount", {"Brokerage": 100, "Dhalta": 125}.get(r.deduction_type, 100))
	n = gq.deduction_note([pr.name])
	ok("sheet: before the invoice it says what will come", "makes a Debit Note" in n and "makes a Journal Entry" in n and "225" in n
		and "Still to deduct by hand: Charge X" in n and "Do not deduct" in n, n)
	d.reload(); d.run_method("onload")
	ok("sheet form gets that message", d.get_onload("ts_debit_note") == n)
	frappe.db.savepoint("zero")
	frappe.db.set_value("TS Deduction Suggestion", s.name, "actual_pct", 0)
	frappe.db.set_value("Purchase Receipt Item", {"parent": pr.name, gq.MARK: 1}, gq.MARK, 0)
	d.db_set({"actual_deduction_pct": 0, "system_deduction_pct": 2}); d.reload(); d.save()
	ok("0% by the Grain Manager: sheet shows 0, not the system %", [flt(r.actual_amount) for r in d.deductions if r.deduction_type == "Quality Deduction"] == [0])
	switch(0); d.save()
	ok("switch off: the sheet keeps its old rule", [flt(r.rate) for r in d.deductions if r.deduction_type == "Quality Deduction"] == [2])
	switch(1); frappe.db.rollback(save_point="zero"); frappe.clear_messages()
	ok("no message on a GRN without a split", gq.deduction_note([None, "no-such"]) == "")


def entry_checks(pi, pr, je, dn, accounts, jes):
	"""Life of the draft Journal Entry; everything here is undone."""
	frappe.db.savepoint("je")
	owed = flt(pi.outstanding_amount)
	u = user_with("Accounts User", ["Accounts Manager", "System Manager"])
	frappe.set_user(u)
	try:
		frappe.get_doc("Journal Entry", je.name).submit(); e = ""
	except Exception as x:
		e = repr(x)[:300]
	frappe.set_user("Administrator"); pi.reload()
	ok("Accounts User submits it: owed falls by 225", not e and abs(owed - flt(pi.outstanding_amount) - 225) < 0.01, (e, owed, pi.outstanding_amount))
	n = gq.deduction_note([pr.name])
	ok("  the message says Submitted", je.name in n and "(Submitted)" in n, n)
	refused("invoice with a submitted entry cannot be cancelled", lambda: frappe.get_doc("Purchase Invoice", pi.name).cancel(), "Cancel Journal Entry")
	frappe.db.rollback(save_point="je"); frappe.clear_messages(); frappe.clear_document_cache("Purchase Invoice", pi.name); pi.reload()

	def by_hand(linked, quality, bill_no=None):
		h = frappe.new_doc("Journal Entry")
		h.update({"voucher_type": "Debit Note", "company": pi.company, "posting_date": nowdate(), "cheque_no": bill_no or f" {pi.bill_no} ", "cheque_date": pi.bill_date})
		h.append("accounts", {"account": pi.credit_to, "party_type": "Supplier", "party": pi.supplier, "debit_in_account_currency": 60 + quality,
			**({"reference_type": "Purchase Invoice", "reference_name": pi.name} if linked else {})})
		h.append("accounts", {"account": accounts["Dhalta"], "credit_in_account_currency": 60})
		if quality:
			h.append("accounts", {"account": accounts["Quality"], "credit_in_account_currency": quality})
		h.insert(); h.submit(); return h
	def said_at_payment(amount=1):
		pay = frappe.new_doc("Payment Entry")
		pay.append("references", {"reference_doctype": "Purchase Invoice", "reference_name": pi.name, "allocated_amount": amount})
		frappe.clear_messages(); gq.warn_open_debit_note(pay); m = msgs(); frappe.clear_messages(); return m
	h = by_hand(False, 500)
	m = said_at_payment()
	ok("payment: quality twice and dhalta twice are named, no amount to pay is shown", "also takes a quality claim" in m
		and "more than one Journal Entry: Dhalta" in m and "Correct the entries first" in m and "To pay" not in m, m)
	n = gq.deduction_note([pr.name])
	ok("quality in a hand-made entry for the same bill: warned on the invoice", h.name in n and "also takes a quality claim" in n, n)
	frappe.clear_messages(); gq.check_invoice(dn)
	ok("  and when the Debit Note is submitted", h.name in msgs())
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	h = by_hand(False, 500, "ANOTHER-BILL")
	ok("  an entry for another bill is not counted", h.name not in gq.deduction_note([pr.name]))
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	frappe.delete_doc("Journal Entry", je.name, force=1)
	h = by_hand(False, 0); gq.make_draft_deduction_entry(pi)
	ok("entry already made by hand: ERP makes no second one", not jes(pi.name), jes(pi.name))
	m = msgs()
	ok("  and names the one it found", h.name in m and "Brokerage" in m, m)
	frappe.db.set_value("Journal Entry", h.name, "posting_date", add_days(pi.bill_date, -300)); frappe.clear_messages()
	gq.make_draft_deduction_entry(pi)
	ok("  an entry older than the bill is not this bill's", len(jes(pi.name)) == 1, jes(pi.name))
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	frappe.delete_doc("Journal Entry", je.name, force=1)
	from unittest.mock import patch as _p
	with _p.object(gq, "_invoice_deductions", return_value=({"Dhalta": 9e9}, [])):
		gq.make_draft_deduction_entry(pi)
	ok("deductions above the invoice: no entry, told", not jes(pi.name) and "not less than the invoice" in msgs())
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	frappe.db.set_value("Journal Entry", je.name, "amended_from", h.name); gq.remove_draft_deduction_entry(pi)
	ok("an entry a person amended is not deleted", frappe.db.exists("Journal Entry", je.name))
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	frappe.delete_doc("Journal Entry", je.name, force=1)
	frappe.db.set_value("Account", accounts["Dhalta"], "disabled", 1); gq.make_draft_deduction_entry(pi)
	said, again = msgs(), jes(pi.name)
	ok("account missing: told, the rest is still made", "No account is known for: " in said and "Dhalta" in said.split("Deduct it by hand")[0] and len(again) == 1
		and flt(frappe.db.get_value("Journal Entry", again[0], "total_debit")) == 100, (said, again))
	ok("  and Dhalta is shown as by hand", "Still to deduct by hand: Charge X" in gq.deduction_note([pr.name]).replace("Dhalta ₹ 125.00, ", ""))
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	frappe.delete_doc("Journal Entry", je.name, force=1)
	from unittest.mock import patch
	real = frappe.new_doc
	with patch.object(gq.frappe, "new_doc", side_effect=lambda *a, **k: (_ for _ in ()).throw(ValueError("x")) if a[0] == "Journal Entry" else real(*a, **k)), \
			patch.object(gq.frappe, "log_error"):
		gq.make_draft_deduction_entry(pi)
	ok("entry that fails does not stop the invoice", "could not be made" in msgs() and frappe.db.get_value("Purchase Invoice", pi.name, "docstatus") == 1)
	frappe.db.rollback(save_point="je"); frappe.clear_messages()
	for k in ("Journal Entry", "Purchase Invoice"):
		frappe.clear_document_cache(k, je.name if k == "Journal Entry" else pi.name)
	pi.reload()


def main():
	frappe.set_user("Administrator")
	frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
	trucks = frappe.db.sql("""SELECT t.name, ge.name ge, ge.purchase_order po, po.company, ge.ts_material_type mt
		FROM `tabTS Token` t JOIN `tabTS Gate Entry` ge ON ge.token_number = t.name AND ge.docstatus = 1
		JOIN `tabPurchase Order` po ON po.name = ge.purchase_order AND po.docstatus = 1
		JOIN `tabTS Weighbridge Log` w ON w.token_number = t.name AND w.net_weight > 0
		WHERE t.status = 'Tare Weighed' AND IFNULL(t.purchase_receipt, '') = '' AND ge.ts_material_type IN ('Maize', 'Rice', 'DORB')
		  AND NOT EXISTS (SELECT 1 FROM `tabTS Quality Inspection` q WHERE q.token_number = t.name AND q.docstatus < 2)
		ORDER BY t.creation DESC""", as_dict=True)
	home = frappe.db.get_value("Warehouse", frappe.db.get_single_value("TS Settings", "default_warehouse"), "company")
	t = next(x for x in trucks if x.company == home and frappe.db.get_value("TS Gate Entry Item", {"parent": x.ge}, "uom") == "Quintal")
	print("fixture", t)
	item = frappe.db.get_value("TS Gate Entry Item", {"parent": t.ge}, "item_code")
	frappe.db.set_value("TS Gate Entry", t.ge, "ts_po_deferred", 0)

	def warehouse(company):
		root = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1, "parent_warehouse": ["in", ["", None]]}, "name")
		return frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "GQ Test Non Accepted", "company": company,
			"parent_warehouse": root}).insert().name
	wh = warehouse(home)
	accounts = {}
	for label, nm in {**gq.ACCOUNTS, "Quality": gq.QUALITY_ACCOUNT}.items():
		accounts[label] = frappe.db.get_value("Account", {"account_name": nm, "company": home}, "name") or frappe.get_doc({
			"doctype": "Account", "account_name": nm, "company": home, "parent_account": frappe.db.get_value("Account",
				{"company": home, "root_type": "Expense", "is_group": 1, "account_name": "Direct Expenses"}, "name")}).insert().name
	frappe.db.set_single_value("TS Settings", gq.WAREHOUSE, wh)

	kg = flt(frappe.db.get_value("TS Weighbridge Log", {"token_number": t.name}, "net_weight"))
	total = 20.0
	manual = {t.po: {item: total}}
	make = lambda: frappe.get_doc("Purchase Receipt", _name(sr.create_grn_for_weighed_token(t.name, manual)))

	def _name(r):
		return r.get("pr") or r.get("purchase_receipt") or r.get("name") if isinstance(r, dict) else r

	# ── switch off ─────────────────────────────────────────────────────
	switch(0)
	frappe.db.savepoint("off")
	pr = make()
	ok("switch off: one row, no quality needed", len(pr.items) == 1 and not pr.items[0].get(gq.MARK), rows(pr))
	bill(pr); pr.submit()
	n = frappe.db.count("Purchase Invoice")
	invoice(pr)
	ok("switch off: invoice makes no Debit Note", frappe.db.count("Purchase Invoice") == n + 1)
	frappe.db.rollback(save_point="off"); frappe.clear_messages()

	# ── the gate ───────────────────────────────────────────────────────
	switch(1)
	refused("no Quality Inspection: refused", make, "not submitted yet")
	v = sr._build_token_search_result(t.name)
	ok("search says why", "Quality Inspection" in str(v), v)
	refused("Token form: refused too", lambda: frappe.get_doc("TS Token", t.name).create_grn(), "not submitted yet")
	frappe.db.savepoint("hold")
	for d in ("Reject", "Hold"):
		qi(t.name, d)
		refused(f"decision {d}: refused", make, "cannot be received")
		frappe.db.rollback(save_point="hold")
	q = qi(t.name)
	refused("no Deduction Suggestion: refused", make, "Grain Manager")
	s = suggest(q, 2, submit=False)
	refused("draft Deduction Suggestion: refused", make, "Grain Manager")
	s.submit()
	ok("search says ready", sr._build_token_search_result(t.name).get("receivable"), sr._build_token_search_result(t.name))

	def from_po(token=None, qty=5):
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
		p = bill(make_purchase_receipt(t.po))
		p.items = p.items[:1]
		p.items[0].qty = p.items[0].received_qty = qty
		p.ts_token = token
		p.insert()
		return p
	refused("grain GRN without a Token: refused", from_po, "Pick the truck")
	frappe.db.savepoint("po")
	p = from_po(t.name)
	ok("GRN made from the PO with a Token is split", rows(p)[1:] == [(0.1, wh, 1)], rows(p))
	refused("a second GRN on the same truck: refused", lambda: from_po(t.name), "already has GRN")
	frappe.db.rollback(save_point="po")
	frappe.db.savepoint("po")
	frappe.db.set_value("Item", item, gq.GRAIN_ITEM, 1)
	frappe.clear_document_cache("Item", item)

	def loose():
		p = from_po(t.name, 1); src = p.items[0].as_dict(); frappe.delete_doc("Purchase Receipt", p.name, force=1)
		d = frappe.new_doc("Purchase Receipt")
		d.update({"supplier": p.supplier, "company": p.company, "currency": p.currency})
		d.append("items", {"item_code": src.item_code, "qty": 1, "uom": src.uom, "rate": 10, "warehouse": src.warehouse})
		d.insert()
	refused("ticked grain item, no order and no Token: refused", loose, "Pick the truck")
	frappe.db.set_value("TS Gate Entry", t.ge, "ts_material_type", "Coal")
	ok("ticked grain item on a Coal truck is still grain", gq._is_grain_receipt(frappe._dict(ts_token=t.name, items=[frappe._dict(item_code=item)])))
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice as po_invoice
	for us in (0, 1):
		def early():
			p = bill(po_invoice(t.po)); p.update_stock = us; p.insert()
		refused(f"grain invoice from the order before the GRN (Update Stock {us}): refused", early, "only from its GRN")
	switch(0)
	p = bill(po_invoice(t.po)); p.insert()
	ok("switch off: invoice from the order as before", p.name)
	switch(1)
	g = user_with("Stores User", ["IT Head", "System Manager"])
	frappe.set_user(g)
	it = frappe.get_doc("Item", item); it.set(gq.GRAIN_ITEM, 0)
	from trustbit_ethanol.ts_gate_entry.ts_pr_bill_check import guard_no_bill_tick
	refused("only the IT Head changes the grain tick", lambda: guard_no_bill_tick(it), "IT Head")
	frappe.set_user("Administrator")
	frappe.db.rollback(save_point="po")
	frappe.db.savepoint("sg")
	frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 0)
	refused("'Allow multiple items' off: clear message", make, "Ask the IT Head")
	frappe.db.rollback(save_point="sg"); frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
	frappe.db.savepoint("sg")
	frappe.db.set_single_value("TS Settings", gq.WAREHOUSE, "")
	refused("warehouse not set: refused", make, "Non Accepted Warehouse")
	frappe.db.rollback(save_point="sg"); frappe.db.set_single_value("TS Settings", gq.WAREHOUSE, wh)

	# ── other percentages ──────────────────────────────────────────────
	for pct, want in ((0, [20.0]), (1.234, [19.753, 0.247]), (99.9, [0.02, 19.98])):
		frappe.db.savepoint("pct")
		frappe.db.set_value("TS Deduction Suggestion", s.name, "actual_pct", pct)
		pr = make()
		ok(f"{pct}%: rows {want}", [flt(i.qty, 3) for i in pr.items] == want, rows(pr))
		if not pct:
			bill(pr); pr.submit(); pi = invoice(pr)
			ok("0%: no Debit Note", not frappe.db.exists("Purchase Invoice", {"return_against": pi.name}))
		frappe.db.rollback(save_point="pct"); frappe.clear_messages()
	for pct in (100, -1):
		frappe.db.savepoint("pct")
		frappe.db.set_value("TS Deduction Suggestion", s.name, "actual_pct", pct)
		refused(f"{pct}%: refused", make, "must be from 0")
		frappe.db.rollback(save_point="pct")

	# ── the split on a draft ───────────────────────────────────────────
	pr = make()
	ok("2% of 20: rows 19.6 + 0.4", [r[0] for r in rows(pr)] == [19.6, 0.4] and pr.items[1].warehouse == wh
		and pr.items[1].get(gq.MARK) == 1 and pr.items[0].warehouse != wh, rows(pr))
	po_cc = frappe.db.get_value("Purchase Order", t.po, "cost_center")
	ok("both rows carry the order's cost centre", {i.cost_center for i in pr.items} == {po_cc}, [i.cost_center for i in pr.items])
	frappe.db.savepoint("tf")
	frappe.delete_doc("Purchase Receipt", pr.name, force=1)
	frappe.db.set_single_value("TS Settings", "auto_submit_grn", 0); frappe.clear_document_cache("TS Settings", "TS Settings")
	frappe.get_doc("TS Token", t.name).create_grn()
	tf = frappe.get_doc("Purchase Receipt", {"ts_token": t.name, "docstatus": ["<", 2]})
	ok("Token form: rows carry the order's cost centre", {i.cost_center for i in tf.items} == {po_cc}, [i.cost_center for i in tf.items])
	ok("Token form: weight is on the GRN", flt(tf.ts_wb_net_kg) == kg, tf.ts_wb_net_kg)
	frappe.db.rollback(save_point="tf"); frappe.clear_messages()
	ok("GRN total covers 100%", flt(pr.total_qty) == 20 and abs(flt(pr.net_total) - 20 * flt(pr.items[0].rate)) < 0.05, pr.net_total)
	ok("both rows carry the PO row and rate", len({(i.purchase_order_item, i.rate) for i in pr.items}) == 1)
	before = rows(pr)
	pr.ts_wb_net_kg = 300000
	pr.save(); pr.save(); pr.reload()
	ok("weight on the GRN is always the weighbridge's", kg > 0 and flt(pr.ts_wb_net_kg) == kg, (pr.ts_wb_net_kg, kg))
	old_rate = pr.items[0].rate
	pr.items[0].rate = pr.items[0].price_list_rate = old_rate + 1
	pr.save(); pr.reload()
	ok("a new rate reaches both rows", len({i.rate for i in pr.items}) == 1 and pr.items[1].rate == old_rate + 1, [i.rate for i in pr.items])
	pr.items[0].rate = pr.items[0].price_list_rate = old_rate
	pr.save(); pr.reload()
	ok("saving again changes nothing", rows(pr) == before, rows(pr))
	pr.items[0].qty = pr.items[0].received_qty = 19.9
	pr.items[1].qty = pr.items[1].received_qty = 0.1
	pr.save(); pr.reload()
	ok("edited share goes back to 2%", rows(pr) == before, rows(pr))
	pr.reload()
	pr.items[1].warehouse = pr.items[0].warehouse; pr.items[1].set(gq.MARK, 0)
	pr.save(); pr.reload()
	ok("unmarked row: 2% still goes to Non Accepted", flt(sum(r[0] for r in rows(pr) if r[1] == wh), 3) == 0.4
		and flt(pr.total_qty) == 20, rows(pr))
	frappe.delete_doc("Purchase Receipt", pr.name, force=1)
	pr = make()
	pr.items[0].qty = pr.items[0].received_qty = 14.6
	extra = frappe.copy_doc(pr.items[0]); extra.qty = extra.received_qty = 5.0
	pr.append("items", extra)
	pr.save(); pr.reload()
	ok("accepted part in two rows keeps its shares", [r[0] for r in rows(pr)] == [14.6, 5.0, 0.4], rows(pr))
	frappe.delete_doc("Purchase Receipt", pr.name, force=1)
	pr = make()
	pr.items = pr.items[1:]
	refused("removing the accepted row: refused", pr.save, "cannot be removed")
	pr = frappe.get_doc("Purchase Receipt", pr.name)
	pr.items = pr.items[:1]
	refused("removing the Non Accepted row: refused", pr.save, "cannot be removed")
	pr = frappe.get_doc("Purchase Receipt", pr.name)
	frappe.db.savepoint("cx")
	frappe.db.set_value("TS Deduction Suggestion", s.name, "docstatus", 2)
	refused("suggestion cancelled after the draft: submit refused", lambda: bill(pr).submit(), "Grain Manager")
	frappe.db.rollback(save_point="cx")

	switch(0)
	pr = frappe.get_doc("Purchase Receipt", pr.name); pr.save(); pr.reload()
	ok("switch turned off: a split draft keeps its mark", [i.get(gq.MARK) for i in pr.items] == [0, 1], rows(pr))
	switch(1)

	po_row = pr.items[0].purchase_order_item
	po_state = lambda: (flt(frappe.db.get_value("Purchase Order Item", po_row, "received_qty"), 3),
		flt(frappe.db.get_value("Purchase Order Item", po_row, "billed_amt"), 2), flt(frappe.db.get_value("Purchase Order Item", po_row, "returned_qty"), 3),
		*frappe.db.get_value("Purchase Order", t.po, ["per_received", "per_billed", "status"]))
	# The order is made exactly as large as this truck, so it must close.
	was = flt(frappe.db.get_value("Purchase Order Item", po_row, "received_qty"))
	frappe.db.set_value("Purchase Order Item", po_row, {"qty": was + 20, "stock_qty": (was + 20) * flt(pr.items[0].conversion_factor),
		"amount": (was + 20) * pr.items[0].rate, "base_amount": (was + 20) * pr.items[0].rate})

	# ── GRN → invoice → Debit Note ─────────────────────────────────────
	pr = bill(frappe.get_doc("Purchase Receipt", pr.name))
	main_wh = pr.items[0].warehouse
	b0 = bin_qty(item, main_wh)
	from unittest.mock import patch
	with patch.object(gq, "refresh_deduction_sheet") as called:
		pr.submit()
	ok("submitting the GRN refreshes the sheet", called.call_count == 1)
	pr.reload()
	per_q = flt(pr.items[0].conversion_factor) or 1
	ok("stock: 19.6 normal + 0.4 Non Accepted", abs(bin_qty(item, main_wh) - b0 - 19.6 * per_q) < 0.01
		and abs(bin_qty(item, wh) - 0.4 * per_q) < 0.01, (bin_qty(item, wh), per_q))
	sheet_checks(pr, q, s, item)
	frappe.db.savepoint("pi")
	pi = invoice(pr)
	said = msgs()
	dns = frappe.get_all("Purchase Invoice", filters={"return_against": pi.name}, pluck="name")
	ok("one draft Debit Note", len(dns) == 1 and frappe.db.get_value("Purchase Invoice", dns[0], "docstatus") == 0, dns)
	ok("user is told about it", dns and dns[0] in said, said[:300])
	dn = frappe.get_doc("Purchase Invoice", dns[0])
	rate = pi.items[0].rate
	ok("Debit Note: only 0.4 from Non Accepted, stock out", len(dn.items) == 1 and flt(dn.items[0].qty, 3) == -0.4
		and dn.items[0].warehouse == wh and dn.update_stock == 1 and abs(flt(dn.net_total) + 0.4 * rate) < 0.02, (dn.net_total, dn.items[0].qty))
	ok("invoice and Debit Note rows carry it too", {i.cost_center for i in pi.items + dn.items} == {po_cc})
	ok("invoice is 100%", abs(flt(pi.net_total) - 20 * rate) < 0.05 and len(pi.items) == 2)
	owed = flt(pi.outstanding_amount)
	po_before = po_state()
	direct = frappe._dict(is_return=0, update_stock=0, items=[frappe._dict(item_code=item, po_detail=pr.items[0].purchase_order_item)])
	refused("invoice made from the order instead of the GRN: refused", lambda: gq.check_invoice(direct), "from the GRN")

	pay = frappe.new_doc("Payment Entry")
	pay.append("references", {"reference_doctype": "Purchase Invoice", "reference_name": pi.name})
	frappe.clear_messages(); gq.warn_open_debit_note(pay)
	said = msgs()
	jes = lambda name, ds=("<", 2): sorted(set(frappe.get_all("Journal Entry Account", filters={"reference_name": name, "docstatus": ds}, pluck="parent")))
	made = jes(pi.name)
	ok("one draft Journal Entry beside the Debit Note", len(made) == 1 and frappe.db.get_value("Journal Entry", made[0], "docstatus") == 0, made)
	je = frappe.get_doc("Journal Entry", made[0])
	got = {a.account: flt(a.credit) for a in je.accounts if a.credit}
	ok("  rebate 125 + brokerage 100 in Accounts' own accounts, no quality", got == {accounts["Dhalta"]: 125, accounts["Brokerage"]: 100}, got)
	top = je.accounts[0]
	ok("  supplier debited 225 against the invoice, type Debit Note, bill number", (top.party, flt(top.debit), top.reference_name, je.voucher_type, je.cheque_no)
		== (pi.supplier, 225, pi.name, "Debit Note", pi.bill_no) and {a.cost_center for a in je.accounts} == {po_cc}, top.as_dict())
	want = frappe.utils.fmt_money(flt(pi.outstanding_amount) - abs(flt(dn.grand_total)) - 325, currency="INR")
	ok("payment warns while the Debit Note is a draft", dn.name in said and "still a draft" in said, said)
	ok("payment: invoice less Debit Note, Journal Entry and what is by hand", want in said and je.name in said and "Charge X, by hand" in said, (want, said))
	d = frappe.get_doc("Purchase Invoice", pi.name); d.run_method("onload")
	n = d.get_onload("ts_debit_note") or ""
	ok("invoice form: names the draft Debit Note and what is left by hand", dn.name in n and je.name in n and "(Draft)" in n and "Charge X" in n, n)
	dn.run_method("onload")
	ok("no such message on the Debit Note", not (dn.get("__onload") or {}).get("ts_debit_note"))
	frappe.set_user(user_with("Stores User", ["Accounts User", "Accounts Manager", "System Manager", "Purchase User", "Purchase Manager"]))
	n = gq.deduction_note([pr.name])
	ok("no link to an invoice or entry the user cannot open", ("/purchase-invoice/" in n) == bool(frappe.has_permission("Purchase Invoice", "read", doc=dn))
		and ("/journal-entry/" in n) == bool(frappe.has_permission("Journal Entry", "read", doc=je)), n)
	frappe.set_user("Administrator")
	hooks = frappe.get_hooks("doc_events")["Payment Entry"]["validate"]
	ok("payment hook in place, hold check kept", any("warn_open_debit_note" in h for h in hooks) and any("held_po" in h for h in hooks), hooks)

	entry_checks(pi, pr, je, dn, accounts, jes)
	u = user_with("Accounts User", ["Accounts Manager", "System Manager"])
	frappe.set_user(u)
	refused("Accounts User cannot submit the Debit Note", lambda: gq.check_invoice(dn), "Accounts Manager")
	u = user_with("Accounts Manager", ["System Manager"])
	frappe.set_user(u)
	frappe.db.savepoint("dn")
	try:
		frappe.get_doc("Purchase Invoice", dn.name).submit(); e = ""
	except Exception as x:
		e = repr(x)[:300]
	frappe.set_user("Administrator")
	dn.reload(); pi.reload(); pr.reload()
	ok("Accounts Manager submits it", dn.docstatus == 1, e)
	ok("Non Accepted warehouse is empty again", abs(bin_qty(item, wh)) < 0.001, bin_qty(item, wh))
	ok("owed falls by the Debit Note", abs(owed - flt(pi.outstanding_amount) - abs(flt(dn.grand_total))) < 1.01, (owed, pi.outstanding_amount, dn.grand_total))
	ok("order: nothing reopens after the Debit Note", po_state() == po_before and po_before[3] == 100, (po_before, po_state()))
	pr.update_prevdoc_status()
	ok("order: still 100% when ERPNext counts again", po_state()[:1] == po_before[:1] and po_state()[3] == 100, po_state())
	print("  order state", po_state())
	ok("GRN stays fully billed", flt(pr.per_billed) == 100 and pr.status == "Completed", (pr.per_billed, pr.status))
	srbnb = frappe.get_cached_value("Company", home, "stock_received_but_not_billed")
	net = frappe.db.sql("""SELECT ROUND(SUM(debit - credit), 2) FROM `tabGL Entry` WHERE is_cancelled = 0 AND account = %s
		AND voucher_no IN (%s, %s, %s)""", (srbnb, pr.name, pi.name, dn.name))[0][0]
	ok("nothing left in Stock Received But Not Billed", not flt(net), net)
	pay.references[0].allocated_amount = flt(pi.outstanding_amount) - 325
	frappe.clear_messages(); gq.warn_open_debit_note(pay)
	ok("Journal Entry still a draft: payment message stays", je.name in msgs())
	frappe.get_doc("Journal Entry", je.name).submit(); pi.reload()
	pay.references[0].allocated_amount = flt(pi.outstanding_amount) - 100
	frappe.clear_messages(); gq.warn_open_debit_note(pay)
	ok("both submitted, right amount: no payment message", not msgs())
	pay.references[0].allocated_amount = flt(pi.outstanding_amount) - 100 - abs(flt(dn.grand_total))
	frappe.clear_messages(); gq.warn_open_debit_note(pay)
	said = msgs()
	ok("quality taken twice: payment shows the right amount", "submitted" in said and frappe.utils.fmt_money(flt(pi.outstanding_amount) - 100, currency="INR") in said, said)
	frappe.db.savepoint("own")
	owe = flt(pi.outstanding_amount); credit = abs(flt(dn.grand_total))
	frappe.db.set_value("Purchase Invoice", dn.name, "outstanding_amount", -credit)
	frappe.db.set_value("Purchase Invoice", pi.name, "outstanding_amount", owe + credit)
	for k in (dn.name, pi.name):
		frappe.clear_document_cache("Purchase Invoice", k)
	pay.references[0].allocated_amount = owe + credit - 100
	frappe.clear_messages(); gq.warn_open_debit_note(pay); said = msgs()
	ok("Debit Note that keeps its own amount is still taken off", f"To pay: {frappe.utils.fmt_money(owe - 100, currency='INR')}" in said, said)
	frappe.db.rollback(save_point="own"); frappe.clear_messages()
	for k in (dn.name, pi.name):
		frappe.clear_document_cache("Purchase Invoice", k)
	ok("submitted Debit Note named on the sheet", "(Submitted)" in gq.deduction_note([pr.name]))
	try:
		frappe.db.savepoint("cn"); frappe.get_doc("Journal Entry", je.name).cancel(); frappe.get_doc("Purchase Invoice", pi.name).cancel(); blocked = False
	except frappe.LinkExistsError:
		blocked = True
	frappe.db.rollback(save_point="cn"); frappe.clear_messages()
	ok("invoice with a submitted Debit Note cannot be cancelled", blocked)
	frappe.db.rollback(save_point="dn"); frappe.clear_messages()

	# cancel the invoice while the Debit Note is a draft
	frappe.clear_document_cache("Purchase Invoice", pi.name)
	frappe.get_doc("Purchase Invoice", pi.name).cancel()
	ok("invoice cancelled: draft Debit Note removed", not frappe.db.exists("Purchase Invoice", dn.name))
	ok("  and the draft Journal Entry", not frappe.db.exists("Journal Entry", je.name))
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()

	# ── a GRN made before the cost centre fix ───────────────────────────
	main_cc = frappe.get_cached_value("Company", home, "cost_center")
	other_cc = frappe.db.get_value("Cost Center", {"company": home, "is_group": 0, "disabled": 0, "name": ["not in", [main_cc, po_cc]]}, "name")
	frappe.db.sql("UPDATE `tabPurchase Receipt Item` SET cost_center = %s WHERE parent = %s", (main_cc, pr.name))
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	pi = invoice(pr)
	ok("old GRN on Main: invoice rows take the order's cost centre", {i.cost_center for i in pi.items} == {po_cc}, [i.cost_center for i in pi.items])
	booked = set(frappe.get_all("GL Entry", filters={"voucher_no": pi.name, "account": frappe.get_cached_value("Company", home, "stock_received_but_not_billed")}, pluck="cost_center"))
	ok("  and so do its entries", booked == {po_cc}, booked)
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice as _mpi
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	pi = bill(_mpi(pr.name)); pi.items[0].cost_center = other_cc; pi.insert()
	ok("a cost centre picked by hand stays", pi.items[0].cost_center == other_cc, pi.items[0].cost_center)
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()

	# ── billed in two parts, and dates ─────────────────────────────────
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice as mpi
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	got = []
	for n in (1, 2):
		pi = bill(mpi(pr.name))
		if n == 1:
			for i in pi.items:
				i.qty = flt(i.qty / 2, 3)
		pi.insert(); pi.submit()
		dn = frappe.get_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"return_against": pi.name}, "name"))
		got.append((flt(dn.items[0].qty, 3), flt(dn.items[0].received_qty, 3)))
	ok("two part invoices: a Debit Note of 0.2 each", got == [(-0.2, -0.2)] * 2, got)
	parts = [flt(frappe.db.get_value("Journal Entry", n, "total_debit")) for p in frappe.get_all("Purchase Invoice Item", filters={"purchase_receipt": pr.name, "docstatus": 1}, pluck="parent", distinct=True) for n in jes(p)]
	ok("  and a Journal Entry of half each", parts == [112.5, 112.5], parts)
	dn.submit()
	ok("  and it submits", abs(bin_qty(item, wh) - 0.2 * per_q) < 0.001, bin_qty(item, wh))
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()
	for label, when in (("yesterday 23:59", f"{add_days(nowdate(), -1)} 23:59:00"), ("later today", str(add_to_date(now_datetime(), minutes=1)))):
		frappe.clear_document_cache("Purchase Receipt", pr.name)
		d, tm = when.split(" ", 1)
		pi = invoice(pr, set_posting_time=1, posting_date=d, posting_time=tm)
		dn = frappe.get_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"return_against": pi.name}, "name"))
		dn.submit()
		ok(f"invoice dated {label}: Debit Note made and submitted", dn.docstatus == 1 and str(dn.posting_date) >= d, dn.posting_date)
		frappe.db.rollback(save_point="pi"); frappe.clear_messages()
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	pi = invoice(pr)
	frappe.delete_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"return_against": pi.name}, "name"))
	from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note
	hand = make_debit_note(pi.name)
	hand.items = [i for i in hand.items if i.warehouse == wh]
	hand.items[0].idx = 1; hand.update_stock = 1; hand.set_warehouse = ""; bill(hand)
	before = po_state()[:4]
	frappe.db.savepoint("hand"); hand.insert(); hand.submit()
	ok("Debit Note made by hand: order not opened again", po_state()[:4] == before, (before, po_state()))
	frappe.db.rollback(save_point="hand"); frappe.clear_messages()
	pay = frappe.new_doc("Payment Entry")
	pay.append("references", {"reference_doctype": "Purchase Invoice", "reference_name": pi.name})
	frappe.clear_messages(); gq.warn_open_debit_note(pay)
	ok("draft Debit Note deleted: payment still warns", "no Debit Note" in msgs())
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()

	# ── paid first ─────────────────────────────────────────────────────
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	pi = invoice(pr)
	dn = frappe.get_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"return_against": pi.name}, "name"))
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
	bank = frappe.db.get_value("Account", {"company": home, "account_type": "Bank", "is_group": 0, "disabled": 0, "account_currency": "INR"}, "name")
	pe = get_payment_entry("Purchase Invoice", pi.name, bank_account=bank)
	pe.reference_no, pe.reference_date = "GQ", nowdate()
	frappe.clear_messages(); pe.insert()
	ok("real Payment Entry shows the warning", dn.name in msgs())
	pe.submit(); dn.submit(); dn.reload(); pi.reload()
	ok("paid first: supplier owes the Debit Note amount", abs(flt(dn.outstanding_amount) - flt(dn.grand_total)) < 1.01 and flt(pi.outstanding_amount) == 0,
		(dn.outstanding_amount, dn.grand_total, pi.outstanding_amount))
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()

	# ── GST + freight + discount ───────────────────────────────────────
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
	frappe.clear_document_cache("Purchase Receipt", pr.name)
	pi = bill(make_purchase_invoice(pr.name))
	acc = frappe.db.get_value("Account", {"company": home, "account_type": "Tax", "is_group": 0, "account_name": ["like", "%CGST%"], "disabled": 0}, "name")
	acc2 = frappe.db.get_value("Account", {"company": home, "account_type": "Tax", "is_group": 0, "account_name": ["like", "%SGST%"], "disabled": 0}, "name")
	exp = frappe.db.get_value("Account", {"company": home, "account_type": "Chargeable", "is_group": 0}, "name") \
		or frappe.get_cached_value("Company", home, "default_expense_account")
	pi.set("taxes", [])
	cc = pi.items[0].cost_center
	for a, r in ((acc, 2.5), (acc2, 2.5)):
		pi.append("taxes", {"charge_type": "On Net Total", "account_head": a, "rate": r, "description": a, "category": "Total", "add_deduct_tax": "Add", "cost_center": cc})
	pi.append("taxes", {"charge_type": "Actual", "account_head": exp, "tax_amount": 1000, "description": "Freight", "category": "Total", "add_deduct_tax": "Add", "cost_center": cc})
	pi.apply_discount_on = "Net Total"; pi.discount_amount = 100
	try:
		pi.insert(); pi.submit(); pi.reload(); e = ""
	except Exception as x:
		e = repr(x)[:400]
	if e:
		ok("GST invoice", False, e)
	else:
		dn = frappe.get_doc("Purchase Invoice", frappe.db.get_value("Purchase Invoice", {"return_against": pi.name}, "name"))
		n = flt(dn.net_total)
		gst = sum(flt(x.tax_amount_after_discount_amount) for x in dn.taxes if x.account_head in (acc, acc2))
		fr = sum(flt(x.tax_amount) for x in dn.taxes if x.account_head == exp)
		ok("GST: 2% of goods less 2% of discount", abs(n + (20 * rate - 100) * 0.02) < 0.05, n)
		ok("GST: 5% tax goes back on it", abs(gst - n * 0.05) < 0.05, gst)
		ok("freight does not go back", fr == 0, fr)
		o = flt(pi.outstanding_amount)
		dn.submit(); pi.reload()
		ok("GST Debit Note submits, owed falls", abs(o - flt(pi.outstanding_amount) - abs(flt(dn.rounded_total or dn.grand_total))) < 1.01, (o, pi.outstanding_amount, dn.grand_total))
	frappe.db.rollback(save_point="pi"); frappe.clear_messages()

	# ── a normal return of the GRN is not touched ──────────────────────
	from erpnext.controllers.sales_and_purchase_return import make_return_doc
	ret = make_return_doc("Purchase Receipt", pr.name)
	ret.ts_token = None
	keep = [(i.qty, i.warehouse) for i in ret.items]
	gq.split_receipt(ret)
	ok("Purchase Return is not split", keep == [(i.qty, i.warehouse) for i in ret.items])
	frappe.get_doc("Purchase Receipt", pr.name).cancel()
	ok("GRN can be cancelled, both warehouses back", abs(bin_qty(item, wh)) < 0.001 and abs(bin_qty(item, main_wh) - b0) < 0.01)
	frappe.db.rollback(save_point="pi")

	# ── another company ────────────────────────────────────────────────
	c = next((x for x in trucks if x.company != home and frappe.db.get_value("TS Gate Entry Item", {"parent": x.ge}, "uom") == "Quintal"), None)
	if c:
		suggest(qi(c.name), 2)
		ci = frappe.db.get_value("TS Gate Entry Item", {"parent": c.ge}, "item_code")
		mk = lambda: frappe.get_doc("Purchase Receipt", _name(sr.create_grn_for_weighed_token(c.name, {c.po: {ci: 100}})))
		refused("other company without the warehouse: refused", mk, "has no warehouse named")
		cw = warehouse(c.company)
		p = mk()
		ok("other company: its own warehouse", rows(p)[1:] == [(2.0, cw, 1)], rows(p))
		probe = frappe._dict(ts_token=None, items=[frappe._dict(cost_center=None, purchase_order=c.po)])
		ok("other company, no Token: known as a grain order", gq._is_grain_receipt(probe))
	else:
		print("SKIP other company (no truck)")

	# ── not grain ──────────────────────────────────────────────────────
	po = frappe.db.sql("""SELECT p.name FROM `tabPurchase Order` p WHERE p.docstatus = 1 AND p.per_received = 0 AND p.currency = 'INR'
		AND p.status = 'To Receive and Bill' AND p.company = %s AND p.cost_center != %s
		AND NOT EXISTS (SELECT 1 FROM `tabPurchase Order Item` x JOIN tabItem i ON i.name = x.item_code WHERE x.parent = p.name AND (i.disabled = 1 OR i.is_stock_item = 0 OR i.has_batch_no = 1 OR i.has_serial_no = 1))
		ORDER BY p.creation DESC LIMIT 1""", (home, __import__("trustbit_ethanol.ts_gate_entry.ts_confidential_po", fromlist=["x"]).maize_cost_center()), pluck=True)
	if po:
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt
		p = make_purchase_receipt(po[0]); n = len(p.items)
		p.items[0].set(gq.MARK, 1)
		p.insert()
		ok("other goods: a mark sent by hand is cleared", not p.items[0].get(gq.MARK))
		for on in (1, 0):
			switch(on)
			frappe.db.set_value("Purchase Receipt Item", p.items[0].name, gq.MARK, 1)
			p.reload(); p.save(); p.reload()
			ok(f"other goods: a mark saved on the row alone is cleared (switch {on})", not p.items[0].get(gq.MARK))
		switch(1)
		ok("other goods: not asked for quality, not split", len(p.items) == n)
	b = next((x for x in frappe.db.sql("""SELECT t.name, ge.purchase_order po FROM `tabTS Token` t JOIN `tabTS Gate Entry` ge
		ON ge.token_number = t.name AND ge.docstatus = 1 JOIN `tabPurchase Order` p ON p.name = ge.purchase_order AND p.docstatus = 1
		WHERE ge.material_flow = 'Non-Raw Material' AND IFNULL(ge.requires_weighing, 0) = 0 AND IFNULL(t.purchase_receipt, '') = ''
		AND t.docstatus < 2 AND t.entry_type = 'Material' AND t.status NOT IN ('Exited', 'Campus Exited', 'Plant Exited', 'Cancelled', 'GRN Created')
		AND p.status = 'To Receive and Bill' AND p.cost_center IS NOT NULL
		AND NOT EXISTS (SELECT 1 FROM `tabTS Material Inspection` mi WHERE mi.token_number = t.name AND mi.status = 'Rejected') ORDER BY t.creation DESC LIMIT 20""", as_dict=True)), None)
	if b:
		frappe.db.savepoint("sb")
		frappe.db.set_single_value("TS Settings", "block_grn_on_inspection_pending", 0)
		p = frappe.get_doc("Purchase Receipt", _name(sr.create_grn_for_non_weighing_token(b.name)))
		want = {frappe.db.get_value("Purchase Order", i.purchase_order, "cost_center") for i in p.items}
		ok("Section B: rows carry the order's cost centre", {i.cost_center for i in p.items} == want, [i.cost_center for i in p.items])
		frappe.db.rollback(save_point="sb"); frappe.clear_messages()
	else:
		print("SKIP Section B (no token)")
	ge = frappe.get_doc("TS Gate Entry", t.ge)
	probe = frappe._dict(ts_token=t.name, items=[frappe._dict(cost_center=None, purchase_order=t.po)])
	frappe.db.set_value("TS Gate Entry", t.ge, "ts_material_type", "Store Material")
	ok("wrong Material Type on a grain order still counts as grain", gq._is_grain_receipt(probe))
	frappe.db.set_value("TS Gate Entry", t.ge, "ts_material_type", "Coal")
	ok("Coal is not grain", not gq._is_grain_receipt(probe))


try:
	main()
except Exception:
	RES.append(("run finished", False))
	traceback.print_exc()
finally:
	frappe.set_user("Administrator")
	frappe.db.rollback()
	for d in ("TS Settings", "Buying Settings"):
		frappe.clear_document_cache(d, d)
	frappe.destroy()
bad = [n for n, c in RES if not c]
print(f"\nTotal {len(RES)} | Passed {len(RES) - len(bad)} | Failed {len(bad)}", bad)
raise SystemExit(1 if bad else 0)
