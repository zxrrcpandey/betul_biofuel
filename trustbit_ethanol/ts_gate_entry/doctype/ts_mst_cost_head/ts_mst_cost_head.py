import frappe
from frappe import _
from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_rename


class TSMSTCostHead(Document):
	after_rename = refuse_rename

	def before_insert(self):
		self.flags.name_set = False  # the name always comes from head_name, never from the request

	def validate(self):
		self.head_name = (self.head_name or "").strip()
		if "|" in self.head_name:
			frappe.throw(_("Head name cannot contain |"))  # used as a separator in grouped line keys
		if (self.head_no or 0) < 1:
			frappe.throw(_("Head No. must be 1 or more"))
		self._check_department()
		if self.section == "Excluded":
			self.budget_basis = "None"
		if self.budget_basis == "None":
			self.default_budget = 0
		self._check_maps()

	def _check_department(self):
		if self.section == "Excluded":
			self.department = None  # excluded lines belong to no department; they stay on the sheet
			return
		if not self.department:
			frappe.throw(_("Pick the department that fills this head"))
		if frappe.db.get_value("TS MST Department", self.department, "is_all_heads"):
			frappe.throw(_("{0} is the single-form department; pick a real department").format(self.department))

	def _check_maps(self):
		ccs, items = set(), set()
		for row in self.maps:
			if row.map_type == "Item":
				row.cost_center = None
				if not row.item_code:
					frappe.throw(_("Row {0}: pick an item").format(row.idx))
				if row.item_code in items:
					frappe.throw(_("Row {0}: item {1} is listed twice").format(row.idx, row.item_code))
				items.add(row.item_code)
			else:
				row.item_code = row.item_name = None
				if not row.cost_center:
					frappe.throw(_("Row {0}: pick a cost center").format(row.idx))
				if row.cost_center in ccs:
					frappe.throw(_("Row {0}: cost center {1} is listed twice").format(row.idx, row.cost_center))
				ccs.add(row.cost_center)
		for field, values in (("cost_center", ccs), ("item_code", items)):
			if not values:
				continue
			taken = frappe.get_all("TS MST Cost Head Map", fields=["parent", field], filters={
				"parenttype": "TS MST Cost Head", "parent": ("!=", self.name or ""), field: ("in", list(values))})
			if taken:
				frappe.throw(_("{0} already feeds head {1}. One cost center or item can feed only one head.")
					.format(taken[0][field], taken[0].parent))
