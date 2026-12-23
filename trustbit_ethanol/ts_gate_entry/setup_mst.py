"""MST report: per-server setup, run by hand with bench execute (never from after_migrate).

  bench --site <site> execute trustbit_ethanol.ts_gate_entry.setup_mst.create_role   # before the first migrate
  bench --site <site> execute trustbit_ethanol.ts_gate_entry.setup_mst.report_roles  # once the report exists
  bench --site <site> execute trustbit_ethanol.ts_gate_entry.setup_mst.count_reach   # how many users get in

Masters (departments, cost heads) and department User Permissions are loaded as data, not here.
"""

import frappe

ROLE = "TS MST User"
REPORT = "TS MST Report"
REPORT_ROLES = ("System Manager", "Accounts Manager", "Accounts User", ROLE, "CEO", "MD")


def create_role():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
		frappe.db.commit()
	print(f"{ROLE}: present")


def report_roles():
	"""Report roles do not sync on migrate (L281): add them through the ORM, only roles this server has."""
	if not frappe.db.exists("Report", REPORT):
		print(f"{REPORT}: not installed yet")
		return
	rep = frappe.get_doc("Report", REPORT)
	have = {r.role for r in rep.roles}
	for role in REPORT_ROLES:
		if role not in have and frappe.db.exists("Role", role):
			rep.append("roles", {"role": role})
	rep.save(ignore_permissions=True)
	frappe.db.commit()
	print("report roles:", sorted(r.role for r in rep.roles))


def count_reach():
	"""Counts only (no names): enabled holders of an MST role, and how many can read / report forms (L442)."""
	users = set(frappe.get_all("Has Role", filters={"role": ("in", REPORT_ROLES), "parenttype": "User"}, pluck="parent"))
	n = {"users": 0, "form_read": 0, "form_report": 0, "sheet_write": 0}
	for u in users - {"Administrator", "Guest"}:
		if not frappe.db.get_value("User", u, "enabled"):
			continue
		n["users"] += 1
		n["form_read"] += int(bool(frappe.has_permission("TS MST Form", "read", user=u)))
		n["form_report"] += int(bool(frappe.has_permission("TS MST Form", "report", user=u)))
		n["sheet_write"] += int(bool(frappe.has_permission("TS MST Sheet", "write", user=u)))
	print(n)
