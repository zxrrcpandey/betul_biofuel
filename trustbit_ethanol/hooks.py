app_name = "trustbit_ethanol"
app_title = "Trustbit Ethanol Custom App"
app_publisher = "Trustbit Software"
app_description = "Custom ERPNext app for Betul Bio Fuel Pvt Ltd - Ethanol Division"
app_email = "info@trustbit.com"
app_license = "mit"

# required_apps = []

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = "/assets/trustbit_ethanol/css/ts_theme.css?v=3"
# v2 = login announcement banner styles (?v bump mandatory — bare /assets are
# served max-age=31536000, so without the URL change the edit ships invisibly, L318/319)
web_include_css = "/assets/trustbit_ethanol/css/ts_login.css?v=2"
# Website/portal pages only (base.html). ts_login_banner.js no-ops unless the
# login form is present; it never reaches /app (desk) or /exec (standalone PWA).
web_include_js = ["/assets/trustbit_ethanol/js/ts_login_banner.js?v=1"]
app_include_js = [
	"/assets/trustbit_ethanol/js/po_payment_amount_gst.js?v=5",
	"/assets/trustbit_ethanol/js/ts_executive_override.js",
	"/assets/trustbit_ethanol/js/ts_approval_ux.js?v=3",
	"/assets/trustbit_ethanol/js/ts_my_approvals.js?v=2",
	"/assets/trustbit_ethanol/js/ts_cc_filter.js",
	# v3 = v2.28.5 cold-load fix exports (?v bump mandatory — bare /assets are
	# browser-pinned for 1y; without the URL change the fix ships invisibly, L318/319)
	"/assets/trustbit_ethanol/js/po_list.js?v=4",
	"/assets/trustbit_ethanol/js/mr_list.js?v=4",
	"/assets/trustbit_ethanol/js/ts_post_dated_entry_request_list.js",
	"/assets/trustbit_ethanol/js/ts_budget_proposal_list.js",
	"/assets/trustbit_ethanol/js/ts_post_dated.js",
	"/assets/trustbit_ethanol/js/item_list.js",
	"/assets/trustbit_ethanol/js/ts_connections.js",
	# v2 = v2.85.7 version tag in the top bar, v4 = v2.85.8 its popup + colour (?v bump mandatory, L318/319)
	"/assets/trustbit_ethanol/js/ts_version_badge.js?v=4",
	"/assets/trustbit_ethanol/js/vehicle_origin_autocomplete.js",
	# v2.24.0 — Notification Center: navbar icon beside the native bell (fail-soft)
	"/assets/trustbit_ethanol/js/ts_navbar_notification.js?v=3",
	# v2.75.3 — spinner + seconds count while any query report loads (fail-soft)
	"/assets/trustbit_ethanol/js/ts_report_loading.js?v=1",
]

# Module-workspace mapping for correct breadcrumbs
module_app_map = {
	"TS Gate Entry": "trustbit_ethanol",
	"TS Return Item Tracker": "trustbit_ethanol",
}

# Fixtures for roles and custom fields
fixtures = [
	{
		"doctype": "Role",
		"filters": [["name", "in", [
			"G1 Security",
			"G2 Gate Operator",
			"Weighbridge Operator",
			"Stores User",
			"Quality Inspector",
			"IT Head",
			"Department Head",
			"General Manager",
			"CEO",
			"MD",
			"Purchase Manager",
			"Grain Purchase Manager",
			"AVP",
			"Admin Reception",
			"Return Item Controller",
			"Return Item Custodian"
		]]]
	},
	{
		"doctype": "Print Format",
		"filters": [["name", "in", [
			"TS Token Print",
			"TS Token Slip",
			"TS Gate Pass",
			"TS Gate Entry Detailed",
			"TS Gate Entry Slip"
		]]]
	},
	{
		"doctype": "Custom Field",
		"filters": [["name", "in", [
			"Purchase Receipt-ts_token",
			"Purchase Receipt-ts_gate_entry",
			"Company-company_code",
			"Company-company_num_code",
			"Item Group-category_code",
			"Item Group-category_num_code",
			"Brand-brand_code",
			"Purchase Order-ts_approval_section",
			"Purchase Order-ts_approval_status",
			"Purchase Order-ts_current_level",
			"Purchase Order-ts_required_level",
			"Purchase Order-ts_approval_col1",
			"Purchase Order-ts_approved_by",
			"Purchase Order-ts_approved_date",
			"Purchase Order-ts_revision_count",
			"Purchase Order-ts_last_action",
			"Purchase Order-ts_submitted_by",
			"Purchase Order-ts_revision_section",
			"Purchase Order-ts_revision_reason",
			"Purchase Order-ts_revised_by",
			"Purchase Order-ts_revision_col1",
			"Purchase Order-ts_resubmit_mode",
			"Purchase Order-ts_approval_log_section",
			"Purchase Order-ts_approval_log",
			"Purchase Order-ts_amount_at_submission",
			"Purchase Order-ts_last_sla_alert",
			"Purchase Order-ts_purchase_category",
			"Purchase Order-ts_approval_rule",
			"Purchase Order-ts_current_step",
			"Purchase Order-ts_total_steps",
			"Purchase Order-ts_self_skip_impossible",
			"Purchase Order-ts_can_send_to_md",
			"Purchase Order-ts_budget_overridden",
			"Purchase Order-ts_budget_override_log_section",
			"Purchase Order-ts_budget_override_log",
			"Purchase Order-ts_po_hold_section",
			"Purchase Order-ts_po_on_hold",
			"Purchase Order-ts_po_hold_reason",
			"Purchase Order-ts_po_held_by",
			"Material Request-cost_center",
			"Material Request-ts_mr_section",
			"Material Request-ts_mr_status",
			"Material Request-ts_mr_col1",
			"Material Request-ts_mr_approved_by",
			"Material Request-ts_mr_approved_date",
			"Material Request-ts_mr_revision_section",
			"Material Request-ts_mr_revision_reason",
			"Material Request-ts_mr_log_section",
			"Material Request-ts_mr_log",
			"Material Request-ts_mr_route",
			"Material Request-ts_mr_approval_route",
			"Material Request-ts_mr_current_step",
			"Material Request-ts_mr_total_steps",
			"Material Request-ts_mr_self_skip_impossible",
			"Material Request-ts_mr_submitted_by",
			"Material Request-ts_mr_hold_section",
			"Material Request-ts_mr_hold_reason",
			"Material Request-ts_mr_held_by",
			"Material Request-ts_mr_held_at_step"
		]]]
	}
]

