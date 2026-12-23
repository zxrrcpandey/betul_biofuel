# Copyright (c) 2026, Trustbit Software and contributors
# NRGP (Non-Returnable Gate Pass) — after_migrate seeder (v2.50.0, Phase N1).
#
# Phase N1 ships: the kill switch `ts_nrgp_enabled` (Check, default OFF —
# fail-closed readers, gates CREATION only per D3-4) and the Stores workspace
# shortcut. Phase N2 adds: register report roles + G1/G2 gate workspace
# shortcuts.
#
# Seeder posture: the Custom Field uses create_custom_fields(update=True) and
# is therefore self-healing on every migrate (L340 n/a — no Property Setter,
# no Select enum). The kill switch is deliberately a Custom Field, NEVER a
# ts_settings.json field (L227 overwrite-on-migrate + the json carries
# unshipped foreign WIP). Workspace/report helpers are IMPORTED from
# setup_rgp (generalized there in this same version — L-1 single source).

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from trustbit_ethanol.ts_gate_entry.setup_rgp import (
	_add_workspace_shortcut,
	_apply_report_roles,
)

NRGP_SHORTCUT_LABEL = "Non-Returnable Gate Pass"
NRGP_DOCTYPE = "TS Non Returnable Gate Pass"

# Phase N2 (v2.54.0): register roles applied via ORM (L281 — migrate does not
# sync a Report's roles). G1 Security / G2 Gate Operator deliberately
# EXCLUDED: the register carries `value` and raw SQL bypasses permlevel
# (L297 class) — the role list is the only fence.
NRGP_REPORT_NAME = "TS NRGP Register"
NRGP_REPORT_ROLES = (
	"System Manager", "IT Head", "Stores Manager", "Stores User",
	"CEO", "MD", "Purchase Manager", "Purchase User",
	"Accounts Manager", "Accounts User", "Department Head", "AVP",
)


def setup_nrgp():
	"""Idempotent — safe on every migrate (hooks.py after_migrate)."""
	_create_nrgp_settings_field()
	_add_workspace_shortcut("Stores", NRGP_SHORTCUT_LABEL, NRGP_DOCTYPE,
		color="Red", id_prefix="nrgp")
	# Phase N2: register roles + the guards' gate-workspace shortcuts
	_apply_report_roles(NRGP_REPORT_NAME, NRGP_REPORT_ROLES)
	for ws_title in ("G1 Security Gate", "G2 Gate Operations"):
		_add_workspace_shortcut(ws_title, NRGP_SHORTCUT_LABEL, NRGP_DOCTYPE,
			color="Red", id_prefix="nrgp")


def _create_nrgp_settings_field():
	try:
		create_custom_fields({
			"TS Settings": [
				{
					"fieldname": "ts_nrgp_enabled",
					"fieldtype": "Check",
					"label": "Enable NRGP (Non-Returnable Gate Pass)",
					"default": "0",
					"insert_after": "ts_rgp_out_warehouse",
					"description": (
						"Master switch for the NRGP feature. While OFF (default), no new "
						"Non-Returnable Gate Pass can be created; existing passes keep their "
						"full lifecycle (approve / issue / endorse / cancel) so open passes "
						"can always be closed out. Separate from Enable RGP by design — the "
						"RGP flag also arms MR purpose routing; this one does not."
					),
				},
			]
		}, update=True)
	except Exception:
		frappe.log_error(title="NRGP Setup: settings field failed",
			message=frappe.get_traceback())
		frappe.clear_messages()
