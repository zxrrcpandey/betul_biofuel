frappe.listview_settings["TS Tally Sync Entry"] = {
	get_indicator(doc) {
		const colour = {
			"In Tally": "green", "Already in Tally": "green", "Needs attention": "red", "Waiting": "orange",
			"Checking": "blue", "Sending": "blue", "Ready": "gray", "Not sent": "darkgrey",
		}[doc.status] || "gray";
		return [__(doc.status), colour, "status,=," + doc.status];
	},
	onload(listview) {
		if (!frappe.user.has_role(["Accounts Manager", "System Manager"])) return;
		const run = (action, note) => {
			const names = listview.get_checked_items(true);
			if (!names.length) return frappe.msgprint(__("Tick the entries first."));
			frappe.call({
				method: "trustbit_ethanol.ts_gate_entry.ts_tally_sync.bulk",
				args: { names, action, note }, freeze: true,
			}).then((r) => {
				const failed = r.message.failed.map((line) => frappe.utils.escape_html(line)).join("<br>");
				frappe.msgprint(__("Done: {0}", [r.message.done]) + (failed ? "<br><br>" + __("Not done:") + "<br>" + failed : ""));
				listview.refresh();
			});
		};
		listview.page.add_actions_menu_item(__("Try again"), () =>
			frappe.confirm(__("Send the ticked entries to Tally again? Only entries that need attention are sent."), () => run("try_again")));
		listview.page.add_actions_menu_item(__("Already in Tally"), () =>
			frappe.prompt([{ fieldname: "note", fieldtype: "Small Text", label: __("Why"), reqd: 1 }],
				(values) => run("already", values.note), __("Already in Tally (only when you have seen them in Tally)")));
		listview.page.add_actions_menu_item(__("Send again"), () =>
			frappe.prompt([{ fieldname: "note", fieldtype: "Small Text", label: __("Why"), reqd: 1 }],
				(values) => run("send_again", values.note), __("Send again (ERP asks Tally first; only In Tally entries)")));
	},
};