# Override standard DocType dashboards to show TS connections
override_doctype_dashboards = {
	"Purchase Order": "trustbit_ethanol.ts_gate_entry.dashboard_overrides.get_data_for_purchase_order",
	"Request for Quotation": "trustbit_ethanol.ts_gate_entry.dashboard_overrides.get_data_for_request_for_quotation"
}

# v2.9.14.4 — Patch ERPNext PurchaseInvoice to allow update_stock=1 on Returns
# (validate_purchase_receipt_if_update_stock honors is_return; status_updater already supports the combo)
override_doctype_class = {
	"Purchase Invoice": "trustbit_ethanol.ts_gate_entry.ts_pi_override.TSPurchaseInvoice"
}

# v2.28.5 — list-view JS that MUST run AFTER ERPNext's own *_list.js.
# erpnext/buying/doctype/purchase_order/purchase_order_list.js does a WHOLE-OBJECT
# assignment (`frappe.listview_settings["Purchase Order"] = {...}`) at init_doctype,
# which silently wipes anything the desk bundle (app_include_js, e.g. po_list.js)
# set at boot. doctype_list_js is appended to __list_js AFTER the core file
# (frappe/desk/form/meta.py:103 then :115), so settings applied here survive —
# and land before the list's first data fetch, which add_fields depends on.
doctype_list_js = {
	"Purchase Order": "public/js/po_list_hold.js",
	# v2.28.5 — cold-load fix chain for the MR list (erpnext's
	# material_request_list.js whole-object-assigns exactly like the PO one)
	"Material Request": "public/js/mr_list_hooks.js",
}

# Inject JS into standard DocTypes for approval buttons
doctype_js = {
	"Purchase Order": "public/js/po_approval.js",
	# v2.47.0 — LIST form, mr_approval.js FIRST (L298: string re-assignment
	# would overwrite; concat order = order in the embedded __js)
	"Material Request": ["public/js/mr_approval.js", "public/js/rgp_mr_button.js"],
	"Purchase Receipt": "public/js/pr_pi_columns.js",
	"Purchase Invoice": "public/js/pr_pi_columns.js",
	# v2.16.5 — header Cost Center / Project cascade to item rows
	"Stock Entry": "public/js/stock_entry_header_dims.js",
	# Token Journey button on the TS Token form (ts_token.js itself is not changed)
	"TS Token": "public/js/ts_token_journey.js",
}


# v2.31.0 — BBPL Approvals executive PWA: ONLY the SPA's own routes rewrite to
# the www/exec shell (Vue router takes over client-side). Deliberately NOT a
# /exec/<path> catch-all — that would swallow the raw-served service worker
# (www/exec/sw.min.js) and manifest (www/exec/manifest.webmanifest), which
# must resolve as plain www files so the SW keeps its /exec/ scope.
website_route_rules = [
	{"from_route": "/exec/login", "to_route": "exec"},
	{"from_route": "/exec/overview", "to_route": "exec"},
	{"from_route": "/exec/dashboard", "to_route": "exec"},
	{"from_route": "/exec/usage", "to_route": "exec"},
	{"from_route": "/exec/history", "to_route": "exec"},
	{"from_route": "/exec/settings", "to_route": "exec"},
	{"from_route": "/exec/d/<path:app_path>", "to_route": "exec"},
]

# Force password change on login (set by IT Head via User Management page)
# v2.31.0 — str→list; check_force_password_change MUST stay FIRST (its
# redirect_to contract is what the login flow branches on), the exec sign-in
# bell runs after and is entirely fail-soft.
on_session_creation = [
	"trustbit_ethanol.ts_gate_entry.ts_user_management.check_force_password_change",
	"trustbit_ethanol.ts_gate_entry.ts_exec_login_alert.on_session_creation_login_alert",
	"trustbit_ethanol.ts_gate_entry.ts_session_extend.stamp_exec_session_expiry",
]

# v2.50.0 — CEO/MD 7-day idle sessions (exec session extension). Re-issues the
# sid cookie with a longer max_age; after_request hooks run BEFORE
# process_response()/flush_cookies (frappe/app.py:152 vs :158) so this write
# wins. append_hook EXTENDS frappe's own after_request list, never replaces
# it. Entirely fail-soft and inert unless site_config carries
# ts_exec_session_days >= 1.
after_request = [
	"trustbit_ethanol.ts_gate_entry.ts_session_extend.extend_exec_session_cookie",
]

