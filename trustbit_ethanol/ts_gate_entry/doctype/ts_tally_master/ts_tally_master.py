import frappe
from frappe import _
from frappe.model.document import Document


class TSTallyMaster(Document):
	"""A copy of Tally's list, replaced whole each time the list is read. Written by the sync only."""

	def validate(self):
		frappe.throw(_("This list is read from Tally. Press Read Tally's lists on the Tally Sync Settings."), frappe.PermissionError)
