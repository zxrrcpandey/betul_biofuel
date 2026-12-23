# TS NRGP Register — one row per submitted TS Non Returnable Gate Pass.
# SINGLE-TABLE query over `tabTS Non Returnable Gate Pass` only (items_count
# via a correlated subquery on its own child `tabTS NRGP Item`) — deliberately
# NO chain hop, so the report_utils invariant is satisfied by not hopping at
# all. Roles are applied post-migrate via ORM by setup_nrgp.py (L281);
# G1 Security / G2 Gate Operator deliberately excluded — the register carries
# `value` and raw SQL bypasses permlevel (L297 class).

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from trustbit_ethanol.ts_gate_entry.report import report_utils as ru  # noqa — mandatory import per house invariant L409-412; no hop in this report


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{
			"fieldname": "nrgp",
			"label": _("NRGP"),
			"fieldtype": "Link",
			"options": "TS Non Returnable Gate Pass",
			"width": 150,
		},
		{
			# Deliberately Data, NOT Link -> Supplier/Customer: a Link column
			# gates the whole report on that doctype's read permission.
			"fieldname": "party",
			"label": _("Party / Destination"),
			"fieldtype": "Data",
			"width": 190,
		},
		{
			"fieldname": "scenario",
			"label": _("Scenario"),
			"fieldtype": "Data",
			"width": 130,
		},
		{
			"fieldname": "challan_date",
			"label": _("Date"),
			"fieldtype": "Date",
			"width": 100,
		},
		{
			# SI number for Sale mode, else "Challan" — which statutory
			# document accompanied the movement.
			"fieldname": "document_ref",
			"label": _("Statutory Doc"),
			"fieldtype": "Data",
			"width": 140,
		},
		{
			"fieldname": "items_count",
			"label": _("Items"),
			"fieldtype": "Int",
			"width": 65,
		},
		{
			"fieldname": "qty",
			"label": _("Qty Out"),
			"fieldtype": "Float",
			"precision": 2,
			"width": 95,
		},
		{
			"fieldname": "value",
			"label": _("Value"),
			"fieldtype": "Currency",
			"width": 120,
		},
		{
			"fieldname": "stock_entry",
			"label": _("Stock Entry"),
			"fieldtype": "Data",
			"width": 130,
		},
		{
			"fieldname": "age_days",
			"label": _("Age (Days)"),
			"fieldtype": "Int",
			"width": 90,
		},
		{
			"fieldname": "status",
			"label": _("Status"),
			"fieldtype": "Data",
			"width": 140,
		},
	]


def get_data(filters):
	conditions, values = build_conditions(filters)

	rows = frappe.db.sql(
		"""
		SELECT
			gp.name           AS nrgp,
			gp.party_name     AS party,
			gp.scenario       AS scenario,
			gp.challan_date   AS challan_date,
			gp.sales_invoice  AS sales_invoice,
			(SELECT COUNT(*)
			   FROM `tabTS NRGP Item` it
			  WHERE it.parent = gp.name
			    AND it.parenttype = 'TS Non Returnable Gate Pass') AS items_count,
			gp.total_qty_out  AS qty,
			gp.total_taxable_value AS value,
			gp.stock_entry    AS stock_entry,
			gp.status         AS status
		FROM `tabTS Non Returnable Gate Pass` gp
		WHERE gp.docstatus = 1 {conditions}
		ORDER BY gp.challan_date DESC, gp.name DESC
		""".format(conditions=conditions),
		values,
		as_dict=True,
	)

	# age_days computed in PYTHON on the server-local (IST) date — NEVER via
	# SQL NOW()/CURDATE(): prod SQL NOW() is UTC (5.5 h skew).
	today = getdate(nowdate())
	data = []
	for row in rows:
		row.age_days = (today - getdate(row.challan_date)).days \
			if row.challan_date else None
		row.document_ref = row.sales_invoice or _("Challan")
		row.qty = flt(row.qty, 2)
		data.append(row)
	return data


def build_conditions(filters):
	"""Parameterized WHERE fragments only — no value is ever interpolated."""
	conditions = []
	values = {}

	status = filters.get("status")
	if isinstance(status, str):
		try:
			status = frappe.parse_json(status)
		except Exception:
			status = [status]
	if status:
		conditions.append("AND gp.status IN %(status)s")
		values["status"] = tuple(status)

	scenario = filters.get("scenario")
	if isinstance(scenario, str):
		try:
			scenario = frappe.parse_json(scenario)
		except Exception:
			scenario = [scenario]
	if scenario:
		conditions.append("AND gp.scenario IN %(scenario)s")
		values["scenario"] = tuple(scenario)

	if filters.get("from_date"):
		conditions.append("AND gp.challan_date >= %(from_date)s")
		values["from_date"] = filters.get("from_date")

	if filters.get("to_date"):
		conditions.append("AND gp.challan_date <= %(to_date)s")
		values["to_date"] = filters.get("to_date")

	if filters.get("cost_center"):
		conditions.append("AND gp.cost_center = %(cost_center)s")
		values["cost_center"] = filters.get("cost_center")

	return " ".join(conditions), values
