const TS_TALLY = "trustbit_ethanol.ts_gate_entry.ts_tally_sync.";

frappe.ui.form.on("TS Tally Sync Entry", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Open document"), () =>
			frappe.set_route("Form", frm.doc.reference_doctype, frm.doc.reference_name));
		if (!frappe.user.has_role(["Accounts Manager", "System Manager"])) return;
		const run = (method, args) =>
			frappe.call({ method: TS_TALLY + method, args: { name: frm.doc.name, ...args }, freeze: true })
				.then(() => frm.reload_doc());
		const with_note = (method, title, text) =>
			frappe.prompt(
				[
					{ fieldtype: "HTML", options: `<p>${text}</p>` },
					{ fieldname: "note", fieldtype: "Small Text", label: __("Why"), reqd: 1 },
				],
				(values) => run(method, values), title);
		const status = frm.doc.status;
		const cancel = frm.doc.action === "Cancel";
		frm.add_custom_button(__("Download the Tally message"), () =>
			frappe.call({ method: TS_TALLY + "tally_message", args: { name: frm.doc.name }, freeze: true }).then((r) => {
				const link = document.createElement("a");
				link.href = URL.createObjectURL(new Blob([r.message], { type: "text/xml" }));
				link.download = `${frm.doc.name}.xml`;
				link.click();
				URL.revokeObjectURL(link.href);
			}));
		if (status === "Needs attention" && !frm.doc.possible_copy) {
			frm.add_custom_button(__("Try again"), () =>
				frappe.confirm(__("Send {0} to Tally again?", [frappe.utils.escape_html(frm.doc.reference_name).bold()]), () => run("try_again")));
		}
		if (["Ready", "Waiting", "Checking", "Needs attention"].includes(status)) {
			const label = cancel ? __("Already cancelled in Tally") : __("Already in Tally");
			frm.add_custom_button(label, () =>
				with_note("mark_already_in_tally", label, cancel
					? __("ERP will not cancel it. Use it only when you have seen it cancelled in Tally.")
					: __("ERP will not send this document. Use it only when you have seen the entry in Tally.")));
		}
		if (status === "In Tally" && !cancel && !["Supplier", "Item", "UOM"].includes(frm.doc.reference_doctype)) {
			frm.add_custom_button(__("Send again"), () =>
				with_note("send_again", __("Send again"),
					__("For an entry deleted in Tally. ERP asks Tally first: if the entry is still there, nothing is sent.")));
		}
		if (status === "Already in Tally") {
			frm.add_custom_button(__("Undo: Already in Tally"), () =>
				with_note("undo_already_in_tally", __("Undo: Already in Tally"),
					__("ERP asks Tally first. Only if the entry is not there is it sent.")));
		}
	},
});
