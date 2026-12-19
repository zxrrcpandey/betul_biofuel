frappe.listview_settings["TS Tally Sync Entry"] = {
	get_indicator(doc) {
		const colour = {
			"In Tally": "green", "Already in Tally": "green", "Needs attention": "red", "Waiting": "orange",
			"Checking": "blue", "Sending": "blue", "Ready": "gray", "Not sent": "darkgrey",
		}[doc.status] || "gray";
		return [__(doc.status), colour, "status,=," + doc.status];
	},
	refresh(listview) {
		frappe.listview_settings["TS Tally Sync Entry"].contact(listview);
	},
	contact(listview, asked) {
		// The program calls at least every 2 minutes while the sync is on. Silent longer than
		// 5 minutes by day (08:00-20:00) or 30 minutes at night means it has stopped.
		const read = (field) => frappe.db.get_single_value("TS Tally Sync Settings", field);
		Promise.all([read("enabled"), read("last_contact"), read("tally_reachable")]).then(([enabled, last_contact, reachable]) => {
			const s = { enabled, last_contact };
			const now = moment(frappe.datetime.system_datetime());
			const limit = now.hour() >= 8 && now.hour() < 20 ? 5 : 30;
			const minutes = s.last_contact ? now.diff(moment(s.last_contact), "minutes") : null;
			const [state, text, colour] = !+s.enabled ? ["off", __("Sync switched off"), "orange"]
				: minutes === null || minutes > limit ? ["silent", minutes === null ? __("Tally computer never in contact")
					: __("Tally computer silent for {0} min: nothing goes to Tally", [minutes]), "red"]
				: !+reachable ? ["closed", __("TallyPrime is not answering on the Tally computer: open TallyPrime"), "red"]
				: ["on", __("Tally computer in contact"), "green"];
			listview.page.set_indicator(text, colour);
			if (asked) {
				frappe.show_alert({ indicator: colour, message: text + (s.last_contact
					? " · " + __("last call {0}", [frappe.datetime.str_to_user(s.last_contact)]) : "") }, 10);
			} else if (listview.tally_state && listview.tally_state !== state) {
				frappe.show_alert({ indicator: colour, message: { on: __("Tally computer is connected again"),
					silent: __("Tally computer disconnected: nothing goes to Tally"), closed: text, off: text }[state] }, 15);
			}
			listview.tally_state = state;
		});
	},
	onload(listview) {
		// Check again every minute while this list is open and the tab is in view, so no reload is needed.
		clearInterval(frappe.ts_tally_contact_timer);
		frappe.ts_tally_contact_timer = setInterval(() => {
			const route = frappe.get_route();
			if (!document.hidden && route[0] === "List" && route[1] === "TS Tally Sync Entry") {
				frappe.listview_settings["TS Tally Sync Entry"].contact(listview);
			}
		}, 60 * 1000);
		listview.page.add_inner_button(__("Check connection"),
			() => frappe.listview_settings["TS Tally Sync Entry"].contact(listview, true));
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
