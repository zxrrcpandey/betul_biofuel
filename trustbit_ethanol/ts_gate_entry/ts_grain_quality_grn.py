"""Grain quality on the GRN: normal warehouse + Non Accepted warehouse + draft Debit Note.

Switch: TS Settings.ts_grain_quality_split (off unless ticked).

- A grain GRN needs the truck's Token, an accepted Quality Inspection and the Grain
  Manager's submitted Deduction Suggestion.
- The GRN receives 100% of the quantity in two rows: the accepted part, and the
  deduction % in the Non Accepted warehouse (row marked `ts_non_accepted`). The rows are
  worked out again on every save, so the share always equals the Grain Manager's %.
- Submitting the Purchase Invoice (100%) makes a DRAFT Debit Note for the marked rows.
  Submitting that Debit Note takes the quantity out of the Non Accepted warehouse and
  lowers what is owed on the invoice.
- The same invoice makes a DRAFT Journal Entry (type Debit Note) for the other deductions of
  the truck's Deduction Sheet: dhalta (rebate), unloading and brokerage. Never quality.
- The Deduction Sheet, the invoice and the payment say what those two already take.
"""

import frappe
from frappe import _
from frappe.utils import cint, escape_html, flt, fmt_money, get_datetime, get_link_to_form, getdate, now_datetime

SWITCH = "ts_grain_quality_split"
WAREHOUSE = "ts_non_accepted_warehouse"
MARK = "ts_non_accepted"
GRAIN_ITEM = "ts_grain_item"
# What the Non Accepted row always takes from the accepted row.
FOLLOW = ("conversion_factor", "price_list_rate", "discount_percentage", "discount_amount", "margin_type",
	"margin_rate_or_amount", "rate", "cost_center", "project", "item_tax_template")
DEBIT_NOTE_ROLES = {"Accounts Manager", "System Manager"}
# Deduction on the sheet: the account (Account Name, one per company) Accounts books it in.
ACCOUNTS = {"Dhalta": "Rebate - 500 gm on Each Quintal", "Unloading Charge": "Maize Unloading Charges Deducted",
	"Brokerage": "BROKERAGE"}
QUALITY_ACCOUNT = "Quality  Claim As per QC Report"
MADE_BY_ERP = "Made by ERP from the Deduction Sheet."


def enabled():
	return bool(cint(frappe.db.get_single_value("TS Settings", SWITCH, cache=False))) \
		if frappe.get_meta("TS Settings").has_field(SWITCH) else False


# ── which GRN, which % ─────────────────────────────────────────────────

def _material_type(token):
	return frappe.db.get_value("TS Gate Entry", {"token_number": token, "docstatus": 1},
		"ts_material_type") if token else None


def _has_grain_item(doc):
	codes = {i.get("item_code") for i in doc.get("items") or [] if i.get("item_code")}
	return bool(codes and frappe.db.has_column("Item", GRAIN_ITEM)
		and frappe.db.exists("Item", {"name": ["in", list(codes)], GRAIN_ITEM: 1}))


def _is_grain_receipt(doc):
	"""Grain by the item's tick, the truck's Material Type, or the grain cost centre of the order."""
	from trustbit_ethanol.ts_gate_entry.ts_confidential_po import maize_cost_center
	from trustbit_ethanol.ts_gate_entry.ts_grain_defer import GRAIN_MATERIAL_TYPES

	if _has_grain_item(doc):
		return True
	material = _material_type(doc.get("ts_token"))
	if material in GRAIN_MATERIAL_TYPES:
		return True
	if material and material != "Store Material":
		return False  # Coal, Bardana ...; "Store Material" is what G2 picks by mistake
	items = doc.get("items") or []
	centres = {i.get("cost_center") for i in items} | {doc.get("cost_center")}
	orders = {i.get("purchase_order") for i in items if i.get("purchase_order")}
	if orders:
		centres |= set(frappe.get_all("Purchase Order", filters={"name": ["in", list(orders)]}, pluck="cost_center"))
	if maize_cost_center() in centres:
		return True
	# No Token picked: an order that grain trucks bring (any company) is a grain order.
	return bool(orders and not doc.get("ts_token") and frappe.db.exists("TS Gate Entry",
		{"purchase_order": ["in", list(orders)], "docstatus": 1, "ts_material_type": ["in", list(GRAIN_MATERIAL_TYPES)]}))


def quality_state(token):
	"""(deduction %, None) when the truck's quality is complete, else (None, what is missing)."""
	qi = frappe.get_all("TS Quality Inspection", filters={"token_number": token, "docstatus": 1},
		fields=["name", "decision"], order_by="creation desc", limit=1)
	if not qi:
		return None, _("The Quality Inspection of truck {0} is not submitted yet.").format(token)
	qi = qi[0]
	if qi.decision != "Accept":
		return None, _("Quality Inspection {0} says '{1}', so this grain cannot be received.").format(
			qi.name, qi.decision or "-")
	pct = frappe.db.get_value("TS Deduction Suggestion", {"quality_inspection": qi.name, "docstatus": 1}, "actual_pct")
	if pct is None:
		return None, _("The Grain Manager has not submitted the Deduction Suggestion of Quality Inspection {0} yet.").format(
			qi.name)
	if not 0 <= flt(pct) < 100:
		return None, _("The deduction of Quality Inspection {0} is {1}%. It must be from 0 to below 100.").format(
			qi.name, flt(pct))
	return flt(pct), None


