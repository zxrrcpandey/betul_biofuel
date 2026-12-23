// TS NRGP Register — submitted Non-Returnable Gate Passes. Party is
// deliberately a Data column (a Link -> Supplier/Customer column would gate
// the report for users without that doctype's read). No indicator-pill spans
// inside datatable cells; plain colored text only (house pattern).
frappe.query_reports["TS NRGP Register"] = {
	filters: [
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "MultiSelectList",
			get_data: function (txt) {
				// LIVE distinct statuses — the picker can never offer a value
				// that returns zero rows by construction (TS Pending MR idiom).
				return frappe.db
					.get_list("TS Non Returnable Gate Pass", {
						filters: { docstatus: 1 },
						fields: ["status"],
						group_by: "status",
						limit: 0,
					})
					.then(function (rows) {
						return (rows || [])
							.map(function (d) {
								return d.status;
							})
							.filter(Boolean)
							.filter(function (s) {
								return !txt || s.toLowerCase().indexOf(txt.toLowerCase()) !== -1;
							})
							.sort()
							.map(function (s) {
								return { value: s, description: "" };
							});
					});
			},
		},
		{
			fieldname: "scenario",
			label: __("Scenario"),
			fieldtype: "MultiSelectList",
			get_data: function (txt) {
				var opts = ["Warranty Dispatch", "Free Issue", "Disposal", "Sale - Invoice Linked"];
				return opts
					.filter(function (s) {
						return !txt || s.toLowerCase().indexOf(txt.toLowerCase()) !== -1;
					})
					.map(function (s) {
						return { value: s, description: "" };
					});
			},
		},
		{
			fieldname: "from_date",
			label: __("Date From"),
			fieldtype: "Date",
		},
		{
			fieldname: "to_date",
			label: __("Date To"),
			fieldtype: "Date",
		},
		{
			fieldname: "cost_center",
			label: __("Cost Center"),
			fieldtype: "Link",
			options: "Cost Center",
		},
	],
	formatter: function (value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (!data) return value;

		if (column.fieldname === "status" && data.status) {
			var status_colors = {
				"Pending Approval": "var(--orange-500,#d97706)",
				"Approved": "var(--blue-500,#2563eb)",
				"Issued": "var(--blue-500,#2563eb)",
				"Out of Plant": "var(--orange-500,#d97706)",
				"Dispatched - Closed": "var(--green-500,#16a34a)",
				"Rejected": "var(--red-500,#b94a48)",
				"Cancelled": "var(--red-500,#b94a48)",
			};
			var status_color = status_colors[data.status];
			if (status_color) {
				var safe_status = frappe.utils.escape_html(data.status);
				value =
					'<span style="color:' + status_color + ';font-weight:600">' + safe_status + "</span>";
			}
		}

		if (column.fieldname === "scenario" && data.scenario === "Disposal") {
			value =
				'<span style="color:var(--red-500,#b94a48);font-weight:600">' +
				frappe.utils.escape_html(data.scenario) +
				"</span>";
		}

		return value;
	},
};
