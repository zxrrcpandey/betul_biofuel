"""v2.9.13 — Purchase Invoice supplier-invoice strict-match validator.

Blocks PI submission unless its bill_no + bill_date strictly match every linked
Purchase Receipt's bill_no + bill_date. Skipped when no PR is linked (direct
invoice). Empty values are NOT allowed on either side when a PR is linked.
"""
import frappe
from frappe import _
from frappe.utils import escape_html

from trustbit_ethanol.ts_gate_entry.ts_pr_bill_check import no_bill_items

_COPY_NOTE = "Supplier Invoice No / Date copied from Purchase Invoice {0}"


def _linked_receipts(doc):
    return sorted({(it.purchase_receipt or "").strip() for it in (doc.get("items") or [])} - {""})


def no_bill_receipts(pr_names):
    """Receipts (of those given) whose every item is ticked "Supplier Invoice not required on GRN"."""
    if not pr_names:
        return set()
    rows = frappe.get_all("Purchase Receipt Item", filters={"parent": ["in", list(pr_names)]},
        fields=["parent", "item_code"])
    by_pr = {}
    for r in rows:
        by_pr.setdefault(r.parent, set()).add(r.item_code)
    ticked = no_bill_items({c for codes in by_pr.values() for c in codes})
    return {p for p, codes in by_pr.items() if codes and codes <= ticked}


def copy_bill_to_receipts(doc, method=None):
    """PI.on_submit — the bill reaches its no-bill receipts that have none yet."""
    if doc.get("is_return") or not (doc.bill_no or "").strip() or not doc.bill_date:
        return
    for n in sorted(no_bill_receipts(_linked_receipts(doc))):
        if (frappe.db.get_value("Purchase Receipt", n, "bill_no") or "").strip():
            continue
        frappe.db.set_value("Purchase Receipt", n, {"bill_no": doc.bill_no.strip(), "bill_date": doc.bill_date},
            update_modified=False)
        frappe.get_doc("Purchase Receipt", n).add_comment("Info", _COPY_NOTE.format(doc.name))


def clear_copied_bill(doc, method=None):
    """PI.on_cancel — take back a bill this invoice copied, or hand over another live invoice's bill."""
    for n in sorted(no_bill_receipts(_linked_receipts(doc))):
        if not frappe.db.exists("Comment", {"reference_doctype": "Purchase Receipt", "reference_name": n,
                "comment_type": "Info", "content": _COPY_NOTE.format(doc.name)}):
            continue
        other = frappe.db.sql("""
            SELECT pi.name, pi.bill_no, pi.bill_date FROM `tabPurchase Invoice` pi
            JOIN `tabPurchase Invoice Item` pii ON pii.parent = pi.name
            WHERE pii.purchase_receipt = %s AND pi.docstatus = 1 AND pi.name != %s
              AND pi.is_return = 0 AND IFNULL(pi.bill_no, '') != ''
            ORDER BY pi.posting_date DESC, pi.creation DESC LIMIT 1""", (n, doc.name), as_dict=True)
        values = {"bill_no": other[0].bill_no, "bill_date": other[0].bill_date} if other else {"bill_no": "", "bill_date": None}
        frappe.db.set_value("Purchase Receipt", n, values, update_modified=False)
        if other:
            frappe.get_doc("Purchase Receipt", n).add_comment("Info", _COPY_NOTE.format(other[0].name))


def validate_supplier_invoice_match(doc, method=None):
    linked_prs = sorted({(it.purchase_receipt or "").strip() for it in (doc.get("items") or [])} - {""})
    if not linked_prs:
        return

    pi_no = (doc.bill_no or "").strip()
    pi_date = doc.bill_date

    if not pi_no or not pi_date:
        frappe.throw(
            _("Enter <b>Supplier Invoice No</b> and <b>Supplier Invoice Date</b> on this Purchase Invoice before submitting (linked Purchase Receipts: {0}).").format(escape_html(", ".join(linked_prs))),
            title=_("Supplier Invoice Required"),
        )

    # Receipts holding only "Supplier Invoice not required on GRN" items carry no bill to match.
    no_bill = no_bill_receipts(linked_prs)
    linked_prs = [n for n in linked_prs if n not in no_bill]
    if not linked_prs:
        return

    pr_rows = frappe.get_all(
        "Purchase Receipt",
        filters={"name": ["in", linked_prs]},
        fields=["name", "bill_no", "bill_date"],
    )
    by_name = {r.name: r for r in pr_rows}

    distinct_no = {(by_name[n].bill_no or "").strip() for n in linked_prs}
    distinct_date = {by_name[n].bill_date for n in linked_prs}

    if len(distinct_no) > 1 or len(distinct_date) > 1:
        rows = "<br>".join("&bull; " + escape_html(n) + ": " + escape_html(by_name[n].bill_no or "(empty)") + " / " + escape_html(str(by_name[n].bill_date) if by_name[n].bill_date else "(empty)") for n in linked_prs)
        frappe.throw(
            _("Linked Purchase Receipts have conflicting Supplier Invoice No / Date — fix the receipts so they match before submitting this Invoice:<br>{0}").format(rows),
            title=_("Conflicting Supplier Invoice on Receipts"),
        )

    for n in linked_prs:
        pr_no = (by_name[n].bill_no or "").strip()
        pr_date = by_name[n].bill_date
        if not pr_no or not pr_date:
            frappe.throw(
                _("Purchase Receipt <b>{0}</b> is missing Supplier Invoice No / Date. Amend the receipt and set both fields, then submit this Invoice.").format(escape_html(n)),
                title=_("Receipt Missing Supplier Invoice"),
            )
        if pr_no != pi_no or str(pr_date) != str(pi_date):
            frappe.throw(
                _("Supplier Invoice mismatch with Purchase Receipt <b>{0}</b>:<br>Invoice: {1} / {2}<br>Receipt: {3} / {4}").format(
                    escape_html(n), escape_html(pi_no), escape_html(str(pi_date)), escape_html(pr_no), escape_html(str(pr_date))
                ),
                title=_("Supplier Invoice Mismatch"),
            )
