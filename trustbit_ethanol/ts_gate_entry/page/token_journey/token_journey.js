// Token Journey page: one material token — where it is now, its 9 gate steps, and every
// order, GRN, invoice and payment behind it. Data: ts_token_journey.get_journey (read-only).
// Every text value from the server is plain text typed by people: build HTML only through esc().
(function () {
	const METHOD = "trustbit_ethanol.ts_gate_entry.report.ts_token_journey.ts_token_journey.get_journey";
	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));
	const money = (v) => (v == null ? "" : format_currency(v, "INR"));
	const BANNER = { closed: "green", inside: "orange", left: "red" };

	function link(doctype, name) {
		return `<a href="${esc(frappe.utils.get_form_link(doctype, name))}">${esc(name)}</a>`;
	}

	function render(root, d) {
		if (d.message) {
			root.html(`<div class="tj-empty">${esc(d.message)}</div>`);
			return;
		}
		const steps = d.steps
			.map((s, i) => {
				const time = s.state === "notpressed" ? __("not pressed") : s.state === "na" ? __("not needed") : s.time;
				return `<div class="tj-step tj-${esc(s.state)}">
					<span class="tj-dot">${s.state === "done" ? "✓" : i + 1}</span>
					<span class="tj-label">${esc(__(s.label))}</span>
					<span class="tj-time">${esc(time || "")}</span>
				</div>`;
			})
			.join("");
		const info = d.info
			.filter((r) => r[1])
			.map((r) => `<div class="tj-k">${esc(r[0])}</div><div class="tj-v">${esc(r[1])}</div>`)
			.join("");
		const lanes = d.lanes
			.map((lane) => {
				const live = lane.docs.filter((x) => x.docstatus === 1).length;
				let docs = lane.docs
					.map((x) => {
						const cls = x.docstatus === 2 ? "tj-doc tj-cancelled" : "tj-doc";
						const pill = x.docstatus === 2 ? "gray" : x.docstatus === 0 ? "orange" : "green";
						return `<div class="${cls}">
							<div class="tj-doc-head">${link(x.doctype, x.name)}
								<span class="indicator-pill ${pill}">${esc(x.status)}</span></div>
							<div class="tj-doc-sub">${esc(money(x.amount))}${x.detail ? " · " + esc(x.detail) : ""}</div>
						</div>`;
					})
					.join("");
				if (!docs) docs = `<div class="tj-doc tj-none">${esc(lane.empty || __("None"))}</div>`;
				return `<div class="tj-lane"><div class="tj-lane-title">${esc(lane.title)} (${live})</div>${docs}</div>`;
			})
			.join("");
		root.html(`
			<div class="tj-banner"><span class="indicator-pill ${BANNER[d.state] || "gray"}">${esc(d.short)}</span>
				<span class="tj-sentence">${esc(d.sentence)}</span></div>
			<div class="tj-card"><div class="tj-title">${link("TS Token", d.token)}</div><div class="tj-steps">${steps}</div></div>
			<div class="tj-card tj-info">${info}</div>
			<div class="tj-lanes">${lanes}</div>`);
	}

	function load(page) {
		const token = frappe.get_route()[1];
		const root = page.tj_root.empty();
		if (page.fields_dict.token.get_value() !== (token || "")) page.fields_dict.token.set_value(token || "");
		if (!token) {
			root.html(`<div class="tj-empty">${esc(__("Pick a token above."))}</div>`);
			return;
		}
		root.html(`<div class="tj-empty">${esc(__("Loading..."))}</div>`);
		frappe
			.call({ method: METHOD, type: "GET", args: { token } })
			.then((r) => {
				if (frappe.get_route()[1] === token) render(root, r.message || {});
			})
			.catch(() => root.html(`<div class="tj-empty">${esc(__("Could not load this token."))}</div>`));
	}

	frappe.pages["token-journey"].on_page_load = function (wrapper) {
		const page = frappe.ui.make_app_page({ parent: wrapper, title: __("Token Journey"), single_column: true });
		page.add_field({
			fieldname: "token",
			label: __("Token"),
			fieldtype: "Link",
			options: "TS Token",
			change() {
				const v = page.fields_dict.token.get_value();
				if (v && v !== frappe.get_route()[1]) frappe.set_route("token-journey", v);
			},
		});
		page.tj_root = $('<div class="tj-root"></div>').appendTo(page.main);
		wrapper.tj_page = page;
	};

	frappe.pages["token-journey"].on_page_show = function (wrapper) {
		load(wrapper.tj_page);
	};
})();
