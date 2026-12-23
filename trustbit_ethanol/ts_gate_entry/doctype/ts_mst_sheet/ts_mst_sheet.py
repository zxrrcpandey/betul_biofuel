"""MST Sheet: one per company and month. It holds production litres, the month's budgets and,
later, the lines no department owns. Its forms (TS MST Form) are made only by `create_forms`."""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_first_day, get_last_day, getdate

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_rename

FORM = "TS MST Form"
SERVER_FIELDS = ("last_fetch_at", "last_fetch_by", "last_fetch_note", "grain_amount", "grain_lines")


class TSMSTSheet(Document):
	after_rename = refuse_rename

	def before_insert(self):
		self.flags.name_set = False  # a request may not pick the name; one sheet per month

	def autoname(self):
		abbr = frappe.get_cached_value("Company", self.company, "abbr")
		if not abbr or not self.month:
			frappe.throw(_("Pick the company and the month"))
		self.name = f"MST-{abbr}-{getdate(self.month).strftime('%Y-%m')}"  # one sheet per month: the key says so

	def validate(self):
		self.month = get_first_day(self.month)
		self.from_date, self.to_date = self.month, get_last_day(self.month)
		old = None if self.is_new() else self.get_doc_before_save()
		if not self.flags.mst_server_write:
			for f in SERVER_FIELDS:  # written only by the ERP fetch
				self.set(f, old.get(f) if old else None)
			if old and self.version != old.version and frappe.db.exists(FORM, {"sheet": self.name}):
				frappe.throw(_("Forms already exist for this month, so the way it is filled cannot be changed here."))
			# lines with no department: edited only through the server flows of later steps
			self.set("sheet_lines", [r.as_dict() for r in old.sheet_lines] if old else [])
		self._rebuild_budgets(old)

	def _rebuild_budgets(self, old):
		"""Rows come from the master (new sheet) or the saved sheet; only `budget` is taken from the user."""
		if old:
			sent = {r.name: r.budget for r in self.budgets if r.name}
			rows = [dict(r.as_dict(), budget=sent.get(r.name, r.budget)) for r in old.budgets]  # keeps owner/creation
		else:  # a duplicated sheet carries last month's budgets per head
			sent = {r.cost_head: r.budget for r in self.budgets if r.cost_head}
			heads = frappe.get_all("TS MST Cost Head", order_by="head_no asc",
				filters={"disabled": 0, "section": ("!=", "Excluded")},
				fields=["name", "head_no", "budget_basis", "default_budget"])
			rows = [dict(cost_head=h.name, head_no=h.head_no, budget_basis=h.budget_basis,
				default_budget=h.default_budget, budget=sent.get(h.name, h.default_budget)) for h in heads]
		for r in rows:
			r["budget"] = 0 if r["budget_basis"] == "None" else flt(r["budget"], 4)
		self.set("budgets", rows)


def _wanted_departments(version):
	if version == "Single form":
		dept = frappe.db.get_value("TS MST Department", {"is_all_heads": 1, "disabled": 0})
		if not dept:
			frappe.throw(_("No department is ticked 'All heads (single form)'"))
		return [dept]
	rows = frappe.db.sql("""
		select h.department from `tabTS MST Cost Head` h
		join `tabTS MST Department` d on d.name = h.department
		where h.disabled = 0 and h.section != 'Excluded' and d.disabled = 0 and d.is_all_heads = 0
		group by h.department order by min(h.head_no)""")
	if not rows:
		frappe.throw(_("No cost head has a department yet"))
	return [r[0] for r in rows]


@frappe.whitelist(methods=["POST"])
def create_forms(sheet):
	"""Make the month's forms (one per department, or the single form). Safe to press twice."""
	sh = frappe.get_doc("TS MST Sheet", sheet, for_update=True)
	sh.check_permission("write")
	all_heads = frappe.db.get_value("TS MST Department", {"is_all_heads": 1})
	single = sh.version == "Single form"
	active = frappe.get_all(FORM, filters={"sheet": sh.name, "status": ("!=", "Not in use")}, pluck="department")
	if any((d == all_heads) != single for d in active):
		frappe.throw(_("Forms of the other way of filling already exist for this month."))
	made = 0
	for dept in _wanted_departments(sh.version):
		if frappe.db.exists(FORM, f"{sh.name}-{dept}"):
			continue
		form = frappe.get_doc({"doctype": FORM, "sheet": sh.name, "department": dept})
		form.flags.mst_server_write = True
		try:
			form.insert(ignore_permissions=True)  # nobody holds Create on forms; sheet write was checked above
			made += 1
		except frappe.DuplicateEntryError:  # pressed twice at the same moment
			frappe.clear_messages()
	return made
