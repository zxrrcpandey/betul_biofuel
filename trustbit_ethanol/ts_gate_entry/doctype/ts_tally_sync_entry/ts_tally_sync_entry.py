import frappe
from frappe import _
from frappe.model.document import Document


class TSTallySyncEntry(Document):
	def validate(self):
		"""Rows come from the sync and change only through it, whoever asks."""
		if not (self.is_new() and self.flags.from_sync):
			frappe.throw(_("Tally Sync Entries are written by the sync only."), frappe.PermissionError)
		# one row per ERP document and action, whatever the Tally company is called: renaming the company
		# in Settings must not send everything again
		self.dedupe_key = f"{self.reference_doctype}|{self.reference_name}|{self.action}"
		if self.reference_doctype in ("Supplier", "Item", "UOM"):  # a name is made once in each Tally company
			self.dedupe_key += f"|{' '.join(str(self.tally_company or '').lower().split())}"

	def on_trash(self):
		frappe.throw(_("Tally Sync Entries are kept: they show what is already in Tally."))
