/* ═══════════════════════════════════════════════════════════════════
   Gate Flow Explorer (v2.51.0)
   Read-only picture of the live gate-pass flow + guarded flag switches.
   All data from gate_flow_explorer_api.py; this file renders and never
   hardcodes a status name — the server-side flow_map is the only source.
   ═══════════════════════════════════════════════════════════════════ */

const GFE_VERSION = "2.51.0"; // deliberate JS const (stale-bundle detector, L174)

frappe.pages["gate-flow-explorer"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Gate Flow Explorer"),
		single_column: true,
	});
	if (!document.getElementById("gfe-styles")) {
		const style = document.createElement("style");
		style.id = "gfe-styles";
		style.textContent = GFE_CSS;
		document.head.appendChild(style);
	}
	page.main.html('<div id="gfe-root"><div class="gfe-loading">' + __("Loading gate flow…") + "</div></div>");
	page.add_button(__("Refresh"), () => gfe_load(), { icon: "refresh" });
	gfe_load();
};

frappe.pages["gate-flow-explorer"].refresh = function () { gfe_load(); };

function esc(s) { return frappe.utils.escape_html(String(s == null ? "" : s)); }

function gfe_load() {
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.gate_flow_explorer_api.get_flow",
		callback: (r) => {
			if (!r.message) return;
			try {
				gfe_render(r.message);
			} catch (e) {
				console.error("GFE render failed", e);
				const root = document.getElementById("gfe-root");
				if (root) root.innerHTML = '<div class="gfe-loading">' + __("Could not draw the gate flow — reload, or report this to IT.") + "</div>";
			}
		},
		error: () => {
			const root = document.getElementById("gfe-root");
			if (root) root.innerHTML = '<div class="gfe-loading">' + __("Could not load the gate flow.") + "</div>";
		},
	});
}

const LOCK_SVG = '<svg class="gfe-lock" width="12" height="12" viewBox="0 0 12 12" aria-hidden="true">' +
	'<rect x="2.2" y="5.2" width="7.6" height="5.6" rx="1.2" fill="currentColor"></rect>' +
	'<path d="M4 5.4 V3.6 a2 2 0 0 1 4 0 V5.4" fill="none" stroke="currentColor" stroke-width="1.4"></path></svg>';

function gfe_node(n, flags) {
	let cls = "gfe-node gfe-node-" + n.kind;
	if (n.kind === "flag" && flags[n.flag] && !flags[n.flag].value) cls += " gfe-off";
	const mode = n.count_mode || "live";
	let count;
	if (mode === "none") {
		count = '<span class="gfe-count">' + esc(n.count_label || "—") + "</span>";
	} else if (n.count > 0) {
		count = '<span class="gfe-count gfe-count-live">' + n.count + " " + esc(n.count_label || __("in plant")) + "</span>";
	} else {
		count = '<span class="gfe-count">—</span>';
	}
	return '<div class="' + cls + '"><div class="gfe-node-label">' + esc(n.label) + "</div>" + count + "</div>";
}

function gfe_edge(e, flags) {
	// No edge record between adjacent rendered nodes = no claimed transition:
	// draw a distinct "gap" (dotted, no arrowhead), never a plausible arrow.
	if (!e) return '<div class="gfe-edge gfe-edge-gap"><div class="gfe-edge-line"></div></div>';
	let cls = "gfe-edge gfe-edge-" + e.cls;
	let chip = "";
	if (e && e.cls === "flag" && flags[e.flag]) {
		cls += flags[e.flag].value ? " gfe-flag-on" : " gfe-flag-off";
		chip = '<span class="gfe-chip' + (flags[e.flag].value ? " on" : "") + '">' +
			esc(flags[e.flag].label) + " · " + (flags[e.flag].value ? "ON" : "OFF") + "</span>";
	}
	const lock = (e.cls === "physics" || e.cls === "finance") ? LOCK_SVG : "";
	const label = '<span class="gfe-edge-label" title="' + esc(e.src) + '">' + lock + esc(e.label) + "</span>";
	return '<div class="' + cls + '"><div class="gfe-edge-line"></div>' + label + chip + "</div>";
}

