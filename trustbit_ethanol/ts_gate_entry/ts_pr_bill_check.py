"""
v2.8.0.1 — Supplier Invoice duplicate check on Purchase Receipt.

Warns (not blocks) when the same supplier + bill_no combination already exists
on another submitted Purchase Receipt. Prevents accidental double-entry when
a supplier sends the same invoice with two trucks.

IT Head / System Manager / Administrator can save anyway — the check is a
guard-rail, not a hard gate.
"""

import frappe
from frappe.utils import cint, getdate


def validate_unique_supplier_bill(doc, method=None):
	"""PR.validate hook — warn on duplicate supplier bill_no."""
	if not doc.get("bill_no") or not doc.get("supplier"):
		return

	# Find other non-cancelled PRs with same supplier + bill_no (case-insensitive exact match)
	duplicates = frappe.db.sql(
		"""
		SELECT name, posting_date, docstatus
		FROM `tabPurchase Receipt`
		WHERE supplier = %s
		  AND bill_no = %s
		  AND name != %s
		  AND docstatus != 2
		LIMIT 5
		""",
		(doc.supplier, doc.bill_no, doc.name or ""),
		as_dict=True,
	)

	if not duplicates:
		return

	# Build warning message with links to the duplicate PR(s)
	dup_list = "<br>".join(
		f"• <a href='/app/purchase-receipt/{d.name}' target='_blank'>{d.name}</a>"
		f" (posted {d.posting_date}, {'submitted' if d.docstatus == 1 else 'draft'})"
		for d in duplicates
	)

	msg = (
		f"⚠️ <b>Duplicate Supplier Invoice detected</b><br>"
		f"Supplier <b>{frappe.utils.escape_html(doc.supplier)}</b> already has "
		f"Purchase Receipt(s) with Invoice No <b>{frappe.utils.escape_html(doc.bill_no)}</b>:<br><br>"
		f"{dup_list}<br><br>"
		f"If this is a legitimate second GRN against the same invoice (e.g. partial delivery), "
		f"proceed with save. Otherwise, cancel and use the existing PR."
	)

	# Privileged roles get a softer indicator; everyone else gets a louder warning.
	allowed_bypass = {"IT Head", "System Manager", "Administrator"}
	user_roles = set(frappe.get_roles(frappe.session.user))

	if user_roles & allowed_bypass:
		frappe.msgprint(msg, title="Duplicate Invoice (informational)", indicator="orange")
	else:
		# Non-privileged users get a modal warning but save still proceeds
		# (this is a warning, not a block — user can override by acknowledging).
		frappe.msgprint(msg, title="Duplicate Invoice Warning", indicator="red", alert=True)


def require_supplier_bill_on_submit(doc, method=None):
	"""PR.before_submit — Supplier Invoice No + Date are MANDATORY before submitting.

	v2.16.4 — enforced at SUBMIT (not on every save): the Stores Receiving
	Dashboard / Token GRN create DRAFT Purchase Receipts that legitimately have no
	supplier invoice yet at goods-receipt time. Drafts may be saved without these;
	a finalized (submitted) PR must always record the supplier invoice.
	"""
	missing = []
	if not (doc.get("bill_no") or "").strip():
		missing.append("Supplier Invoice No")
	if not doc.get("bill_date"):
		missing.append("Supplier Invoice Date")
	if not missing:
		return
	codes = [it.item_code for it in (doc.get("items") or []) if it.item_code]
	no_bill = no_bill_items(codes)
	# Every item is marked "Supplier Invoice not required on GRN": the bill comes with the Purchase Invoice.
	if codes and set(codes) <= no_bill:
		return
	need = ""
	if no_bill:
		need = "<br>Items that need the Supplier Invoice: <b>{0}</b>".format(
			frappe.utils.escape_html(", ".join(sorted(set(codes) - no_bill))))
	frappe.throw(
		"Please enter <b>{0}</b> before submitting this Purchase Receipt.{1}".format(
			" and ".join(missing), need
		),
		title="Supplier Invoice Required",
	)


NO_BILL_FIELD = "ts_grn_no_supplier_bill"


def no_bill_items(item_codes):
	"""Item codes (of those given) ticked "Supplier Invoice not required on GRN"."""
	codes = sorted({c for c in (item_codes or []) if c})
	if not codes or not frappe.db.has_column("Item", NO_BILL_FIELD):
		return set()
	return set(frappe.get_all("Item", filters={"name": ["in", codes], NO_BILL_FIELD: 1}, pluck="name"))


def refuse_mixed_truck(gate_entry_name, token_name):
	"""Stores screens make one GRN per truck: refuse a truck that mixes no-bill and normal items."""
	codes = frappe.get_all("TS Gate Entry Item", filters={"parent": gate_entry_name}, pluck="item_code")
	no_bill = no_bill_items(codes)
	normal = sorted({c for c in codes if c} - no_bill)
	if not (no_bill and normal):
		return
	esc = frappe.utils.escape_html
	frappe.throw(
		"This truck brings items that need no Supplier Invoice (<b>{0}</b>) together with items "
		"that need one (<b>{1}</b>).<br><br>Make the GRNs from the Purchase Order instead: one GRN "
		"for each kind, and pick this truck's Token <b>{2}</b> on each GRN.".format(
			esc(", ".join(sorted(no_bill))), esc(", ".join(normal)), esc(token_name)),
		title="Mixed truck: make GRNs from the Purchase Order",
	)