def waiting_reason(token):
	"""For the Stores screens: why this grain truck cannot be received yet, else None."""
	from trustbit_ethanol.ts_gate_entry.ts_grain_defer import GRAIN_MATERIAL_TYPES
	if not enabled() or _material_type(token) not in GRAIN_MATERIAL_TYPES:
		return None
	return quality_state(token)[1]


# ── Purchase Receipt ───────────────────────────────────────────────────

def split_receipt(doc, method=None):
	"""Purchase Receipt.before_validate."""
	if doc.get("is_return") or not enabled() or not _is_grain_receipt(doc):
		_clear_foreign_marks(doc)
		return
	title = _("Quality needed before the GRN")
	if not doc.get("ts_token"):
		frappe.throw(_("This is grain. Pick the truck's TS Token on the GRN: grain is received only after its "
			"quality check."), title=title)
	# One truck, one quality check, one GRN.
	linked = frappe.db.get_value("TS Token", doc.ts_token, "purchase_receipt", for_update=True)
	if linked == doc.name or (linked and frappe.db.get_value("Purchase Receipt", linked, "docstatus",
			for_update=True) not in (0, 1)):
		linked = None
	other = linked or frappe.db.get_value("Purchase Receipt", {"ts_token": doc.ts_token, "docstatus": ["<", 2],
		"is_return": 0, "name": ["!=", doc.name or ""]}, "name")
	if other:
		frappe.throw(_("Truck {0} already has GRN {1}. Its quality check covers that load only.").format(
			escape_html(doc.ts_token), escape_html(other)), title=title)
	pct, missing = quality_state(doc.ts_token)
	if missing:
		frappe.throw(escape_html(missing), title=title)
	weight = flt(frappe.db.get_value("TS Weighbridge Log", {"token_number": doc.ts_token, "docstatus": ["<", 2]},
		"net_weight", order_by="creation desc"))
	if weight > 0 and doc.meta.has_field("ts_wb_net_kg"):
		doc.ts_wb_net_kg = weight  # always the weighbridge's own figure: the deductions are worked out on it
	_split_rows(doc, pct)


def _clear_foreign_marks(doc):
	"""A mark stays only where a split put it: saved grain draft, row in the Non Accepted warehouse."""
	marked = [r for r in doc.get("items") or [] if cint(r.get(MARK))]
	if not marked:
		return
	wh = None
	if not doc.is_new() and not doc.get("is_return") and frappe.db.get_single_value("TS Settings", WAREHOUSE) \
			and _is_grain_receipt(doc):
		wh = _non_accepted_warehouse(doc.company)
	for row in marked:
		if not wh or row.warehouse != wh:
			row.set(MARK, 0)


def _non_accepted_warehouse(company):
	chosen = frappe.db.get_single_value("TS Settings", WAREHOUSE)
	wh = frappe.db.get_value("Warehouse", chosen, ["company", "warehouse_name"], as_dict=True) if chosen else None
	if not wh:
		frappe.throw(_("Set the Non Accepted Warehouse in TS Settings first."), title=_("Warehouse missing"))
	if wh.company == company:
		return chosen
	other = frappe.db.get_value("Warehouse",
		{"company": company, "warehouse_name": wh.warehouse_name, "is_group": 0, "disabled": 0}, "name")
	if not other:
		frappe.throw(_("Company {0} has no warehouse named '{1}'.").format(
			escape_html(company), escape_html(wh.warehouse_name)), title=_("Warehouse missing"))
	return other


