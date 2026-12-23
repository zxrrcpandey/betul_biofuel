import frappe
from frappe import _
from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_rename


class TSMSTDepartment(Document):
	after_rename = refuse_rename

	def before_insert(self):
		self.flags.name_set = False  # the name always comes from department_name, never from the request

	def validate(self):
		self.department_name = (self.department_name or "").strip()
		# it becomes part of each form's name and URL
		if any(c in self.department_name for c in "/|#?%") or len(self.department_name) > 60:
			frappe.throw(_("Department name: up to 60 characters, without / | # ? %"))
		if self.is_all_heads:
			other = frappe.db.get_value("TS MST Department", {"is_all_heads": 1, "name": ("!=", self.name)})
			if other:
				frappe.throw(_("Only one department can be the single form. {0} already is.").format(other))
		if self.is_all_heads and frappe.db.exists("TS MST Cost Head", {"department": self.name}):
			frappe.throw(_("Cost heads point to this department, so it cannot be the single form."))