_WEIGHED_GRN_STATUSES = ("Tare Weighed", "GRN Created", "Plant Exited", "Campus Exited", "Exited")


def _receipt_pos(doc):
	return {it.purchase_order for it in (doc.get("items") or []) if it.get("purchase_order")}


def check_grn_token(doc, method=None):
	"""PR.validate — a Token picked on a GRN must be a truck that brought this GRN's Purchase Order."""
	token = doc.get("ts_token")
	if token and doc.get("is_return"):
		frappe.throw("A Purchase Return never carries a truck's Token. Clear the TS Token field.",
			title="Wrong Token")
	before = doc.get_db_value("ts_token") if not doc.is_new() else None
	if not token or token == before:
		return
	if before:
		frappe.throw("The Token of a GRN cannot be changed once it is saved.", title="Token already set")
	tok = frappe.db.get_value("TS Token", token,
		["docstatus", "entry_type", "stock_direction", "status"], as_dict=True)
	if not tok or tok.docstatus == 2 or tok.entry_type != "Material" or tok.stock_direction == "Stock OUT":
		frappe.throw("Token {0} is not an incoming material truck.".format(frappe.utils.escape_html(token)),
			title="Wrong Token")
	ge = frappe.db.get_value("TS Gate Entry", {"token_number": token, "docstatus": 1},
		["name", "purchase_order", "requires_weighing", "material_flow"], as_dict=True)
	if not ge:
		frappe.throw("Token {0} has no submitted Gate Entry.".format(frappe.utils.escape_html(token)),
			title="Wrong Token")
	ge_pos = {ge.purchase_order}
	for child in ("TS Gate Entry Item", "TS Gate Entry PO"):
		ge_pos.update(frappe.get_all(child, filters={"parent": ge.name, "parenttype": "TS Gate Entry"},
			pluck="purchase_order"))
	pos = _receipt_pos(doc)
	if not pos or not pos <= ge_pos:
		frappe.throw("Truck {0} did not bring Purchase Order {1}. Pick the Token of the truck that brought it.".format(
			frappe.utils.escape_html(token), frappe.utils.escape_html(", ".join(sorted(pos - ge_pos)) or "-")),
			title="Wrong Token")
	weighed = cint(ge.requires_weighing) or (ge.material_flow or "") != "Non-Raw Material"
	if weighed and tok.status not in _WEIGHED_GRN_STATUSES:
		frappe.throw("Truck {0} is at '{1}'. Its GRN can be made after the tare weight.".format(
			frappe.utils.escape_html(token), frappe.utils.escape_html(tok.status or "")), title="Not weighed yet")
	doc.ts_gate_entry = ge.name


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def token_query(doctype, txt, searchfield, start, page_len, filters):
	"""Token picker on a draft GRN: trucks whose Gate Entry carries one of the given Purchase Orders."""
	pos = [p for p in ((filters or {}).get("purchase_orders") or []) if isinstance(p, str) and p]
	if not pos:
		return []
	names = frappe.db.sql("""
		SELECT DISTINCT ge.token_number FROM `tabTS Gate Entry` ge
		WHERE ge.docstatus = 1 AND IFNULL(ge.token_number, '') != ''
		  AND (ge.purchase_order IN %(pos)s
		    OR EXISTS (SELECT 1 FROM `tabTS Gate Entry Item` gi WHERE gi.parent = ge.name AND gi.purchase_order IN %(pos)s)
		    OR EXISTS (SELECT 1 FROM `tabTS Gate Entry PO` gp WHERE gp.parent = ge.name AND gp.purchase_order IN %(pos)s))
	""", {"pos": tuple(pos)}, pluck=True)
	if not names:
		return []
	rows = frappe.get_list("TS Token",
		filters=[["name", "in", names], ["docstatus", "!=", 2]],
		or_filters=[["name", "like", f"%{txt}%"], ["vehicle_number", "like", f"%{txt}%"]] if txt else None,
		fields=["name", "vehicle_number", "status"], order_by="creation desc",
		limit_start=start, limit_page_length=page_len)
	return [(r.name, r.vehicle_number or "", r.status or "") for r in rows]


def guard_no_bill_tick(doc, method=None):
	"""Item.validate — only the IT Head changes the two GRN ticks of an Item."""
	if frappe.session.user == "Administrator" or "IT Head" in frappe.get_roles():
		return
	for field, label in ((NO_BILL_FIELD, "Supplier Invoice not required on GRN"),
			("ts_grain_item", "Grain: quality check needed before GRN")):
		new = cint(doc.get(field))
		if not doc.meta.has_field(field) or new == (0 if doc.is_new() else cint(doc.get_db_value(field))):
			continue
		frappe.throw("Only the IT Head can change <b>{0}</b>.".format(label),
			title="Not permitted", exc=frappe.PermissionError)
