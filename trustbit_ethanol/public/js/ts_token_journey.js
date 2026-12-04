// "Token Journey" button on the TS Token form. Shown only to users who can open the
// token-journey page (its roles decide), on saved material tokens.
frappe.ui.form.on("TS Token", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.entry_type !== "Material") return;
		if (!(frappe.boot.page_info || {})["token-journey"]) return;
		frm.add_custom_button(__("Token Journey"), () => frappe.set_route("token-journey", frm.doc.name));
	},
});
