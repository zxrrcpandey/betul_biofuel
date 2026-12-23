from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_alone, refuse_rename


class TSMSTSheetHead(Document):
	after_rename = refuse_rename

	# TSMSTSheet.validate rebuilds the rows from the master and keeps only `budget`
	def validate(self):
		refuse_alone(self)

	def on_trash(self):
		refuse_alone(self)
