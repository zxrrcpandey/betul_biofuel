"""Gate Flow Explorer (v2.51.0) — after_migrate seeder.

Page roles do NOT sync via bench migrate (L290): reload_doc/import leaves the
`roles` child table alone once the Page exists, and a later migrate can even
recreate the Page WITHOUT roles (L368 delete+reinsert mechanics). This seeder
re-asserts the role set on every migrate via ORM, filtered to roles that exist
on the target server (a missing role name is a silent no-op otherwise, L281).

Fail-soft: never aborts a migrate. Idempotent: saves only on drift.
"""

import frappe

PAGE_NAME = "gate-flow-explorer"
PAGE_ROLES = ("System Manager", "Administrator", "IT Head", "CEO", "MD")


def seed_gate_flow_explorer():
	try:
		_seed()
	except Exception:
		frappe.log_error(
			title="Gate Flow Explorer: role seeder failed",
			message=frappe.get_traceback(),
		)
		frappe.clear_messages()  # L276: a caught exception still leaks its message


def _seed():
	if not frappe.db.exists("Page", PAGE_NAME):
		# Page JSON not imported yet (first migrate ordering) — next migrate heals.
		return
	want = [r for r in PAGE_ROLES if frappe.db.exists("Role", r)]
	page = frappe.get_doc("Page", PAGE_NAME)
	have = [r.role for r in (page.roles or [])]
	if sorted(have) == sorted(want):
		return
	page.set("roles", [])
	for role in want:
		page.append("roles", {"role": role})
	page.flags.ignore_permissions = True
	page.save(ignore_permissions=True)
