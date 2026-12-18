import frappe
from frappe import _
from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry import ts_tally_names as names


class TSTallyNameMap(Document):
	"""Which Tally name an ERP record has. A person may change only the name; saving it confirms it."""

	def validate(self):
		if self.flags.from_sync:
			self.map_key = names.map_key(self.tally_company, self.erp_doctype, self.erp_name)
			return
		if self.is_new():
			frappe.throw(_("Rows are added by the sync when a document needs a name."), frappe.PermissionError)
		before = self.get_doc_before_save()
		for field in ("tally_company", "erp_doctype", "erp_name", "kind", "map_key"):
			self.set(field, before.get(field))
		name = names.xml.clean(self.tally_name)
		if not name:
			frappe.throw(_("Choose the name as Tally has it."))
		if names.xml.plain(name) != name:
			frappe.throw(_("A name in Tally may not contain &lt; or &gt; here."))
		if names.have_lists(self.tally_company):
			found = [m.master_name for m in names.masters(self.tally_company, self.kind) if names.norm(m.master_name) == names.norm(name)]
			if not found:
				frappe.throw(_("Tally's list of {0} in {1} has no {2}. If it is new in Tally, press Read Tally's lists first.").format(
					_(self.kind), frappe.utils.escape_html(self.tally_company), frappe.utils.escape_html(name)))
			name = found[0]
		self.tally_name, self.status = name, "Confirmed"
		self.note = _("Chosen by {0}").format(frappe.session.user)
