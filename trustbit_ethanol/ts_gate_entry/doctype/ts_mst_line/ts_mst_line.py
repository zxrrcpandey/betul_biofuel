import frappe
from frappe import _
from frappe.model.document import Document


def refuse_alone(row):
	"""A child row saved or deleted on its own (REST /api/resource/<child>/<row>) skips the parent's
	checks. A parent save never runs a child's validate/on_trash, so refusing here blocks only that route."""
	if not row.flags.mst_server_write:
		frappe.throw(_("Change this row from its {0}.").format(_(row.parenttype or "document")), frappe.PermissionError)


def refuse_rename(doc, *args):
	"""MST names carry meaning (month, department). The whitelisted Document.rename lets any READER skip
	every rename check with validate_rename=false (Frappe v15 before the 7 Oct 2026 upstream fix);
	after_rename is the one hook that still runs, and throwing there rolls the rename back."""
	frappe.throw(_("MST records cannot be renamed."), frappe.PermissionError)


class TSMSTLine(Document):
	def validate(self):
		refuse_alone(self)

	def on_trash(self):
		refuse_alone(self)

	after_rename = refuse_rename