def _split_rows(doc, pct):
	wh = _non_accepted_warehouse(doc.company) if pct else None
	before = doc.get_doc_before_save()
	kept = {r.name for r in doc.get("items") or []}
	left_items = {r.item_code for r in doc.get("items") or []}
	if pct and before and any(cint(r.get(MARK)) and r.name not in kept and r.item_code in left_items
			for r in before.get("items")):
		frappe.throw(_("The Non Accepted row cannot be removed: it comes from the quality check."))
	groups, order = {}, []
	for row in doc.get("items") or []:
		key = (row.item_code, row.get("purchase_order_item"), row.uom)
		if key not in groups:
			groups[key] = ([], [])
			order.append(key)
		is_marked = cint(row.get(MARK)) or (wh and row.warehouse == wh)
		groups[key][1 if is_marked else 0].append(row)

	if pct and not cint(frappe.db.get_single_value("Buying Settings", "allow_multiple_items")):
		frappe.throw(_("A grain GRN needs two rows of the same item. Ask the IT Head to tick 'Allow Item to be added "
			"multiple times' in TS Settings."), title=_("Setting needed"))

	items = []
	for key in order:
		accepted, marked = groups[key]
		if not accepted:
			frappe.throw(_("Row {0}: {1} has no accepted row. The two rows of a grain GRN come from the quality "
				"check and cannot be removed.").format(marked[0].idx, escape_html(key[0])))
		whole = frappe.db.get_value("UOM", key[2], "must_be_whole_number")
		precision = 0 if cint(whole) else frappe.get_precision("Purchase Receipt Item", "qty")
		total = sum(flt(r.qty) for r in accepted + marked)
		part = flt(total * pct / 100, precision)
		if abs(sum(flt(r.qty) for r in marked) - part) > 0.5 * 10 ** -(precision or 0):
			# Several accepted rows (two godowns) keep their proportion; the last takes the rounding.
			had, left = sum(flt(r.qty) for r in accepted), flt(total - part, precision)
			if had <= 0:
				frappe.throw(_("Row {0}: enter the accepted quantity.").format(accepted[0].idx))
			for i, row in enumerate(accepted):
				share = left if i == len(accepted) - 1 else flt((total - part) * flt(row.qty) / had, precision)
				left = flt(left - share, precision)
				_set_qty(row, share)
		items += accepted
		if part:
			row = marked[0] if marked else frappe.copy_doc(accepted[0])
			for field in FOLLOW:
				if row.meta.has_field(field):
					row.set(field, accepted[0].get(field))
			for field in ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle", "serial_no", "batch_no"):
				row.set(field, None)
			row.update({MARK: 1, "warehouse": wh, "rejected_qty": 0, "rejected_warehouse": None})
			_set_qty(row, part)
			items.append(row)

	doc.set("items", items)
	for idx, row in enumerate(doc.items, 1):
		row.idx = idx


def _set_qty(row, qty):
	row.qty = qty
	row.received_qty = flt(qty + flt(row.get("rejected_qty")), row.precision("qty"))
	row.stock_qty = flt(qty * (flt(row.conversion_factor) or 1), row.precision("stock_qty"))


# ── Purchase Invoice → draft Debit Note ────────────────────────────────

def _marked_receipt_rows(pi):
	"""{Purchase Receipt Item: Non Accepted warehouse} among the receipt rows of this invoice."""
	rows = [i.pr_detail for i in pi.get("items") or [] if i.get("pr_detail")]
	if not rows or not frappe.db.has_column("Purchase Receipt Item", MARK):
		return {}
	return {r.name: r.warehouse for r in frappe.get_all("Purchase Receipt Item",
		filters={"name": ["in", rows], MARK: 1}, fields=["name", "warehouse"])}


def _debit_notes(invoice, docstatus):
	return [d for d in (frappe.get_doc("Purchase Invoice", n) for n in frappe.get_all("Purchase Invoice",
		filters={"is_return": 1, "return_against": invoice, "docstatus": docstatus}, pluck="name"))
		if _marked_receipt_rows(d)]


def keep_order_closed(pi):
	"""Purchase Invoice.validate: a Debit Note's Non Accepted rows carry no link to the order line.

	The quantity stays received and billed on the order, so the order closes when all of it has
	come and is not opened again for the non accepted part."""
	if not (pi.is_return and pi.update_stock):
		return
	marked = _marked_receipt_rows(pi)
	for row in pi.get("items"):
		if row.get("pr_detail") in marked:
			row.po_detail = row.material_request = row.material_request_item = None


def refuse_invoice_without_grn(pi):
	"""Purchase Invoice.validate: a grain row must come from a GRN."""
	if pi.is_return or pi.get("is_opening") == "Yes" or not enabled():
		return
	loose = [i for i in pi.get("items") if not i.get("pr_detail")]
	if _has_grain_item(frappe._dict({"items": loose})):
		frappe.throw(_("Grain is invoiced only from its GRN. Make the GRN first, then use Create > Purchase Invoice on "
			"the GRN."), title=_("GRN needed first"))


def check_invoice(pi):
	"""Before a Purchase Invoice is submitted."""
	if pi.is_return:
		# Decided from the original invoice, so changing the Debit Note's rows does not change the answer.
		source = frappe.get_doc("Purchase Invoice", pi.return_against) if pi.return_against else pi
		if _marked_receipt_rows(source):
			_warn_quality_twice(source)
		if (_marked_receipt_rows(source) and frappe.session.user != "Administrator"
				and not DEBIT_NOTE_ROLES & set(frappe.get_roles())):
			frappe.throw(_("The Debit Note of non accepted grain is submitted by the Accounts Manager."),
				frappe.PermissionError)
		return
	orders = [i.po_detail for i in pi.get("items") if i.get("po_detail") and not i.get("pr_detail")]
	if orders and frappe.db.has_column("Purchase Receipt Item", MARK) and frappe.db.exists("Purchase Receipt Item",
			{"purchase_order_item": ["in", orders], MARK: 1, "docstatus": 1}):
		frappe.throw(_("This grain has a non accepted part. Make the invoice from the GRN (Purchase Receipt), not from "
			"the Purchase Order, so that its Debit Note is made."))


