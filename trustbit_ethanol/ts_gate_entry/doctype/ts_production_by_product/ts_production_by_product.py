# Copyright (c) 2026, Trustbit Technologies and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from trustbit_ethanol.ts_gate_entry import ts_production_api as api


class TSProductionByProduct(Document):
	"""Child row: one by-product (e.g. DDGS / DWGS / LCO2) produced in a TS
	Production Entry. By-products are data-driven from the BOM Scrap Items;
	this row holds the BOM-standard qty vs the actual qty + variance %.
	All derived values are computed by the parent controller."""

	def validate(self):
		# Runs only when this row is saved by itself, never in the run's own save
		api.refuse_row_after_draft(self)

	def on_trash(self):
		api.refuse_row_after_draft(self)