# Frappe lets a reader rename any record (validate_rename=false); same fix as upstream 79ae1a50a1.
# Remove with rename_guard.py after a Frappe upgrade past that commit.
before_request = ["trustbit_ethanol.rename_guard.apply"]
# The same guards in background jobs (a queued PDF of one child row used Frappe's own single-row check).
before_job = ["trustbit_ethanol.rename_guard.apply"]

# Doc Events — PO lifecycle hooks for approval state management
doc_events = {
	# v2.42.0 — supplier-PORTAL quotes bypass the RFQ->SQ mapper (create_rfq_items
	# hand-copies an 11-field allowlist), so fill the dimensions from the MR there.
	# No-op on the normal mapper path.
	"Supplier Quotation": {
		"before_validate": "trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.sq_inherit_mr_dimensions",
	},
	# v2.42.0 — the MR carries its project in the header field ts_project, which the
	# ERPNext mapper cannot see (it reads the native item-level `project`), so the
	# project never reached the RFQ. Fill it here; cost_center already same-name copies.
	"Request for Quotation": {
		"before_validate": "trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.rfq_inherit_mr_dimensions",
	},
	"Purchase Order": {
		# v2.42.0 — Supplier Quotation has no ts_project field, so the
		# MR->RFQ->SQ->PO route arrives with native `project` set but ts_project
		# (the visible field; native is hidden by Property Setter) EMPTY. Mirror it.
		# MUST stay before_validate so po_before_save's own mirror then no-ops.
		"before_validate": "trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.po_inherit_project",
		# v2.10.0 — list-form (Lesson 247): cancel cascade now also drops any Pending budget-override doc.
		"on_cancel": [
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.po_on_cancel",
			"trustbit_ethanol.ts_gate_entry.ts_budget_override.cancel_linked_override_on_source_cancel",
		],
		"before_insert": "trustbit_ethanol.ts_gate_entry.ts_po_approval.po_on_amend",
		"before_save": [
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.po_before_save",
			# Maize confidentiality: auto-set + tamper-guard ts_confidential (append AFTER approval handler)
			"trustbit_ethanol.ts_gate_entry.ts_confidential_po.set_confidential_flag",
		],
		# v2.28 Executive Hold — a held PO cannot be docstatus-submitted (REST doc.submit bypass)
		"before_submit": "trustbit_ethanol.ts_gate_entry.ts_po_approval.po_before_submit_block_hold",
		"on_update": "trustbit_ethanol.ts_gate_entry.ts_po_approval.po_on_update",
	},
	"Material Request": {
		"autoname": "trustbit_ethanol.ts_gate_entry.ts_mr_naming.mr_autoname",
		# v2.29.6 — MR naming happens via the "autoname" doc_event ONLY. Never add a
		# before_insert naming fallback: v15 runs before_insert BEFORE set_new_name,
		# which nulls doc.name and fires autoname anyway — a fallback here burns one
		# extra serial per MR (the 8 Apr–1 Aug 2026 series-jumping bug).
		"before_insert": [
			# v2.9.12 Sprint 1 — reset ts_mr_status + tracking fields on amend (parallel to po_on_amend)
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.mr_on_amend",
		],
		# v2.10.0.4 — clear hidden from_warehouse on non-Transfer MR types so
		# ERPNext's validate_from_warehouse() doesn't block save when row's
		# invisible from_warehouse collides with warehouse (amend carry-over).
		"before_validate": "trustbit_ethanol.ts_gate_entry.ts_mr_warehouse_guard.mr_clear_invisible_from_warehouse",
		"before_save": [
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.mr_before_save",
			# Maize confidentiality: auto-set + tamper-guard ts_confidential on MR
			"trustbit_ethanol.ts_gate_entry.ts_confidential_po.set_confidential_flag",
		],
		# v2.9.17.9 — server-side guard blocking direct submit bypass (Stock User loophole)
		"before_submit": "trustbit_ethanol.ts_gate_entry.ts_po_approval.mr_before_submit_block_direct",
		"on_update": "trustbit_ethanol.ts_gate_entry.ts_po_approval.mr_on_update",
		# v2.9.9.9 — clean up orphan draft Stock Entries when a Stores-flow MR is cancelled
		# v2.10.0 — list-form (Lesson 247): also drops any Pending budget-override doc.
		"on_cancel": [
			"trustbit_ethanol.ts_gate_entry.ts_mr_transfer.cleanup_draft_se_on_mr_cancel",
			"trustbit_ethanol.ts_gate_entry.ts_budget_override.cancel_linked_override_on_source_cancel",
			# v2.20.x Phase D — a cancelled Multiple-flow auto-MR rejects its production run
			"trustbit_ethanol.ts_gate_entry.ts_production_multi.production_multi_on_mr_cancel",
		],
		# v2.9.14.5 — refresh items.actual_qty from live Bin on form open (in-memory only, safe on docstatus=1)
		"onload": "trustbit_ethanol.ts_gate_entry.ts_mr_available_refresh.refresh_actual_qty_onload",
	},
	"Purchase Receipt": {
		"before_validate": [
			"trustbit_ethanol.ts_gate_entry.ts_use_location_propagation.purchase_receipt_backfill",
			"trustbit_ethanol.ts_gate_entry.ts_vehicle_origin_propagation.pr_backfill_vehicle",
			# v2.28 Executive Hold — no GRN against a held PO
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.block_docs_against_held_po",
			# Grain: quality check needed, then accepted + Non Accepted rows (TS Settings switch, off by default)
			"trustbit_ethanol.ts_gate_entry.ts_grain_quality_grn.split_receipt",
		],
		"validate": [
			"trustbit_ethanol.ts_gate_entry.ts_pr_bill_check.validate_unique_supplier_bill",
			"trustbit_ethanol.ts_gate_entry.ts_pr_bill_check.check_grn_token",
		],
		"before_submit": "trustbit_ethanol.ts_gate_entry.ts_pr_bill_check.require_supplier_bill_on_submit",
		"before_save": [
			"trustbit_ethanol.ts_gate_entry.stores_receiving_api.pr_before_save_audit_guard",
			# Maize confidentiality: propagate ts_confidential from any linked confidential PO
			"trustbit_ethanol.ts_gate_entry.ts_confidential_po.propagate_confidential_to_child",
		],
		"on_submit": "trustbit_ethanol.ts_gate_entry.stores_receiving_api.pr_on_submit_update_token",
		"on_cancel": "trustbit_ethanol.ts_gate_entry.stores_receiving_api.pr_on_cancel_clear_token",
		# on_trash runs before Frappe's link check, so a draft PR the token points to can be deleted
		"on_trash": "trustbit_ethanol.ts_gate_entry.stores_receiving_api.pr_after_delete_clear_token",
	},
	"Purchase Invoice": {
		"before_validate": [
			"trustbit_ethanol.ts_gate_entry.ts_use_location_propagation.purchase_invoice_backfill",
			# v2.28 Executive Hold — no PI (direct or from-PR) against a held PO
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.block_docs_against_held_po",
		],
		"validate": [
			"trustbit_ethanol.ts_gate_entry.ts_pi_qc_gate.validate_pi_qc_approved",
			"trustbit_ethanol.ts_gate_entry.ts_pi_qc_gate.validate_pi_ds_required",
			"trustbit_ethanol.ts_gate_entry.setup_pi_po_ref.populate_ts_po_reference",
			"trustbit_ethanol.ts_gate_entry.ts_vehicle_origin_propagation.propagate_to_pi",
		],
		"before_save": [
			"trustbit_ethanol.ts_gate_entry.ts_pi_qc_gate._block_pi_qc_override_tampering",
			# Maize confidentiality: propagate ts_confidential from any linked confidential PO
			"trustbit_ethanol.ts_gate_entry.ts_confidential_po.propagate_confidential_to_child",
		],
		"before_submit": "trustbit_ethanol.ts_gate_entry.ts_pi_supplier_invoice_validator.validate_supplier_invoice_match",
		"on_submit": "trustbit_ethanol.ts_gate_entry.ts_pi_supplier_invoice_validator.copy_bill_to_receipts",
		"on_cancel": "trustbit_ethanol.ts_gate_entry.ts_pi_supplier_invoice_validator.clear_copied_bill",
	},
	"Item": {
		"validate": "trustbit_ethanol.ts_gate_entry.ts_pr_bill_check.guard_no_bill_tick",
	},
	"TS Gate Entry": {
		"on_update": "trustbit_ethanol.ts_gate_entry.ts_vehicle_origin_propagation.propagate_to_token",
	},
	"TS Quality Inspection": {
		"on_submit": "trustbit_ethanol.ts_gate_entry.ts_qc_auto_reject.on_qi_submitted",
	},
	"Stock Entry": {
		# v2.16.5 — header Cost Center / Project cascade (fill-blank) to item rows
		"before_validate": "trustbit_ethanol.ts_gate_entry.ts_se_header_dimensions.cascade_se_header_dimensions",
		"before_save": "trustbit_ethanol.ts_gate_entry.ts_stock_issue_warning.warn_rejected_stock_in_warehouse",
		# v2.16.5 — Material Issue requires Define Use Location / Item Remark / Cost Center on every row (at submit)
		"before_submit": "trustbit_ethanol.ts_gate_entry.ts_stock_issue_warning.require_issue_fields_on_submit",
		# v2.9.9 — revert linked Material Transfer MR back to Pending Stores Manager when SE is cancelled
		# v2.15.0 — also flip a TS Production Entry to Cancelled when its Manufacture SE is cancelled
		#           (both handlers early-return on non-matching purposes — mutually exclusive in effect)
		"on_cancel": [
			"trustbit_ethanol.ts_gate_entry.ts_mr_transfer.revert_on_stock_entry_cancel",
			"trustbit_ethanol.ts_gate_entry.ts_production_api.production_on_stock_entry_cancel",
		],
		# v2.20.x Phase D — the tagged Multiple-flow MR's transfer SE advances the run
		# to Awaiting Distribution (early-returns on non-Material-Transfer purposes)
		"on_submit": "trustbit_ethanol.ts_gate_entry.ts_production_multi.production_multi_on_stock_entry_submit",
	},
	"User": {
		"on_update": "trustbit_ethanol.ts_gate_entry.ts_user_management.on_user_update",
	},
	# v2.28 Executive Hold — no payment against a held PO (core has no On-Hold check on PE)
	"Payment Entry": {
		"validate": [
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.block_docs_against_held_po",
			"trustbit_ethanol.ts_gate_entry.ts_grain_quality_grn.warn_open_debit_note",
		],
	},
	# v2.32.0 — Executive PWA lock-screen alerts. Hooking the bell row itself
	# means EVERY existing producer (approval hub, escalations, budget,
	# post-dated) can reach a phone without any producer being modified.
	# The handler is fail-soft by contract: after_insert runs inside the
	# transaction that created the notification, so a push problem must never
	# break the PO/MR save that triggered it.
	"Notification Log": {
		"after_insert": "trustbit_ethanol.ts_gate_entry.ts_push_notify.on_notification_log_insert",
	},
}

