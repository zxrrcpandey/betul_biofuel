frappe.ui.form.on("TS Tally Name Map", {
	refresh(frm) {
		if (frm.is_new() || !frm.perm[0] || !frm.perm[0].write) return;
		frappe.call({ method: "trustbit_ethanol.ts_gate_entry.ts_tally_names.tally_names_for", args: { name: frm.doc.name } })
			.then((r) => frm.set_df_property("tally_name", "options", r.message || []));
	},
});