function gfe_render(data) {
	const root = document.getElementById("gfe-root");
	if (!root) return;
	const F = data.flags;
	let h = "";

	h += '<div class="gfe-meta"><span class="gfe-badge">v' + esc(GFE_VERSION) + "</span>";
	if (data.flow_version !== GFE_VERSION)
		h += '<span class="gfe-warn-chip">' + __("Stale script — use Clear Cache from the Help/user menu, then reload") + "</span>";
	if (!data.can_toggle)
		h += '<span class="gfe-ro-chip">' + __("Read-only for your role") + "</span>";
	if (data.dropped && data.dropped.length)
		h += '<span class="gfe-warn-chip">' + __("Not in live meta:") + " " + esc(data.dropped.join(", ")) + "</span>";
	h += "</div>";

	(data.lanes || []).forEach((lane) => {
		// Flag-dependent nodes join the spine while their switch is ON, so the
		// drawn path restructures live when a flag flips (ui-audit M3).
		const spine = lane.nodes.filter((n) => n.kind !== "flag" || (F[n.flag] && F[n.flag].value));
		const byPair = {};
		lane.edges.forEach((e) => { byPair[e.frm + "→" + e.to] = e; });
		const used = new Set();
		h += '<div class="gfe-lane"><div class="gfe-lane-title">' + esc(lane.label) + '</div><div class="gfe-lane-row">';
		spine.forEach((n, i) => {
			h += gfe_node(n, F);
			if (i < spine.length - 1) {
				const key = n.status + "→" + spine[i + 1].status;
				if (byPair[key]) used.add(key);
				h += gfe_edge(byPair[key], F);
			}
		});
		h += "</div>";
		const alts = lane.edges.filter((e) => !used.has(e.frm + "→" + e.to));
		if (alts.length) {
			h += '<div class="gfe-alts">' + alts.map((e) => {
				const fl = e.flag && F[e.flag];
				const state = fl ? '<span class="gfe-chip' + (fl.value ? " on" : "") + '">' + esc(fl.label) + " · " + (fl.value ? "ON" : "OFF") + "</span>" : "";
				return '<div class="gfe-alt" title="' + esc(e.src) + '">' + esc(e.frm) + " → " + esc(e.to) +
					' <span class="gfe-alt-label">' + esc(e.label) + "</span>" + state + "</div>";
			}).join("") + "</div>";
		}
		h += "</div>";
	});

	const C = data.cluster || {};
	h += '<div class="gfe-cluster"><div class="gfe-lane-title">' + esc(C.label) + '</div><div class="gfe-cluster-chips">' +
		(C.chips || []).map((c) => '<span class="gfe-cluster-chip">' + esc(c) + "</span>").join("") +
		'</div><div class="gfe-converge" title="' + esc(C.src) + '">' + LOCK_SVG + esc(C.converge_label) + "</div>" +
		'<div class="gfe-cluster-gates">' + (C.gates || []).map((g) => F[g]
			? '<span class="gfe-chip' + (F[g].value ? " on" : "") + '">' + esc(F[g].label) + " · " + (F[g].value ? "ON" : "OFF") + "</span>" : "").join("") + "</div></div>";

	if (data.phantom && data.phantom.length) {
		h += '<div class="gfe-phantom"><span class="gfe-lane-title">' + __("Legacy statuses — no writer in code") + "</span>" +
			data.phantom.map((p) => '<span class="gfe-chip gfe-phantom-chip">' + esc(p.status) +
				(p.count ? " · " + p.count + " old" : "") + "</span>").join("") + "</div>";
	}

	h += '<div class="gfe-switches"><div class="gfe-lane-title">' + __("Flow switches") + "</div>";
	Object.keys(F).forEach((k) => {
		const f = F[k];
		h += '<div class="gfe-swrow"><div class="gfe-swtxt"><div class="gfe-swname">' + esc(f.label) +
			(f.locked ? ' <span class="gfe-ro-chip" title="' + esc(f.warning) + '">' + LOCK_SVG + __("read-only") + "</span>" : "") +
			'</div><div class="gfe-swcode">' + esc(k) + '</div><div class="gfe-swdesc">' + esc(f.desc) + "</div></div>" +
			'<button class="gfe-switch' + (f.value ? " on" : "") + '" role="switch" aria-checked="' + !!f.value +
			'" aria-label="' + esc(f.label) + '" data-flag="' + esc(k) + '"' + (f.can_toggle ? "" : " disabled") + "></button></div>";
	});
	h += '<div class="gfe-swperm">' + __("Switches: System Manager only. Every change is confirmed against live truck counts and logged on TS Settings.") + "</div></div>";

	root.innerHTML = h;
	root.querySelectorAll(".gfe-switch:not([disabled])").forEach((btn) => {
		btn.addEventListener("click", () => gfe_confirm(btn.dataset.flag, F[btn.dataset.flag]));
	});
}