def make_draft_debit_note(pi):
	"""After an invoice is submitted: one draft Debit Note for its Non Accepted rows."""
	marked = {} if pi.is_return else _marked_receipt_rows(pi)
	if not marked:
		return
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	dn = make_return_doc("Purchase Invoice", pi.name)
	dn.items = [i for i in dn.items if i.pr_detail in marked]
	for idx, row in enumerate(dn.items, 1):
		row.idx = idx
		row.warehouse = marked[row.pr_detail]
		# A part-billed row still carries the full received quantity of the GRN.
		row.received_qty, row.rejected_qty, row.rejected_warehouse = row.qty, 0, None
	net = sum(abs(flt(i.amount)) for i in pi.items)
	share = sum(abs(flt(i.amount)) for i in pi.items if i.pr_detail in marked) / net if net else 0
	dn.discount_amount = flt(flt(dn.discount_amount) * share, dn.precision("discount_amount"))
	for tax in dn.get("taxes") or []:
		if tax.charge_type == "Actual":
			# A fixed GST amount goes back by share; freight and other fixed charges do not go back.
			tax.tax_amount = flt(flt(tax.tax_amount) * share, tax.precision("tax_amount")) if tax.get("gst_tax_type") else 0
	dn.update({
		"update_stock": 1,
		"update_billed_amount_in_purchase_receipt": 0,
		"update_outstanding_for_self": 0,
		"set_warehouse": None,
		"bill_no": pi.bill_no,
		"bill_date": pi.bill_date,
		"allocate_advances_automatically": 0,
		"set_posting_time": 0,
	})
	dn.set("advances", [])
	# Dated now, or at the invoice's own time when that is still ahead: a return cannot come before its invoice.
	if get_datetime(f"{pi.posting_date} {pi.posting_time}") > now_datetime():
		dn.update({"set_posting_time": 1, "posting_date": pi.posting_date, "posting_time": pi.posting_time})
	dn.insert(ignore_permissions=True)
	frappe.msgprint(_("Draft Debit Note {0} of {1} is made for the non accepted quantity. The Accounts Manager "
		"checks and submits it.").format(get_link_to_form("Purchase Invoice", dn.name),
		fmt_money(abs(flt(dn.grand_total)), currency=dn.currency)), indicator="blue", title=_("Debit Note"))


def remove_draft_debit_note(pi):
	"""After an invoice is cancelled: its draft Debit Note has nothing to stand on."""
	if pi.is_return:
		return
	for dn in _debit_notes(pi.name, 0):
		frappe.delete_doc("Purchase Invoice", dn.name, ignore_permissions=True)


# ── Payment Entry ──────────────────────────────────────────────────────

def warn_open_debit_note(doc, method=None):
	"""Payment Entry.validate: the amount to pay on a grain invoice. A warning only, the payment is not stopped."""
	paid = {}
	for r in doc.get("references") or []:
		if r.reference_doctype == "Purchase Invoice" and r.reference_name:
			paid[r.reference_name] = paid.get(r.reference_name, 0) + flt(r.allocated_amount)
	lines = []
	for name in sorted(paid):
		pi = frappe.get_doc("Purchase Invoice", name)
		receipts = _grain_receipts(pi)
		if not receipts:
			continue
		draft, done = _debit_notes(name, 0), _debit_notes(name, 1)
		entries = _deduction_entries(pi)
		found, unknown = _invoice_deductions(receipts)
		other = _left_by_hand(found, entries)
		total = flt(pi.rounded_total or pi.grand_total)
		note = {d.name: abs(flt(d.rounded_total or d.grand_total)) for d in draft + done}
		# Submitted and linked to the invoice: already out of its outstanding amount.
		booked = sum(note[d.name] for d in done) + sum(e.total for e in entries if e.docstatus and e.linked)
		# A Debit Note that keeps its own open amount has not lowered the invoice's.
		own = sum(-min(flt(d.outstanding_amount), 0) for d in done)
		booked -= own
		waiting = own + sum(note[d.name] for d in draft) + sum(e.total for e in entries if not (e.docstatus and e.linked))
		pay = flt(flt(pi.outstanding_amount) - waiting - sum(other.values()), 2)
		missing_note = not note and _marked_receipt_rows(pi)
		twice = [e for e in entries if e.quality] if note else []
		taken = {k: [e.amounts[k] for e in entries if k in e.amounts] for k in ACCOUNTS}
		double = [k for k, v in taken.items() if len(v) > 1 and sum(v) > found.get(k, 0) + 1]
		if not (waiting or missing_note or unknown or twice or double) and abs(paid[name] - pay) <= 1:
			continue
		money = lambda v: fmt_money(v, currency=pi.currency)
		state = lambda docstatus: _("submitted") if docstatus else _("still a draft")
		parts = [_("Invoice {0}: {1}").format(escape_html(name), money(total))]
		parts += [_("less Debit Note {0} ({1}): {2}").format(get_link_to_form("Purchase Invoice", d.name),
			state(d.docstatus), money(note[d.name])) for d in draft + done]
		if missing_note:
			parts.append(_("it has non accepted grain but no Debit Note"))
		parts += [_("less Journal Entry {0} ({1}): {2}").format(get_link_to_form("Journal Entry", e.name),
			state(e.docstatus), money(e.total)) for e in entries]
		parts += [_("less {0}, by hand: {1}").format(escape_html(k), money(v)) for k, v in other.items()]
		settled = flt(total - flt(pi.outstanding_amount) - booked, 2)
		if settled > 1:
			parts.append(_("less already paid or adjusted: {0}").format(money(settled)))
			if other:
				parts.append(_("(if a deduction by hand is already in it, do not take it again)"))
		if unknown:
			parts.append(_("Not worked out yet: {0}. Press 'Refresh from Sources' on the Deduction Sheet.").format(
				escape_html(", ".join(unknown))))
		parts += [_quality_twice(e, pi.currency) for e in twice]
		if double:
			parts.append(_("In more than one Journal Entry: {0}. Keep one.").format(", ".join(double)))
		if twice or double:
			parts.append("<b>" + _("Correct the entries first, then pay.") + "</b>")
			lines.append("<br>".join(parts))
			continue
		parts.append("<b>" + _("To pay: {0}. This payment has {1}.").format(money(max(pay, 0)), money(paid[name])) + "</b>")
		if draft or any(not e.docstatus for e in entries):
			parts.append(_("Submit the drafts first, or pay the invoice less those amounts."))
		lines.append("<br>".join(parts))
	if lines:
		frappe.msgprint("<br><br>".join(lines), title=_("Check the amount to pay"), indicator="orange")


