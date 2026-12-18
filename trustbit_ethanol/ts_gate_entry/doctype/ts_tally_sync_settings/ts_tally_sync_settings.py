"""Switches of the Tally sync and what is known about the Tally computer. No field carries a JSON default:
a Single's default overwrites the stored value on every migrate."""

import frappe
from frappe import _
from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry import ts_tally_sync as sync


class TSTallySyncSettings(Document):
	def validate(self):
		self._keep_status_fields()
		self._check_companies()
		try:
			sync.parse_ip_list(self.ip_allowlist)
		except ValueError as error:
			frappe.throw(_("This is not an internet address: {0}").format(frappe.utils.escape_html(str(error))))
		if self.send_journal and not self.journal_from:
			frappe.throw(_("Fill in Journals from."))
		if self.send_purchase_invoice and not self.purchase_invoice_from:
			frappe.throw(_("Fill in Purchase Invoices from."))
		for field in ("supplier_group", "stock_group", "godown"):
			self.set(field, sync.xml.clean(self.get(field)))
			if sync.xml.plain(self.get(field)) != self.get(field):
				frappe.throw(_("Names in Tally may not contain &lt; or &gt; here."))
		if self.enabled and not self.companies:
			frappe.throw(_("Add at least one company before switching the sync on."))

	def _keep_status_fields(self):
		"""Only the program's calls write these. The lock keeps a call from slipping in between."""
		stored = sync._state()
		for field in self.meta.fields:
			if field.permlevel == 1 and field.fieldtype not in ("Section Break", "Column Break"):
				self.set(field.fieldname, stored.get(field.fieldname))

	def _check_companies(self):
		seen_company, seen_tally = set(), set()
		for row in self.companies:
			row.tally_company = sync.xml.clean(row.tally_company)
			if not row.tally_company:
				frappe.throw(_("Row {0}: write the company name as Tally shows it.").format(row.idx))
			if sync.xml.plain(row.tally_company) != row.tally_company:
				frappe.throw(_("Row {0}: the company name in Tally may not contain < or >.").format(row.idx).replace("<", "&lt;"))
			if row.company in seen_company:
				frappe.throw(_("{0} is in the list twice.").format(row.company))
			if row.tally_company.lower() in seen_tally:
				frappe.throw(_("Two companies cannot go into the same Tally company: {0}").format(
					frappe.utils.escape_html(row.tally_company)))
			seen_company.add(row.company)
			seen_tally.add(row.tally_company.lower())