# Maize PO confidentiality — row-level visibility (hide confidential docs from non-allowed users)
permission_query_conditions = {
	"Purchase Order": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.get_pqc_purchase_order",
	"Purchase Receipt": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.get_pqc_purchase_receipt",
	"Purchase Invoice": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.get_pqc_purchase_invoice",
	"Material Request": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.get_pqc_material_request",
	# Child rows of those four follow their parent's rule in list queries (ts_confidential_children.py).
	# A new child table on one of the four must be added here; test_confidential_children.py checks it.
	**{child: "trustbit_ethanol.ts_gate_entry.ts_confidential_children.rows" for child in (
		"Purchase Order Item", "Purchase Receipt Item", "Purchase Invoice Item", "Material Request Item",
		"Purchase Taxes and Charges", "Payment Schedule", "Pricing Rule Detail", "Advance Tax",
		"Purchase Invoice Advance", "Purchase Order Item Supplied", "Purchase Receipt Item Supplied",
		"Tax Withheld Vouchers", "TS Approval Log", "TS Budget Override Log", "TS PO Deduction Override",
	)},
	# Restrict the User LIST to the caller's own record. Frappe's own condition
	# only hides Administrator/Guest, so every desk user could list the whole
	# staff roster. System Manager keeps the full view; IT Head deliberately does
	# NOT (they administer accounts through the User Management page, which reads
	# via frappe.get_all and is unaffected). The link-field / Assign-To search
	# path is exempted inside the function so user pickers keep working.
	"User": "trustbit_ethanol.ts_gate_entry.ts_user_management.user_list_query_conditions",
}