# ── Purchase Invoice → draft Journal Entry for the other deductions ────

def _deduction_account(label, company):
	name = ACCOUNTS.get(label)
	return frappe.db.get_value("Account", {"account_name": name, "company": company, "is_group": 0, "disabled": 0},
		"name") if name else None


def _deduction_entries(pi):
	"""Journal Entries that take grain deductions for this invoice: linked to it, or made by hand for the same
	supplier bill (Reference Number) and linked to no invoice.
	[{name, docstatus, linked, total, amounts: {deduction: amount}, quality}]"""
	rows = frappe.db.sql("""SELECT j.name, j.docstatus, a.debit, a.reference_name
		FROM `tabJournal Entry` j JOIN `tabJournal Entry Account` a ON a.parent = j.name
		WHERE j.docstatus < 2 AND j.company = %(company)s AND a.party_type = 'Supplier' AND a.party = %(supplier)s
			AND a.debit > 0 AND ((a.reference_type = 'Purchase Invoice' AND a.reference_name = %(name)s)
				OR (IFNULL(a.reference_name, '') = '' AND %(bill)s != '' AND TRIM(j.cheque_no) = %(bill)s
					AND j.posting_date >= %(since)s))
		ORDER BY j.creation""", {"company": pi.company, "supplier": pi.supplier, "name": pi.name,
			"bill": (pi.bill_no or "").strip(), "since": pi.bill_date or "1900-01-01"}, as_dict=True)
	label_of = {" ".join(v.split()).lower(): k for k, v in ACCOUNTS.items()}
	quality_key = " ".join(QUALITY_ACCOUNT.split()).lower()
	out = {}
	for r in rows:
		if r.name in out:
			out[r.name].total += flt(r.debit)
			continue
		amounts, quality = {}, 0
		for c in frappe.db.sql("""SELECT c.account_name, a.credit FROM `tabJournal Entry Account` a
				JOIN `tabAccount` c ON c.name = a.account WHERE a.parent = %s AND a.credit > 0""", r.name, as_dict=True):
			key = " ".join((c.account_name or "").split()).lower()
			if key == quality_key:
				quality += flt(c.credit)
			elif key in label_of:
				amounts[label_of[key]] = amounts.get(label_of[key], 0) + flt(c.credit)
		if amounts or quality:
			out[r.name] = frappe._dict(name=r.name, docstatus=r.docstatus, linked=bool(r.reference_name),
				total=flt(r.debit), amounts=amounts, quality=quality)
	return list(out.values())


def _invoice_deductions(receipts):
	"""({deduction: amount} for the part of the trucks billed on the invoice, [not worked out yet])"""
	found, unknown = {}, []
	for receipt, share in receipts.items():
		rows, missing = sheet_deductions(receipt)
		unknown += missing
		for label, amount in rows:
			found[label] = flt(found.get(label, 0) + amount * share, 2)
	return found, list(dict.fromkeys(unknown))


def _left_by_hand(found, entries):
	taken = {label for e in entries for label in e.amounts}
	return {k: v for k, v in found.items() if k not in taken}


