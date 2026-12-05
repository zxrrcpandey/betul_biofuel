# 5 Dec 2026 — PO approval by Cost Center: one line per Cost Center, the amount
# from which the MD must approve a PO. Read by ts_po_approval._route_po.
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class TSPOCostCenterLimit(Document):
	def validate(self):
		if frappe.db.get_value("Cost Center", self.cost_center, "is_group"):
			frappe.throw(_("Choose a Cost Center that is not a group."))
		if flt(self.md_approval_from) < 0:
			frappe.throw(_("MD approval from cannot be negative."))
		self.md_approval_from = flt(self.md_approval_from)
