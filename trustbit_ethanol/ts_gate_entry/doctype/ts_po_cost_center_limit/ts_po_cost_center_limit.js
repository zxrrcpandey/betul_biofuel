// 5 Dec 2026 — only Cost Centers that are not groups can carry a limit
frappe.ui.form.on("TS PO Cost Center Limit", {
	setup(frm) {
		frm.set_query("cost_center", () => ({ filters: { is_group: 0 } }));
	},
});