def make_draft_deduction_entry(pi):
	"""After a grain invoice is submitted: one draft Journal Entry for its deductions except quality.
	When it cannot be made the invoice is still submitted, and the user is told."""
	if pi.is_return:
		return
	found, unknown = _invoice_deductions(_grain_receipts(pi))
	entries = _deduction_entries(pi)
	_warn_quality_twice(pi, entries)
	if unknown:
		frappe.msgprint(_("Not worked out on the Deduction Sheet: {0}. Deduct it by hand.").format(
			escape_html(", ".join(unknown))), title=_("Deductions"), indicator="orange")
	if entries:  # Accounts already made one for this bill
		if found:
			frappe.msgprint(_("Journal Entry {0} already takes deductions for this supplier bill, so ERP makes none. Check "
				"that it covers: {1}.").format(", ".join(get_link_to_form("Journal Entry", e.name) for e in entries),
				escape_html(", ".join(found))), title=_("Deductions"), indicator="orange")
		return
	lines = {k: (_deduction_account(k, pi.company), v) for k, v in found.items() if v > 0}
	no_account = [k for k, (account, _v) in lines.items() if not account]
	lines = {k: v for k, v in lines.items() if v[0]}
	if no_account:
		frappe.msgprint(_("No account is known for: {0}. Deduct it by hand.").format(escape_html(", ".join(no_account))),
			title=_("Deductions"), indicator="orange")
	if not lines or pi.party_account_currency != frappe.get_cached_value("Company", pi.company, "default_currency"):
		return
	centre = next((i.cost_center for i in pi.items if i.cost_center), None)
	total = flt(sum(v for _account, v in lines.values()), 2)
	if total >= flt(pi.grand_total):
		frappe.msgprint(_("The deductions of {0} are not less than the invoice, so no Journal Entry is made. Check the "
			"Deduction Sheet.").format(fmt_money(total, currency=pi.currency)), title=_("Deductions"), indicator="red")
		return
	frappe.db.savepoint("ts_deduction_entry")
	said = len(frappe.local.message_log)
	try:
		je = frappe.new_doc("Journal Entry")
		je.update({"voucher_type": "Debit Note", "company": pi.company, "posting_date": max(getdate(pi.posting_date), getdate()),
			"cheque_no": pi.bill_no or pi.name, "cheque_date": pi.bill_date or pi.posting_date,
			"user_remark": f"{MADE_BY_ERP} {pi.name}: {', '.join(lines)}"})
		je.append("accounts", {"account": pi.credit_to, "party_type": "Supplier", "party": pi.supplier, "cost_center": centre,
			"debit_in_account_currency": total, "reference_type": "Purchase Invoice", "reference_name": pi.name})
		for account, amount in lines.values():
			je.append("accounts", {"account": account, "cost_center": centre, "credit_in_account_currency": amount})
		je.insert(ignore_permissions=True)
	except Exception:
		frappe.db.rollback(save_point="ts_deduction_entry")
		del frappe.local.message_log[said:]
		frappe.log_error(title="Deduction Journal Entry not made", message=f"{pi.name}\n{frappe.get_traceback()}")
		frappe.msgprint(_("The Journal Entry for {0} could not be made. Make it by hand.").format(
			escape_html(", ".join(lines))), title=_("Deductions"), indicator="red")
		return
	frappe.msgprint(_("Draft Journal Entry {0} of {1} is made for {2}. Accounts checks and submits it.").format(
		get_link_to_form("Journal Entry", je.name), fmt_money(total, currency=pi.currency), escape_html(", ".join(lines))),
		indicator="blue", title=_("Deductions"))


def _warn_quality_twice(pi, entries=None):
	if not _marked_receipt_rows(pi):
		return
	for e in _deduction_entries(pi) if entries is None else entries:
		if e.quality:
			frappe.msgprint(_quality_twice(e, pi.currency), title=_("Quality deducted twice"), indicator="red")


def _quality_twice(entry, currency):
	return _("Journal Entry {0} also takes a quality claim of {1}. The Debit Note already takes quality: remove it from "
		"the Journal Entry.").format(get_link_to_form("Journal Entry", entry.name), fmt_money(entry.quality, currency=currency))


def refuse_cancel_with_entry(pi):
	"""Before an invoice is cancelled: a submitted deduction entry would stay on the supplier without it."""
	# A cascade delete has its own confirmation for linked entries.
	if pi.is_return or frappe.flags.cascade_delete_mode or not _grain_receipts(pi):
		return
	booked = [e.name for e in _deduction_entries(pi) if e.linked and e.docstatus]
	if booked:
		frappe.throw(_("Cancel Journal Entry {0} first: it takes the deductions of this invoice.").format(
			", ".join(get_link_to_form("Journal Entry", n) for n in booked)))


def remove_draft_deduction_entry(pi):
	"""While an invoice is cancelled: the draft entry ERP made for it goes too."""
	for name in set(frappe.get_all("Journal Entry Account", filters={"reference_type": "Purchase Invoice",
			"reference_name": pi.name, "docstatus": 0}, pluck="parent")) if not pi.is_return else ():
		je = frappe.db.get_value("Journal Entry", name, ["user_remark", "amended_from"], as_dict=True)
		others = frappe.db.exists("Journal Entry Account", {"parent": name, "reference_name": ["not in", ["", pi.name]]})
		if je and (je.user_remark or "").startswith(MADE_BY_ERP) and not je.amended_from and not others:
			frappe.delete_doc("Journal Entry", name, ignore_permissions=True)


# ── Deduction Sheet: what the Debit Note and the Journal Entry take ────