has_permission = {
	"Purchase Order": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.has_permission_purchase_order",
	"Purchase Receipt": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.has_permission_purchase_receipt",
	"Purchase Invoice": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.has_permission_purchase_invoice",
	"Material Request": "trustbit_ethanol.ts_gate_entry.ts_confidential_po.has_permission_material_request",
}

# v2.29.0 — Notification Read Accountability Trail: the stock desk bell calls
# these CORE dotted paths (frappe.call → POST); the wrappers stamp ts_read_at/
# ts_read_via (fail-soft, self-scoped) then delegate to core unchanged. Also
# tightens both to POST-only + adds the ownership check core lacks (L175/L224).
override_whitelisted_methods = {
	# Confidential PO/PR/PI/MR: keep hidden rows out of link search, named queries and global search (ts_confidential_search.py)
	"frappe.desk.search.search_widget": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.search_widget",
	"frappe.desk.search.search_link": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.search_link",
	"frappe.utils.global_search.search": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.global_search",
	# ...the other whitelisted paths that import the same core functions
	"frappe.tests.test_search.search_widget": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.search_widget",
	"frappe.tests.test_search.search_link": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.search_link",
	"erpnext.templates.pages.search_help.search": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.global_search",
	# ...and ERPNext queries that can name a confidential document or its rows when called directly
	"erpnext.controllers.queries.get_filtered_child_rows": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.get_filtered_child_rows",
	"erpnext.controllers.queries.get_purchase_receipts": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.get_purchase_receipts",
	"erpnext.controllers.queries.get_purchase_invoices": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.get_purchase_invoices",
	"erpnext.controllers.queries.get_payment_terms_for_references": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.get_payment_terms_for_references",
	"erpnext.stock.doctype.quality_inspection.quality_inspection.item_query": "trustbit_ethanol.ts_gate_entry.ts_confidential_search.qi_item_query",
	# ERPNext calls that answered any login: every receipt line, and ledger / party balances
	"erpnext.assets.doctype.asset_capitalization.asset_capitalization.get_items_tagged_to_wip_composite_asset":
		"trustbit_ethanol.ts_gate_entry.ts_confidential_children.wip_asset_items",
	"erpnext.accounts.utils.get_balance_on": "trustbit_ethanol.chart_guard.balance_on",
	"frappe.desk.doctype.notification_log.notification_log.mark_as_read":
		"trustbit_ethanol.ts_gate_entry.ts_notification_trail.mark_as_read",
	"frappe.desk.doctype.notification_log.notification_log.mark_all_as_read":
		"trustbit_ethanol.ts_gate_entry.ts_notification_trail.mark_all_as_read",
	# v2.42.0 — fill the MR dimensions into the mapper's RETURN value so the NEW
	# unsaved form already shows Cost Center + Project. The before_validate hooks
	# stay as the safety net for REST / supplier-portal / hand-linked rows.
	# Both wrappers delegate to core unchanged and persist nothing.
	"erpnext.stock.doctype.material_request.material_request.make_request_for_quotation":
		"trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.make_request_for_quotation",
	"erpnext.buying.doctype.request_for_quotation.request_for_quotation.make_supplier_quotation_from_rfq":
		"trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.make_supplier_quotation_from_rfq",
	"erpnext.buying.doctype.supplier_quotation.supplier_quotation.make_purchase_order":
		"trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.make_purchase_order",
}

