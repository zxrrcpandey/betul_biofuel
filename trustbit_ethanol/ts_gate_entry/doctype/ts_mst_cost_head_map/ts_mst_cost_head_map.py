from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry.doctype.ts_mst_line.ts_mst_line import refuse_alone, refuse_rename


class TSMSTCostHeadMap(Document):
	after_rename = refuse_rename

	# TSMSTCostHead.validate checks the rows (one cost center / item feeds one head)
	def validate(self):
		refuse_alone(self)

	def on_trash(self):
		refuse_alone(self)
