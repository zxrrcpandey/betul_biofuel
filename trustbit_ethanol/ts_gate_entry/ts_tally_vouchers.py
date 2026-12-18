"""ERP documents as neutral vouchers for Tally: header, ledger lines and, for purchases, item lines.
Narration follows the TS Tally Export; every ledger, item and unit name comes from `ts_tally_names`."""

import uuid

import frappe
from frappe import _
from frappe.utils import cint, flt, formatdate, getdate

from trustbit_ethanol.ts_gate_entry import ts_tally_names as names_

from trustbit_ethanol.ts_gate_entry.report.ts_tally_export.ts_tally_export import (
	JV_TYPE,
	_acct_map,
	_narr,
	_party_map,
)

Wait = names_.Wait

# Vouchers whose credit line Tally lists first; all others start with the debit.
CREDIT_FIRST = ("Credit Note", "Receipt", "Contra")


class Hold(Exception):
	"""The document cannot go to Tally as it is. The text is shown to the accountant."""


def remote_id(doctype, name):
	"""The same document always gets the same id; an amended one has a new name and so a new id."""
	return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{frappe.local.site}/{doctype}/{name}"))


def build_journal(name, tally_company):
	je = frappe.get_doc("Journal Entry", name)
	company_currency = frappe.get_cached_value("Company", je.company, "default_currency")
	party = _party_map({(row.party_type, row.party) for row in je.accounts if row.party_type and row.party})
	accounts = _acct_map(je.company)
	names = names_.Names(je.company, tally_company)
	lines, bank_net, bank_lines = [], 0.0, 0
	for row in je.accounts:
		# base amounts, netted per row: a row with both sides filled still is one Tally line
		net = flt(flt(row.debit, 2) - flt(row.credit, 2), 2)
		if not net:
			continue
		if row.account_currency and row.account_currency != company_currency:
			raise Hold(_("Account {0} is in {1}. Foreign currency journals are entered in Tally by hand.").format(
				row.account, row.account_currency))
		has_party = bool(row.party_type and row.party)
		if has_party:
			ledger = names.get(row.party_type, row.party, party.get((row.party_type, row.party)) or row.party)
		elif accounts.get(row.account):
			ledger = names.get("Account", row.account, accounts[row.account])
		else:
			raise Hold(_("Row {0} has no ledger name.").format(row.idx))
		if frappe.get_cached_value("Account", row.account, "account_type") in ("Bank", "Cash"):
			bank_net += net
			bank_lines += 1
		lines.append({"ledger": (ledger or "").strip(), "is_party": has_party, "debit": max(net, 0.0), "credit": max(-net, 0.0)})
	names.done()
	debit, credit = flt(sum(x["debit"] for x in lines), 2), flt(sum(x["credit"] for x in lines), 2)
	if not lines:
		raise Hold(_("The journal has no amount."))
	if debit != credit:
		raise Hold(_("Debit {0} and credit {1} are not equal.").format(f"{debit:.2f}", f"{credit:.2f}"))
	voucher_type = JV_TYPE.get(je.voucher_type, "Journal")
	if je.voucher_type in ("Bank Entry", "Cash Entry"):
		voucher_type = _bank_voucher_type(bank_lines, len(lines), flt(bank_net, 2))
	first = "credit" if voucher_type in CREDIT_FIRST else "debit"
	lines.sort(key=lambda x: not x[first])  # stable: ERP's order inside each side
	cheque = je.cheque_no and (je.cheque_no + (" dt " + formatdate(je.cheque_date) if je.cheque_date else ""))
	return {
		"tally_company": tally_company,
		"voucher_type": voucher_type,
		"number": je.name,
		"date": getdate(je.posting_date),
		"remote_id": remote_id("Journal Entry", je.name),
		"narration": _narr(je.user_remark, cheque, je.title),
		"lines": lines,
	}


def _bank_voucher_type(bank_lines, all_lines, bank_net):
	if not bank_lines:
		return "Journal"  # Tally refuses a Payment or Receipt without a bank or cash ledger
	if bank_lines == all_lines:
		return "Contra"
	return "Receipt" if bank_net > 0 else "Payment"


