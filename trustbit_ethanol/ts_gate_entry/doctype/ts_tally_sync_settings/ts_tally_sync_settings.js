frappe.ui.form.on("TS Tally Sync Settings", {
	onload(frm) {
		frappe.realtime.off("ts_tally_preview_done");
		frappe.realtime.on("ts_tally_preview_done", () => {
			if (!frm.is_dirty()) frm.reload_doc();
			frappe.show_alert(__("Check what would be sent: done."));
		});
	},
	refresh(frm) {
		frm.add_custom_button(__("Tally Sync Entries"), () => frappe.set_route("List", "TS Tally Sync Entry"));
		frm.add_custom_button(__("Tally Names"), () => frappe.set_route("List", "TS Tally Name Map"));
		if (frappe.user.has_role(["Accounts Manager", "System Manager"])) {
			frm.add_custom_button(__("Read Tally's lists"), () =>
				frappe.call({ method: "trustbit_ethanol.ts_gate_entry.ts_tally_sync.read_tally_lists", freeze: true })
					.then(() => frappe.show_alert(__("The Tally computer reads the lists at its next call (within 2 minutes)."))));
			["Journal Entry", "Purchase Invoice"].forEach((doctype) =>
				frm.add_custom_button(__(doctype), () =>
					frappe.call({
						method: "trustbit_ethanol.ts_gate_entry.ts_tally_sync.check_what_would_be_sent",
						args: { doctype }, freeze: true,
					}).then((r) => frappe.show_alert(r.message === "running"
						? __("A check is running already. Its result appears here when it ends.")
						: __("Checking. The result appears under Check what would be sent in a minute or two."))),
				__("Check what would be sent")));
		}
		frm.set_intro("");
		if (!frm.doc.enabled) {
			frm.set_intro(__("The sync is switched off. Nothing goes to Tally."), "orange");
		} else if (!frm.doc.last_contact) {
			frm.set_intro(__("The Tally computer has not been in contact yet."), "red");
		} else if (moment(frappe.datetime.system_datetime()).diff(moment(frm.doc.last_contact), "minutes")
			> (moment(frappe.datetime.system_datetime()).hour() >= 8 && moment(frappe.datetime.system_datetime()).hour() < 20 ? 5 : 30)) {
			frm.set_intro(__("The Tally computer has been silent since {0}. Nothing goes to Tally until it calls again. IT: check that the Tally server is on and not asleep, and that the sync program runs (see the IT steps).", [frappe.datetime.str_to_user(frm.doc.last_contact)]), "red");
		} else if (frm.doc.last_tally_problem) {
			frm.set_intro(frappe.utils.escape_html(frm.doc.last_tally_problem), "red");
		} else {
			frm.set_intro(__("The Tally computer is in contact and Tally answers."), "green");
		}
	},
});
