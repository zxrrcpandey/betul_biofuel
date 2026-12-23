"""MST Form: one department's lines for one month (or the single form). Made only by the Sheet's
"Create forms"; never deleted, so each form keeps its history. Users reach their form through a
User Permission on TS MST Department (Applicable For: TS MST Form)."""

import frappe
from frappe import _
from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_rename

# company/month too: Frappe re-fetches them from a sheet sent in the payload before validate runs
CONTROL_FIELDS = ("sheet", "company", "month", "department", "status", "completed_by", "completed_at",
	"erp_refreshed_at", "line_count", "total_amount", "changed_count", "typed_count", "excluded_count", "red_count")


def is_coordinator(sheet):
	"""Coordinator = can write the month's sheet (Accounts / System Manager today; comes from DocPerm)."""
	return bool(sheet) and frappe.has_permission("TS MST Sheet", "write", doc=sheet)


class TSMSTForm(Document):
	after_rename = refuse_rename

	def before_insert(self):
		if not self.flags.mst_server_write:  # REST, Duplicate, System Manager: forms come from the sheet only
			frappe.throw(_("Forms are made from the month's MST Sheet (Create forms)."), frappe.PermissionError)

	def autoname(self):
		self.name = f"{self.sheet}-{self.department}"  # a second press cannot make a duplicate

	def validate(self):
		if self.flags.mst_server_write:
			return
		old = self.get_doc_before_save()
		for f in CONTROL_FIELDS:
			self.set(f, old.get(f))
		self._check_writer()
		self.set("lines", [r.as_dict() for r in old.lines])  # line editing arrives with the line rules

	def _check_writer(self):
		"""Fail closed: a non-coordinator needs a User Permission for this form's department."""
		if is_coordinator(self.sheet):
			return
		ups = frappe.get_all("User Permission", fields=["apply_to_all_doctypes", "applicable_for"], filters={
			"user": frappe.session.user, "allow": "TS MST Department", "for_value": self.department})
		if not any(u.apply_to_all_doctypes or u.applicable_for == "TS MST Form" for u in ups):
			frappe.throw(_("Only users of {0} can change this form.").format(self.department), frappe.PermissionError)

	def on_trash(self):
		if not self.flags.mst_server_write:
			frappe.throw(_("MST forms cannot be deleted; they keep the month's history."), frappe.PermissionError)