def build_purchase_invoice(name, tally_company):
	"""A purchase with its items: quantity into the godown, value to the item group's purchase ledger.
	Lines without stock and every charge go to their own ledgers; TDS (a Deduct row) is a credit."""
	pi = frappe.get_doc("Purchase Invoice", name)
	if pi.currency != frappe.get_cached_value("Company", pi.company, "default_currency"):
		raise Hold(_("This invoice is in {0}. Foreign currency invoices are entered in Tally by hand.").format(pi.currency))
	if cint(pi.is_paid):
		raise Hold(_("This invoice was paid at purchase. Such invoices are entered in Tally by hand."))
	names, accounts = names_.Names(pi.company, tally_company), _acct_map(pi.company)
	godown = names_.setting("godown", "Main Location")

	def ledger(account):
		return names.get("Account", account, accounts.get(account) or account)

	stock, other = [], {}
	for row in pi.items:
		amount = flt(row.base_net_amount, 2)
		if not amount:
			continue
		if not cint(frappe.get_cached_value("Item", row.item_code, "is_stock_item")):
			key = ledger(row.expense_account)
			other[key] = flt(other.get(key, 0) + amount, 2)
			continue
		if flt(row.stock_qty, 3) <= 0:
			raise Hold(_("Row {0} has an amount but no quantity.").format(row.idx))
		stock.append({
			"item": names.get("Item", row.item_code, row.item_name), "unit": names.get("UOM", row.stock_uom, row.stock_uom),
			"ledger": names.purchase_ledger(row.item_group or frappe.get_cached_value("Item", row.item_code, "item_group")),
			"qty": flt(row.stock_qty, 3), "amount": amount, "godown": godown,
		})
	for tax in pi.taxes:
		amount = flt(tax.base_tax_amount_after_discount_amount, 2)
		if tax.category == "Valuation" or not amount:
			continue  # a Valuation row is part of the item cost, not of the bill
		key = ledger(tax.account_head)
		other[key] = flt(other.get(key, 0) + (amount if tax.add_deduct_tax == "Add" else -amount), 2)
	total = flt(pi.base_rounded_total if pi.base_rounded_total and not cint(pi.disable_rounded_total) else pi.base_grand_total, 2)
	rest = flt(total - sum(x["amount"] for x in stock) - sum(other.values()), 2)
	if rest:
		if abs(rest) > 1:
			raise Hold(_("Items and charges come to {0}, the invoice to {1}. Look at the invoice.").format(
				f"{total - rest:.2f}", f"{total:.2f}"))
		account = frappe.get_cached_value("Company", pi.company, "round_off_account")
		if not account:
			raise Hold(_("Company {0} has no Round Off account.").format(pi.company))
		key = ledger(account)
		other[key] = flt(other.get(key, 0) + rest, 2)
	party = names.get("Supplier", pi.supplier, pi.supplier_name or pi.supplier)
	names.done()
	if total <= 0:
		raise Hold(_("The invoice total is not above 0."))
	lines = [{"ledger": party, "is_party": True, "debit": 0.0, "credit": total, "bill": xml_clean(pi.bill_no) or pi.name}]
	lines += [{"ledger": key, "is_party": False, "debit": max(value, 0.0), "credit": max(-value, 0.0)}
		for key, value in other.items() if value]
	return {
		"tally_company": tally_company,
		"voucher_type": "Purchase",
		"number": pi.name,
		"reference": xml_clean(pi.bill_no),
		"reference_date": getdate(pi.bill_date) if pi.bill_date else None,
		"date": getdate(pi.posting_date),
		"remote_id": remote_id("Purchase Invoice", pi.name),
		"narration": _narr(pi.remarks, pi.bill_no and _("Bill {0}").format(pi.bill_no)),
		"lines": lines,
		"inventory": stock,
	}


def xml_clean(value):
	return names_.xml.clean(value)


BUILDERS = {"Journal Entry": build_journal, "Purchase Invoice": build_purchase_invoice}