# Setup custom fields on Purchase Receipt, Purchase Order, Material Request, Company, Item Group, Brand
after_migrate = [
	"trustbit_ethanol.ts_gate_entry.setup.create_custom_fields",
	"trustbit_ethanol.ts_gate_entry.ts_se_header_dimensions.seed_se_header_dimension_fields",
	"trustbit_ethanol.ts_gate_entry.setup.seed_gate_pass_destinations",
	"trustbit_ethanol.ts_gate_entry.setup.seed_visiting_companies",
	"trustbit_ethanol.ts_gate_entry.setup.migrate_store1_route",
	"trustbit_ethanol.ts_gate_entry.setup.seed_cc_approval_configs",
	"trustbit_ethanol.ts_gate_entry.setup.seed_number_cards",
	"trustbit_ethanol.ts_gate_entry.setup.seed_purchase_categories",
	"trustbit_ethanol.ts_gate_entry.setup.seed_po_approval_rules",
	"trustbit_ethanol.ts_gate_entry.setup.seed_mr_approval_routes",
	"trustbit_ethanol.ts_gate_entry.setup.seed_ts_settings",
	"trustbit_ethanol.ts_gate_entry.setup.seed_locations",
	"trustbit_ethanol.ts_gate_entry.setup.seed_cc_codes",
	"trustbit_ethanol.ts_gate_entry.setup.seed_list_view_settings",
	"trustbit_ethanol.ts_gate_entry.setup.seed_custom_docperm",
	"trustbit_ethanol.ts_gate_entry.setup.seed_property_setters",
	"trustbit_ethanol.ts_gate_entry.setup.seed_fiscal_years",
	"trustbit_ethanol.ts_gate_entry.setup.seed_monthly_distributions",
	"trustbit_ethanol.ts_gate_entry.setup.seed_brands",
	"trustbit_ethanol.ts_gate_entry.setup.seed_global_defaults",
	"trustbit_ethanol.ts_gate_entry.setup.patch_wkhtmltopdf_whitelist",
	"trustbit_ethanol.ts_gate_entry.setup.seed_navbar_website_settings",
	"trustbit_ethanol.ts_gate_entry.setup.seed_over_receipt_allowance",
	"trustbit_ethanol.ts_gate_entry.doctype.ts_cc_approval_config.ts_cc_approval_config.cleanup_unrestricted_user_permissions",
	"trustbit_ethanol.ts_gate_entry.doctype.ts_cc_approval_config.ts_cc_approval_config.backfill_creator_user_permissions",
	"trustbit_ethanol.ts_gate_entry.setup_rst.seed_rst_custom_fields",
	"trustbit_ethanol.ts_gate_entry.setup_two_pass_gates.seed_two_pass_gate_fields",
	"trustbit_ethanol.ts_gate_entry.setup_two_pass_gates.patch_number_card_exited_filters",
	"trustbit_ethanol.ts_gate_entry.setup_admin_cancel_perms.seed_admin_cancel_perms",
	"trustbit_ethanol.ts_gate_entry.setup_apb_perms.seed_apb_auditor_pr_read",
	"trustbit_ethanol.ts_gate_entry.setup_pi_lr_fields.seed_pi_lr_fields",
	"trustbit_ethanol.ts_gate_entry.setup_msme_fields.seed_msme_fields",
	"trustbit_ethanol.ts_gate_entry.setup_pi_po_ref.seed_pi_po_ref_field",
	"trustbit_ethanol.ts_gate_entry.setup_po_stats_tab.seed_po_stats_tab",
	"trustbit_ethanol.ts_gate_entry.setup_cc_standard_filter.seed_cc_standard_filter",
	"trustbit_ethanol.ts_gate_entry.setup_pr_wb_audit.seed_pr_wb_audit_fields",
	"trustbit_ethanol.ts_gate_entry.setup_my_approvals.seed_my_approvals",
	"trustbit_ethanol.ts_gate_entry.setup_bank_ifsc.seed_bank_ifsc",
	# v2.9.0 Phase 3 Day 3 — PO Deduction Terms Custom Fields + Grain Manager role
	"trustbit_ethanol.ts_gate_entry.setup_po_deduction_terms.seed_po_deduction_terms",
	# v2.9.0 Phase 4 Day 4 — PI Custom Fields for DS propagation
	"trustbit_ethanol.ts_gate_entry.setup_pi_ds_fields.seed_pi_ds_fields",
	# v2.9.0 Day 6 — QC Yearly Dashboard workspace reload (Lesson 173)
	"trustbit_ethanol.ts_gate_entry.setup_qc_dashboard.reload_quality_lab_workspace",
	# v2.9.11 — shared Connections panel Custom Fields (PO/MR/PR/PI)
	"trustbit_ethanol.ts_gate_entry.setup_connections_panel.seed_connections_panel",
	# v2.9.11.2 — BBPL Letter Head default (creates on demo, no-op on prod)
	"trustbit_ethanol.ts_gate_entry.setup_default_letter_head.seed_default_letter_head",
	# v2.9.12 Sprint 2 — Health Check kill-switch field on TS Settings
	"trustbit_ethanol.ts_gate_entry.setup_health_check.seed_health_check",
	# v2.11.0 — Token Cascade Delete System (Super Admin role + post-install setup)
	"trustbit_ethanol.ts_gate_entry.setup_super_admin_role.seed_super_admin_role",
	"trustbit_ethanol.ts_gate_entry.setup_cascade_delete.seed_cascade_delete",
	# v2.16.4 — read-only Vehicle Number Custom Field on Purchase Receipt (after vehicle_origin)
	"trustbit_ethanol.ts_gate_entry.ts_vehicle_origin_propagation.seed_pr_vehicle_number_field",
	# v2.17.3 — Stock Reconciliation: lock create/submit to IT Head only (Stock Manager -> read-only)
	"trustbit_ethanol.ts_gate_entry.ts_stock_recon_perms.seed_stock_recon_permissions",
	# v2.18.x — WhatsApp Integration Phase 1a: TS Settings + User Custom Fields + template-map rows (ships inert behind ts_whatsapp_enabled)
	"trustbit_ethanol.ts_gate_entry.setup_whatsapp.seed_whatsapp_settings_fields",
	"trustbit_ethanol.ts_gate_entry.ts_whatsapp_recipients.seed_whatsapp_user_fields",
	# v2.19.0 — OMC Supply Tracker (Dashboard #1): Customer.ts_omc tag + TS Settings fields + OMC list seed
	"trustbit_ethanol.ts_gate_entry.setup_omc_tracker.after_migrate_omc_tracker",
	# v2.19.0 — Production Logging (Dashboard #2): status enum + Stores-Manager DocPerm + page roles + settings fields
	"trustbit_ethanol.ts_gate_entry.ts_production_seed.after_migrate_production_logging",
	# v2.19.0 — TS Production + OMC Supply workspaces + KPI number cards (idempotent, create-if-missing)
	"trustbit_ethanol.ts_gate_entry.setup_dashboard_workspaces.seed_dashboard_workspaces",
	# v2.19.x — Production Cascade Delete tool: kill-switch + config fields + page roles (ships INERT)
	"trustbit_ethanol.ts_gate_entry.setup_production_cascade.seed_production_cascade",
	# GST Breakdown summary field on Purchase Order (display-only; CGST/SGST/IGST + Total)
	"trustbit_ethanol.ts_gate_entry.setup.seed_gst_breakdown_field",
	# Quality Reports access policy — restrict TS Quality Inspection to AVP/CEO/MD/Purchase(x4)/Accounts + creators; revoke G1/G2/WB/Quality Manager (admin roles preserved)
	"trustbit_ethanol.ts_gate_entry.ts_quality_inspection_perms.seed_quality_inspection_permissions",
	# Maize PO confidentiality — ts_confidential Check field on PO/PR/PI/MR
	"trustbit_ethanol.ts_gate_entry.setup_confidential_po.seed_confidential_fields",
	# v2.24.0 — Notification Center: kill-switch Custom Field + BBPL Ethanol workspace shortcut
	"trustbit_ethanol.ts_gate_entry.notification_center_api.after_migrate_notification_center",
	# v2.29.0 — Notification Read Accountability Trail: 4 stamp fields on Notification Log
	# + TS Settings kill-switch (insert-only) + audit-report roles via ORM (L281/290)
	"trustbit_ethanol.ts_gate_entry.setup_notification_trail.after_migrate_notification_trail",
	# v2.31.0 — Executive PWA: 3 kill-switch Custom Fields on TS Settings (idempotent)
	"trustbit_ethanol.ts_gate_entry.setup_exec_pwa.after_migrate_exec_pwa",
	# v2.39.0 — Delivery Note "Transport Details" section (Sales dispatch + TPIA batch capture)
	"trustbit_ethanol.ts_gate_entry.setup_dn_transport.seed_dn_transport_fields",
	# v2.42.0 — RFQ Item cost_center: restores the MR -> RFQ -> SQ -> PO dimension chain
	"trustbit_ethanol.ts_gate_entry.setup_rfq_dimensions.seed_rfq_dimension_fields",
	# v2.43.1 — CEO/MD read-only access to the audit trail (Version / Activity Log / Comment / View Log / Access Log)
	"trustbit_ethanol.ts_gate_entry.setup_activity_trail_perms.seed_activity_trail_permissions",
	# Grain quality split: switch + warehouse on TS Settings, mark on Purchase Receipt Item
	"trustbit_ethanol.ts_gate_entry.ts_grain_quality_grn.seed_fields",
	# v2.46.0 — RGP Phase A1: ts_rgp_enabled kill switch + "RGP Service" purpose route (flag-gated routing, O-2)
	"trustbit_ethanol.ts_gate_entry.setup_rgp.setup_rgp",
	# v2.50.0 — NRGP Phase N1: ts_nrgp_enabled kill switch + Stores workspace shortcut
	"trustbit_ethanol.ts_gate_entry.setup_nrgp.setup_nrgp",
	# v2.51.0 — Gate Flow Explorer: page-role seeder (SM/Admin/IT Head/CEO/MD; L290 ORM re-assert)
	"trustbit_ethanol.ts_gate_entry.setup_gate_flow_explorer.seed_gate_flow_explorer",
]

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		"*/5 * * * *": [
			"trustbit_ethanol.ts_gate_entry.api.check_sla_breaches",
			"trustbit_ethanol.ts_gate_entry.ts_post_dated.expire_post_dated_requests",
			# v2.11.0 — cascade delete revert window expiry (observability)
			"trustbit_ethanol.ts_gate_entry.cascade_delete_api.scheduled_expire_revert_windows",
			# v2.19.x — production cascade delete revert window expiry (observability)
			"trustbit_ethanol.ts_gate_entry.production_cascade_api.scheduled_expire_production_revert_windows",
		],
		"0 3 * * *": [
			# v2.11.0 — nightly cascade orphan-trail + hash chain audit
			"trustbit_ethanol.ts_gate_entry.cascade_delete_api.scheduled_nightly_integrity_scan",
			# v2.19.x — nightly production cascade orphan + hash chain audit
			"trustbit_ethanol.ts_gate_entry.production_cascade_api.scheduled_nightly_production_integrity_scan",
		],
		"*/30 * * * *": [
			"trustbit_ethanol.ts_gate_entry.ts_po_approval.check_approval_sla",
			"trustbit_ethanol.ts_gate_entry.doctype.ts_material_inspection.ts_material_inspection.check_inspection_sla",
			"trustbit_ethanol.ts_return_item_tracker.ts_return_item_api.check_overdue_assignments",
			"trustbit_ethanol.ts_gate_entry.ts_qc_sla_scheduler.scan_overdue_qc_30min",
			# v2.18.x — WhatsApp Phase 1b: escalation reminders L1/L2/L3 (inert behind kill-switch)
			"trustbit_ethanol.ts_gate_entry.ts_whatsapp_reminders.run_whatsapp_escalations",
			# v2.21 P2 — dept Add-Production reminders (fail-closed on both kill switches; inert on prod)
			"trustbit_ethanol.ts_gate_entry.ts_production_reminders.run_department_production_reminders",
			# v2.24.0 — Notification Center: bell the current-step approvers of SLA-overdue PO/MRs (read-only wrapper; ts_po_approval untouched)
			"trustbit_ethanol.ts_gate_entry.ts_notification_coverage.emit_stuck_approval_bells",
			# v2.30.0 — grain pre-GRN exit release: bell Stores/IT Head once when a released truck's GRN is still owed after 6h (fail-soft, fire-once)
			"trustbit_ethanol.ts_gate_entry.ts_grain_defer.escalate_overdue_released_trucks",
			# v2.49.0 — RGP Phase C: keep is_overdue aligned with the calendar (both directions; SQL-only, fail-soft)
			"trustbit_ethanol.ts_gate_entry.ts_rgp_overdue.flip_overdue_flags",
		],
		"0 9 * * 1": [
			"trustbit_ethanol.ts_gate_entry.ts_qc_sla_scheduler.weekly_qc_email",
		],
		# v2.45.0 — grain PO-link daily digest at 09:00 site time (NOT the "daily"
		# bucket, which fires at midnight). Distinct from "0 9 * * 1" above (weekly).
		# ⚠ APPEND here, never re-declare the key — a duplicate "0 9 * * *" dict
		# key silently replaces this list (guardian, Phase C unlock).
		"0 9 * * *": [
			"trustbit_ethanol.ts_gate_entry.ts_grain_defer.remind_grain_awaiting_po_link",
			# v2.49.0 — RGP Phase C: overdue-pass daily digest + Sec 143 statutory alarms (bell-only, log-deduped, fail-soft)
			"trustbit_ethanol.ts_gate_entry.ts_rgp_overdue.remind_rgp_overdue",
			"trustbit_ethanol.ts_gate_entry.ts_rgp_overdue.scan_sec143_alarms",
		],
		# Token Journey weekly Excel, Saturday 09:00 site time; does nothing unless site_config ts_token_journey_weekly = 1
		"0 9 * * 6": [
			"trustbit_ethanol.ts_gate_entry.report.ts_token_journey.journey_excel.saturday_files",
		],
		# v2.29.0 — Notification Trail: monthly evidence archive (private CSV;
		# extends the audit trail beyond core clear_old_logs' 180-day deletion)
		"0 2 1 * *": [
			"trustbit_ethanol.ts_gate_entry.ts_notification_trail.monthly_audit_snapshot",
		],
		# v2.9.12 Sprint 2 — Health Check nightly digest (DISABLED until Sprint 3)
		# Will be uncommented and registered in Sprint 3 once email digest fn is implemented.
		# "0 6 * * *": [
		# 	"trustbit_ethanol.ts_gate_entry.health_check_validators.health_check_nightly_digest",
		# ],
	},
	# v2.32.0 — retire push subscriptions that keep failing or were minted under
	# a VAPID key we no longer use. New top-level bucket on purpose: the `cron`
	# block above is snapshot-frozen and must not be restructured.
	"daily": [
		"trustbit_ethanol.ts_gate_entry.ts_push_notify.prune_dead_subscriptions",
	],
	# v2.50.0 — keep CEO/MD session rows above the global 6h DB-resume/reaper
	# threshold, bounded by each session's own real activity (exec session
	# extension; inert without site_config ts_exec_session_days). New top-level
	# bucket on purpose: the `cron` block above is snapshot-frozen and must not
	# be restructured.
	"hourly": [
		"trustbit_ethanol.ts_gate_entry.ts_session_extend.touch_exec_sessions",
	],
}

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True