function gfe_confirm(fieldname, f) {
	const to = f.value ? 0 : 1;
	let body = '<p><span class="gfe-swcode">' + esc(fieldname) + "</span><br>" +
		esc(f.value ? "ON" : "OFF") + " ──▶ <strong>" + (to ? "ON" : "OFF") + "</strong></p>" +
		"<p>" + esc(to ? f.impact_on : f.impact_off) + "</p>";
	if (f.in_flight > 0 || f.warning) {
		body += '<div class="gfe-inflight"><strong>' + esc(f.in_flight) + " " + esc(f.inflight_label) + "</strong>" +
			(f.inflight_kind === "tokens" ? " " + __("at") + ": " + esc(f.inflight_statuses.join(", ")) + "." : ".") +
			(f.warning ? "<br>" + esc(f.warning) : "") + "</div>";
	}
	body += '<p class="gfe-swdesc">' + __("The change is logged to the TS Settings timeline with your user and timestamp. Trucks already past this point are not moved.") + "</p>";

	const d = new frappe.ui.Dialog({
		title: (to ? __("Turn ON") : __("Turn OFF")) + ": " + esc(f.label) + "?",
		fields: [
			{ fieldtype: "HTML", fieldname: "impact", options: body },
			{ fieldtype: "Int", fieldname: "confirm_count",
			  label: __("Type the count shown above to confirm") + " (" + f.in_flight + ")" },
		],
		primary_action_label: __("Yes, change it"),
		primary_action(values) {
			if (cint(values.confirm_count) !== f.in_flight) return;
			d.hide();
			frappe.call({
				method: "trustbit_ethanol.ts_gate_entry.gate_flow_explorer_api.set_flag",
				type: "POST",
				args: { fieldname: fieldname, value: to, confirmed_in_flight: f.in_flight },
				callback(r) {
					const m = r.message || {};
					if (m.ok && m.reason === "unchanged") {
						frappe.show_alert({ message: __("No change — the switch was already in that state"), indicator: "blue" });
					} else if (m.ok) {
						frappe.show_alert({ message: __("Switch saved and logged"), indicator: "green" });
					} else if (m.reason === "count_changed") {
						frappe.msgprint(__("Trucks moved while the dialog was open — the live count is now {0}. Nothing was changed; please re-check and try again.", [m.in_flight_total]));
					} else {
						frappe.msgprint(__("Not permitted."));
					}
					gfe_load();
				},
			});
		},
	});
	d.get_primary_btn().prop("disabled", true);
	d.fields_dict.confirm_count.$input.on("input", function () {
		d.get_primary_btn().prop("disabled", cint($(this).val()) !== f.in_flight);
	});
	d.get_primary_btn().addClass(f.in_flight > 0 ? "btn-danger" : "");
	d.show();
}