def _non_accepted_rows(receipt):
	if not receipt or not frappe.db.has_column("Purchase Receipt Item", MARK):
		return []
	return frappe.get_all("Purchase Receipt Item", filters={"parent": receipt, "parenttype": "Purchase Receipt", MARK: 1},
		fields=["name", "net_amount"])


def fixed_quality_amount(receipt):
	"""The quality amount of a truck received in two rows (0 for a 0% truck), else None: the sheet's own rule."""
	rows = _non_accepted_rows(receipt)
	if rows:
		return flt(sum(flt(r.net_amount) for r in rows), 2)
	if receipt and enabled() and frappe.db.exists("Purchase Receipt", receipt):
		pr = frappe.get_doc("Purchase Receipt", receipt)
		if _is_grain_receipt(pr) and quality_state(pr.ts_token)[0] == 0:
			return 0.0
	return None


def refresh_deduction_sheet(receipt):
	"""After a grain GRN is submitted: its truck's draft Deduction Sheet takes the GRN's figures and the
	order's deductions, so nobody has to press Refresh. Amounts changed by hand stay. A sheet that cannot
	be saved is logged and never stops the GRN."""
	if receipt.get("is_return") or not receipt.get("ts_token") or fixed_quality_amount(receipt.name) is None:
		return
	name = frappe.db.get_value("TS Deduction Sheet", {"token_number": receipt.ts_token, "docstatus": 0}, "name",
		order_by="creation desc")
	if not name:
		return
	frappe.db.savepoint("ts_deduction_sheet")
	said = len(frappe.local.message_log)
	try:
		sheet = frappe.get_doc("TS Deduction Sheet", name)
		sheet.update({"grn_reference": receipt.name, "net_qty_kg": flt(receipt.get("ts_wb_net_kg")),
			"grn_amount": flt(receipt.net_total), "rate_per_quintal": 0, "item_code": None, "item_name": None})
		order = next((i.purchase_order for i in receipt.items if i.purchase_order), None)
		if order and order != sheet.purchase_order:
			if sheet.purchase_order:
				sheet.set("deductions", [])  # another order: its own brokerage, unloading and dhalta come on save
			sheet.purchase_order = order
		sheet.save(ignore_permissions=True)
	except Exception:
		frappe.db.rollback(save_point="ts_deduction_sheet")
		del frappe.local.message_log[said:]
		frappe.log_error(title="Deduction Sheet not refreshed", message=f"{name} / {receipt.name}\n{frappe.get_traceback()}")


def _grain_receipts(pi):
	"""{GRN under the quality rule (two rows, or a 0% truck): the part of its quantity billed on this invoice}"""
	out = {}
	for receipt in sorted({i.purchase_receipt for i in pi.get("items") if i.get("purchase_receipt")}):
		if fixed_quality_amount(receipt) is None:
			continue
		received = sum(flt(q) for q in frappe.get_all("Purchase Receipt Item", filters={"parent": receipt}, pluck="stock_qty"))
		billed = sum(flt(i.qty) * (flt(i.conversion_factor) or 1) for i in pi.items if i.purchase_receipt == receipt)
		out[receipt] = min(billed / received, 1) if received else 1
	return out


def sheet_deductions(receipt):
	"""([(deduction, amount)] of the truck's sheet except quality, [deductions not worked out on it yet])"""
	filters = [{"grn_reference": receipt}]
	token = frappe.db.get_value("Purchase Receipt", receipt, "ts_token")
	if token:
		filters.append({"token_number": token})
	for f in filters:
		sheet = frappe.db.get_value("TS Deduction Sheet", {**f, "docstatus": ["<", 2]}, ["name", "docstatus"],
			order_by="creation desc", as_dict=True)
		if sheet:
			break
	if not sheet:
		return [], _order_deductions(receipt)
	rows = frappe.get_all("TS Deduction Line", filters={"parent": sheet.name, "parenttype": "TS Deduction Sheet",
		"deduction_type": ["!=", "Quality Deduction"]}, fields=["deduction_type", "rate", "actual_amount", "is_overridden"],
		order_by="idx")
	missing = [r.deduction_type for r in rows if flt(r.rate) and not flt(r.actual_amount) and not r.is_overridden]
	if not rows and not sheet.docstatus:
		missing = _order_deductions(receipt)
	return [(r.deduction_type, flt(r.actual_amount)) for r in rows if flt(r.actual_amount)], missing


def _order_deductions(receipt):
	"""The deductions agreed on the receipt's orders, except quality."""
	orders = frappe.get_all("Purchase Receipt Item", filters={"parent": receipt, "purchase_order": ["is", "set"]},
		pluck="purchase_order", distinct=True)
	rows = frappe.get_all("TS PO Deduction Override", filters={"parent": ["in", orders or [""]], "parenttype": "Purchase Order"},
		fields=["deduction_code", "default_rate", "override_rate"], order_by="idx")
	codes = [(r.deduction_code or "").strip().title() for r in rows if flt(r.override_rate) > 0 or flt(r.default_rate) > 0]
	return [c for c in dict.fromkeys(codes) if c not in ("", "Quality")]


