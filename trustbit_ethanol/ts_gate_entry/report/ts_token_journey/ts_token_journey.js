// TS Token Journey: where each material token stands, and every document behind it.
// View "Threads" = one row per token x PO x GRN; "Tree" = documents nested under each token.
frappe.query_reports["TS Token Journey"] = {
	filters: [
		{ fieldname: "view", label: __("View"), fieldtype: "Select", options: "Threads\nTree", default: "Threads" },
		{ fieldname: "from_date", label: __("Token Date From"), fieldtype: "Date",
			default: frappe.datetime.add_days(frappe.datetime.get_today(), -6) },
		{ fieldname: "to_date", label: __("Token Date To"), fieldtype: "Date", default: frappe.datetime.get_today() },
		{ fieldname: "older_open", label: __("Add Older Open Tokens"), fieldtype: "Check", default: 0 },
		{ fieldname: "hide_closed", label: __("Hide Closed"), fieldtype: "Check", default: 0 },
		{ fieldname: "token", label: __("Token"), fieldtype: "Link", options: "TS Token" },
	],
	initial_depth: 1,
	onload(report) {
		report.page.add_inner_button(__("Download MD Excel"), () => ts_token_journey_download(report));
	},
	after_datatable_render(datatable) {
		// one grey / white band per token, following the order on screen (Threads view only)
		const body = datatable.bodyRenderer;
		const paint = () => {
			if (datatable._ts_tok_bands) datatable._ts_tok_bands.remove();
			datatable._ts_tok_bands = null;
			if (frappe.query_report && frappe.query_report.tree_report) return;
			const data = (frappe.query_report && frappe.query_report.data) || [];
			const shown = new Set(body.visibleRowIndices || data.map((r, i) => i));
			const order = datatable.datamanager.rowViewOrder.filter((i) => shown.has(i) && data[i]);
			const gray = [];
			let band = 0;
			order.forEach((i, pos) => {
				if (pos && data[i].token !== data[order[pos - 1]].token) band ^= 1;
				if (band) gray.push(`.${datatable.style.scopeClass} .dt-row-${i} .dt-cell`);
			});
			if (!gray.length) return;
			const el = document.createElement("style");
			let css = "";
			for (let i = 0; i < gray.length; i += 500) {
				css += `${gray.slice(i, i + 500).join(",")}{background-color:var(--control-bg,#f3f3f3)}`;
			}
			el.textContent = css;
			datatable.wrapper.insertBefore(el, datatable.datatableWrapper);
			datatable._ts_tok_bands = el;
		};
		if (!body._ts_tok_paint) {
			const render = body.renderRows.bind(body);
			body.renderRows = (rows) => {
				render(rows);
				body._ts_tok_paint();
			};
		}
		body._ts_tok_paint = paint;
		paint();
	},
	formatter(value, row, column, data, default_formatter) {
		const f = column.fieldname;
		if (data && f === "document" && !data.doc_type) {
			// "Not recorded in ERP" / "No access" line in the tree: plain text, no link
			return `<span style="color:var(--text-muted)">${frappe.utils.escape_html(value || "")}</span>`;
		}
		const tok = data && (f === "token" ? data.token : f === "document" && data.indent === 0 ? data.document : null);
		if (tok && (frappe.boot.page_info || {})["token-journey"]) {
			// a token opens its Journey page
			const a = `<a href="/app/token-journey/${encodeURIComponent(tok)}">${frappe.utils.escape_html(tok)}</a>`;
			return data.indent === 0 ? `<b>${a}</b>` : a;
		}
		value = default_formatter(value, row, column, data);
		if (!data) return value;
		if (data._cancelled && (f === "grn" || f === "document")) {
			return `<span style="color:var(--text-muted);text-decoration:line-through">${value}</span>`;
		}
		if (data._draft && f === "grn") return `${value} <span class="indicator-pill gray">${__("Draft")}</span>`;
		if (f === "open" && data.open) {
			return `<span class="indicator-pill ${data.open === __("Yes") ? "orange" : "green"}">${value}</span>`;
		}
		if (f === "payments" && (data.payments === "Not recorded in ERP" || data.payments === "No access")) {
			return `<span style="color:var(--text-muted)">${value}</span>`;
		}
		if (f === "document" && data.indent === 0) return `<b>${value}</b>`;
		return value;
	},
};

function ts_token_journey_download(report) {
	const filters = report.get_filter_values();
	frappe.dom.freeze(__("Building the Excel file..."));
	fetch("/api/method/trustbit_ethanol.ts_gate_entry.report.ts_token_journey.journey_excel.download", {
		method: "POST",
		headers: { "Content-Type": "application/json", "X-Frappe-CSRF-Token": frappe.csrf_token },
		body: JSON.stringify({ filters }),
	})
		.then((res) => {
			if (!res.ok) {
				return res.text().then((t) => {
					let msg = `HTTP ${res.status}`;
					try {
						const sm = JSON.parse(JSON.parse(t)._server_messages || "[]");
						if (sm.length) msg = JSON.parse(sm[0]).message || msg;
					} catch (e) {
						// keep the HTTP code
					}
					throw new Error(msg);
				});
			}
			const cd = res.headers.get("Content-Disposition") || "";
			const m = cd.match(/filename="?([^";]+)"?/);
			return res.blob().then((blob) => ({ blob, name: m ? m[1] : null }));
		})
		.then(({ blob, name }) => {
			const url = URL.createObjectURL(blob);
			const a = document.createElement("a");
			a.href = url;
			a.download = name || "Token_Journey.xlsx";
			document.body.appendChild(a);
			a.click();
			a.remove();
			URL.revokeObjectURL(url);
		})
		.catch((err) => {
			frappe.msgprint({
				title: __("Excel not made"),
				message: frappe.utils.escape_html(err.message),
				indicator: "red",
			});
		})
		.finally(() => frappe.dom.unfreeze());
}