const GFE_CSS = `
#gfe-root{padding:4px 8px 40px}
.gfe-loading{text-align:center;padding:60px;color:var(--text-muted);font-size:14px}
.gfe-meta{display:flex;gap:8px;align-items:center;margin:6px 0 14px;flex-wrap:wrap}
.gfe-badge{font-size:11px;font-weight:600;border:1px solid var(--border-color);border-radius:10px;padding:2px 9px;color:var(--text-muted)}
.gfe-warn-chip{font-size:11px;font-weight:600;border-radius:10px;padding:2px 9px;background:var(--alert-bg-warning,#fdf6e3);color:var(--alert-text-warning,#7a5410)}
.gfe-ro-chip{font-size:11px;border:1px solid var(--border-color);border-radius:10px;padding:2px 8px;color:var(--text-muted);display:inline-flex;gap:4px;align-items:center}
.gfe-lane,.gfe-cluster,.gfe-switches,.gfe-phantom{background:var(--card-bg);border:1px solid var(--border-color);border-radius:10px;padding:14px 16px;margin-bottom:14px}
.gfe-lane-title{font-size:11.5px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--text-muted);margin-bottom:12px}
.gfe-lane-row{display:flex;align-items:stretch;gap:0;overflow-x:auto;padding-bottom:6px}
.gfe-node{flex:none;min-width:118px;border:1.4px solid var(--border-color);border-radius:9px;padding:9px 12px;text-align:center;background:var(--control-bg)}
.gfe-node-label{font-size:12.5px;font-weight:600;color:var(--text-color)}
.gfe-node-terminal{border-color:var(--green-500,#2e8b57)}
.gfe-node-flag.gfe-off{opacity:.45;border-style:dashed}
.gfe-count{display:block;font-size:11px;color:var(--text-muted);margin-top:3px;font-variant-numeric:tabular-nums}
.gfe-count-live{color:var(--alert-text-warning,#7a5410);font-weight:600}
.gfe-edge{flex:1 1 120px;display:flex;flex-direction:column;justify-content:center;align-items:center;padding:0 6px;position:relative;min-width:106px}
.gfe-edge:has(.gfe-chip){flex-basis:185px;min-width:158px}
.gfe-edge-line{width:100%;border-top:2px solid var(--text-muted);position:relative}
.gfe-edge-line::after{content:"";position:absolute;right:-1px;top:-4.5px;border-left:7px solid var(--text-muted);border-top:3.5px solid transparent;border-bottom:3.5px solid transparent}
.gfe-edge-physics .gfe-edge-line,.gfe-edge-physics .gfe-edge-line::after{border-top-color:var(--red-500,#cf3636);border-left-color:var(--red-500,#cf3636)}
.gfe-edge-finance .gfe-edge-line,.gfe-edge-finance .gfe-edge-line::after{border-top-color:var(--purple-500,#8e6bbf);border-left-color:var(--purple-500,#8e6bbf)}
.gfe-flag-on .gfe-edge-line,.gfe-flag-on .gfe-edge-line::after{border-top-color:var(--green-500,#2e8b57);border-left-color:var(--green-500,#2e8b57)}
.gfe-flag-off .gfe-edge-line{border-top-style:dashed}
.gfe-edge-label{font-size:10px;color:var(--text-muted);margin-top:4px;display:inline-flex;gap:3px;align-items:center;justify-content:center;text-align:center;max-width:172px;line-height:1.25}
.gfe-edge-physics .gfe-edge-label{color:var(--red-500,#cf3636)}
.gfe-edge-finance .gfe-edge-label{color:var(--purple-500,#8e6bbf)}
.gfe-lock{flex:none}
.gfe-chip{font-size:10px;font-weight:600;border:1px solid var(--border-color);border-radius:9px;padding:1px 7px;color:var(--text-muted);margin-top:3px;white-space:nowrap}
.gfe-chip.on{color:var(--alert-text-success,#1f7a4d);border-color:var(--green-500,#2e8b57)}
.gfe-edge-gap .gfe-edge-line{border-top-style:dotted;opacity:.45}
.gfe-edge-gap .gfe-edge-line::after{display:none}
.gfe-alts{margin-top:10px;border-top:1px dashed var(--border-color);padding-top:8px}
.gfe-alt{font-size:11.5px;color:var(--text-muted);padding:2px 0;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.gfe-alt-label{font-style:italic}
.gfe-cluster-chips{display:flex;gap:10px;flex-wrap:wrap}
.gfe-cluster-chip{border:1.4px dashed var(--border-color);border-radius:9px;padding:8px 14px;font-size:12.5px;font-weight:600;color:var(--text-color)}
.gfe-converge{margin-top:10px;font-size:11.5px;color:var(--purple-500,#8e6bbf);display:flex;gap:5px;align-items:center;font-weight:600}
.gfe-cluster-gates{margin-top:8px;display:flex;gap:6px;flex-wrap:wrap}
.gfe-phantom{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.gfe-phantom .gfe-lane-title{margin-bottom:0;margin-right:6px}
.gfe-phantom-chip{border-style:dashed;opacity:.75}
.gfe-swrow{display:flex;gap:14px;align-items:flex-start;padding:10px 0;border-top:1px solid var(--border-color)}
.gfe-lane-title + .gfe-swrow{border-top:none}
.gfe-swtxt{flex:1;min-width:0}
.gfe-swname{font-weight:600;font-size:13px;color:var(--text-color)}
.gfe-swcode{font-family:var(--font-family-monospace,monospace);font-size:11px;color:var(--text-muted)}
.gfe-swdesc{font-size:12px;color:var(--text-muted);margin-top:2px}
.gfe-switch{flex:none;width:40px;height:22px;border-radius:999px;border:1px solid var(--border-color);background:var(--control-bg);position:relative;cursor:pointer;margin-top:4px}
.gfe-switch::after{content:"";position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;background:var(--text-muted)}
.gfe-switch.on{background:var(--green-500,#2e8b57);border-color:var(--green-500,#2e8b57)}
.gfe-switch.on::after{left:20px;background:#fff}
.gfe-switch[disabled]{opacity:.45;cursor:not-allowed}
.gfe-swperm{font-size:11.5px;color:var(--text-muted);margin-top:12px;padding-top:10px;border-top:1px dashed var(--border-color)}
.gfe-inflight{background:var(--alert-bg-danger,#fff0ef);color:var(--alert-text-danger,#93261b);border-radius:8px;padding:10px 13px;font-size:12.5px;margin:8px 0}
@media (max-width: 520px){
  .gfe-lane-row{flex-direction:column;align-items:stretch}
  .gfe-edge{min-width:0;padding:6px 0;align-items:flex-start;flex:none}
  .gfe-edge-line{width:2px;height:26px;border-top:none;border-left:2px solid var(--text-muted);margin-left:22px}
  .gfe-edge-line::after{display:none}
  .gfe-flag-off .gfe-edge-line{border-left-style:dashed}
  .gfe-edge-gap .gfe-edge-line{border-left-style:dotted}
}
`;