def deduction_note(receipts):
	"""The message for the Deduction Sheet and the invoice of a grain GRN under the quality rule ("" for any other)."""
	blocks = []
	for receipt in receipts:
		quality = fixed_quality_amount(receipt)
		if quality is None:
			continue
		company, currency = frappe.db.get_value("Purchase Receipt", receipt, ["company", "currency"])
		money = lambda v: fmt_money(v, currency=currency)
		listed = lambda d: f"{', '.join(f'{escape_html(k)} {money(v)}' for k, v in d.items())} = {money(sum(d.values()))}"
		link = lambda doctype, d: get_link_to_form(doctype, d.name) if frappe.has_permission(doctype, "read",
			doc=d.name) else escape_html(d.name)
		state = lambda d: _("Submitted") if d.docstatus else _("Draft")
		names = frappe.get_all("Purchase Invoice Item", filters={"purchase_receipt": receipt, "docstatus": 1,
			"parenttype": "Purchase Invoice"}, pluck="parent", distinct=True)
		invoices = [frappe.get_doc("Purchase Invoice", n) for n in frappe.get_all("Purchase Invoice",
			filters={"name": ["in", names or [""]], "is_return": 0}, order_by="creation", pluck="name")]
		entries = list({e.name: e for pi in invoices for e in _deduction_entries(pi)}.values())
		text = []
		if quality:
			notes = [d for pi in invoices for d in _debit_notes(pi.name, 0) + _debit_notes(pi.name, 1)]
			line = [_("Quality deduction {0}:").format(money(quality))]
			line += [_("Debit Note {0} ({1}) takes {2}.").format(link("Purchase Invoice", d), state(d),
				money(abs(flt(d.rounded_total or d.grand_total)))) for d in notes]
			if not invoices:
				line.append(_("ERP makes a Debit Note for it when the Purchase Invoice is submitted."))
			elif not notes:
				line.append(_("the invoice has no Debit Note yet. Ask the Accounts Manager to make it."))
			text.append(" ".join(line))
			text += ["<b>" + _quality_twice(e, currency) + "</b>" for e in entries if e.quality]
		found, unknown = sheet_deductions(receipt)
		found = dict(found)
		by_hand = {k: v for k, v in (_left_by_hand(found, entries) if entries else found).items()
			if entries or invoices or not _deduction_account(k, company)}
		by_entry = {k: v for k, v in found.items() if k not in by_hand}
		if by_entry:
			line = [_("Other deductions {0}:").format(listed(by_entry))]
			line += [_("Journal Entry {0} ({1}) takes {2}.").format(link("Journal Entry", e), state(e), money(e.total))
				for e in entries]
			if not entries:
				line.append(_("ERP makes a Journal Entry for them when the Purchase Invoice is submitted."))
			elif len(invoices) == 1 and any(abs(sum(e.amounts.get(k, 0) for e in entries) - v) > 1 for k, v in by_entry.items()):
				line.append(_("The two do not agree: check the Journal Entry."))
			text.append(" ".join(line))
		if text:
			text.append("<b>" + _("Do not deduct these again by hand.") + "</b>")
		if by_hand:
			text.append(_("Still to deduct by hand: {0}.").format(listed(by_hand)))
		if unknown:
			text.append(_("Not worked out yet: {0}. Press 'Refresh from Sources' on the Deduction Sheet.").format(
				escape_html(", ".join(unknown))))
		blocks.append("<br>".join(text))
	return "<br><br>".join(b for b in blocks if b)


# ── fields (after_migrate) ─────────────────────────────────────────────

def seed_fields():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	create_custom_fields({
		"TS Settings": [
			{"fieldname": SWITCH, "fieldtype": "Check", "label": "Grain GRN: Non Accepted Warehouse and Debit Note",
			 "permlevel": 1, "insert_after": "ts_grain_defer_enabled",
			 "description": ("When ON, a grain GRN needs an accepted Quality Inspection and the Grain Manager's submitted "
				"Deduction Suggestion. The deduction % is received in the Non Accepted Warehouse and the Purchase "
				"Invoice makes a draft Debit Note for it.")},
			{"fieldname": WAREHOUSE, "fieldtype": "Link", "options": "Warehouse", "label": "Non Accepted Warehouse",
			 "permlevel": 1, "insert_after": SWITCH, "depends_on": "eval:doc." + SWITCH,
			 "description": "For another company the warehouse of the same name in that company is used."},
		],
		"Item": [
			{"fieldname": GRAIN_ITEM, "fieldtype": "Check", "label": "Grain: quality check needed before GRN",
			 "insert_after": "ts_grn_no_supplier_bill",
			 "description": "Only the IT Head changes this. Works when the Non Accepted switch in TS Settings is ON."},
		],
		"Purchase Receipt Item": [
			{"fieldname": MARK, "fieldtype": "Check", "label": "Non Accepted (Quality)", "read_only": 1,
			 "insert_after": "warehouse", "depends_on": "eval:doc." + MARK, "print_hide": 1},
		],
	}, ignore_validate=True)
