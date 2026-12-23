// MST Sheet: budgets changed from the default show in orange; coordinators create the month's forms.
const MST_SHEET_API = "trustbit_ethanol.ts_gate_entry.doctype.ts_mst_sheet.ts_mst_sheet.";

function mst_budget_formatter(value, field, options, doc) {
		const shown = format_number(value || 0, null, 4);
		if (!doc || flt(doc.budget, 4) === flt(doc.default_budget, 4)) {
			return `<div style="text-align:right">${shown}</div>`;
		}
		const hint = __("Default: {0}", [format_number(doc.default_budget || 0, null, 4)]);
		return `<div style="text-align:right"><span title="${hint}" style="background:var(--bg-orange);color:var(--text-on-orange);padding:0 4px;border-radius:4px">${shown}</span></div>`;
}

frappe.ui.form.on("TS MST Sheet", {
	refresh(frm) {
		// each grid row keeps its own copy of the field, so set the formatter on every row's copy
		frm.fields_dict.budgets.grid.update_docfield_property("budget", "formatter", mst_budget_formatter);
		if (frm.is_new() || !frm.has_perm("write")) return;
		frappe.db.count("TS MST Form", { filters: { sheet: frm.doc.name } }).then((n) => {
			frm.set_df_property("version", "read_only", n ? 1 : 0);
			frm.add_custom_button(__("Create forms"), () => {
				frappe.confirm(__("Create this month's forms ({0})?", [__(frm.doc.version)]), () =>
					frappe.call({ method: MST_SHEET_API + "create_forms", args: { sheet: frm.doc.name }, freeze: true })
						.then((r) => {
							frappe.show_alert({ message: __("{0} new forms", [r.message || 0]), indicator: "green" });
							frm.reload_doc();
						}));
			});
		});
	},
});
