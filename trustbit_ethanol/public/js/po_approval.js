// TS PO Approval v2.0 — Category-based routing with dynamic stepper

// v2.30.1 — the two canonical masks the PO Type dropdown toggles between.
// Family rule everywhere: "Work Order" ⇔ naming_series starts with "BBPL-WO".
const TS_WO_SERIES = "BBPL-WO-OP-.YYYY.-.#####";
const TS_NONWO_SERIES = "BBPL-PO-OT-.YYYY.-.#####";

frappe.ui.form.on("Purchase Order", {
	setup(frm) {
		_ts_project_company_query(frm);
	},
	refresh(frm) {
		_force_po_grid_columns(frm);
		// v2.9.0 Day 3 — set_query on deduction template (active masters only).
		// Runs on both new and saved forms.
		_ts_setup_deduction_template_query(frm);
		// Show fallback banner if backend silently picked default master.
		_ts_render_deduction_fallback_banner(frm);
		// Deliveries are now shown ON DEMAND via the "Deliveries" button (dialog),
		// never inline. Always strip any legacy inline delivery-chain DOM so it can
		// never linger on a fresh PO (the old inline tracker leaked across the
		// reused form DOM and only cleared on a full page reload).
		_ts_clear_stale_lifecycle_ui(frm);
		// v2.30.1 — PO Type dropdown sync + Service-Request-capable Get Items
		// From button. MUST stay above the is_new() early-return: both target
		// NEW forms (internally gated by is_new()/docstatus themselves).
		_ts_sync_po_type(frm);
		_ts_replace_mr_mapper_button(frm);
		if (frm.is_new()) return;
		// v2.28.3 — kill ERPNext's native Status ▸ Hold, unconditionally.
		// ORDERING (verified in frappe/public/js/frappe/form/script_manager.js):
		// new-style `frappe.ui.form.on` handlers run BEFORE old-style cscript ones,
		// and erpnext's PurchaseOrderController.refresh (which ADDS the Status
		// buttons) is old-style — so at THIS point the button does not exist yet and
		// the removal below is a no-op. It still matters: this call installs the
		// cscript neutralisation, so the button is already inert the moment it appears.
		// The actual removal is done by the setTimeout re-apply (and again by the
		// approval-context callback). ⚠ Do NOT delete the setTimeout as "redundant" —
		// without it the native button lingers on screen.
		// The point of calling it here rather than only in that async callback: no
		// early return or renderer exception in the callback chain can skip it.
		_hide_native_hold_buttons(frm);
		setTimeout(() => { try { _hide_native_hold_buttons(frm); } catch (e) {} }, 600);
		// v2.9.8.31: default to BBPL Purchase Order (new mockup format).
		// Work Order POs (BBPL-WO-*) pre-select the Work Order print format.
		_ts_add_print_button(frm, frm.doc.ts_po_type === "Work Order" ? "Work Order Format" : "BBPL Purchase Order");
		// Deliveries button — opens the delivery chain in a dialog, next to Print PDF.
		_ts_add_deliveries_button(frm);
		_load_approval_context(frm);
		_load_budget_indicator(frm);
		// v2.29.2 — MR-style monthly Budget Status banner under the Cost Center
		// field (user request: parity with the MR form).
		_check_cc_budget_po(frm);
		// v2.8.10: bilingual approval banner
		if (typeof window.ts_render_approval_banner === "function") {
			window.ts_render_approval_banner(frm);
		}
		// v2.10.0 — linked Budget Override banner (only when override is linked or active).
		_render_po_budget_override_banner(frm);
	},
	cost_center(frm) {
		if (!frm.is_new()) _load_budget_indicator(frm);
		setTimeout(() => _check_cc_budget_po(frm), 500);
	},
	// v2.9.8.37 — preserve cost_center when ts_project (BBPL's project field) changes.
	// Native `project` is hidden on PO in v2.9.8.37; users interact with ts_project.
	// Same defensive snapshot+restore pattern as MR (frame: ts_project triggers a
	// Link-query refresh side-effect that can wipe cost_center).
	ts_project(frm) {
		const cc_before = frm.doc.cost_center;
		if (!cc_before) return;
		setTimeout(() => {
			if (frm.doc.cost_center !== cc_before) {
				frm.set_value("cost_center", cc_before);
			}
		}, 200);
	},
	// v2.9.0.7 (Bug 11.G): when company is changed, the previous company's
	// set_warehouse + all item-row warehouses become invalid. ERPNext core
	// does NOT clear these on company change → user could submit a PO with
	// a warehouse belonging to the wrong company → stock posting errors.
	// Fix: clear set_warehouse + item warehouses + show informative message
	// so user picks the right warehouse for the new company.
	company(frm) {
		if (!frm.doc.company) return;
		_ts_clear_foreign_project(frm);
		const old_set_warehouse = frm.doc.set_warehouse;
		const items_with_wh = (frm.doc.items || []).filter(r => r.warehouse).length;

		// Clear parent set_warehouse if it was set
		if (old_set_warehouse) {
			frm.set_value("set_warehouse", null);
		}
		// Clear all item rows' warehouses
		(frm.doc.items || []).forEach(row => {
			if (row.warehouse) {
				frappe.model.set_value(row.doctype, row.name, "warehouse", null);
			}
		});

		// Count available warehouses for the new company so user knows where to pick
		frappe.db.count("Warehouse", {
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 }
		}).then(count => {
			let parts = [
				`Company changed to <b>${frappe.utils.escape_html(frm.doc.company)}</b>.`
			];
			if (old_set_warehouse || items_with_wh > 0) {
				parts.push(
					`Cleared previous warehouse selections (parent ${old_set_warehouse ? "+ " : ""}${items_with_wh} item row${items_with_wh !== 1 ? "s" : ""}).`
				);
			}
			parts.push(
				`<b>${count}</b> warehouse${count !== 1 ? "s" : ""} available for this company. Please pick the right warehouse.`
			);
			frappe.show_alert({
				message: parts.join(" "),
				indicator: "orange"
			}, 8);
		});
	},
	// v2.9.0 Day 3 — when user picks a Deduction Template, fetch its rows
	// and pre-populate ts_deduction_overrides. Resets template_loaded=0 if
	// user clears or changes selection.
	ts_deduction_template(frm) {
		_ts_on_deduction_template_change(frm);
	},
	// v2.30.1 — visible PO Type drives the naming series (new docs only; the
	// series is set_only_once). No-op when the current mask is already in the
	// matching family, so a deliberate BBPL-WO-OT / PUR-ORD / BBPL-PO-FA pick
	// survives and the reverse sync below cannot ping-pong.
	ts_po_type(frm) {
		if (!frm.is_new()) return;
		const wants_wo = frm.doc.ts_po_type === "Work Order";
		const current = frm.doc.naming_series || "";
		const is_wo = current.startsWith("BBPL-WO");
		if (wants_wo === is_wo) return;
		// Remember the mask being left behind so toggling back restores the
		// user's own pick (BBPL-PO-FA, PUR-ORD, BBPL-WO-OT…) instead of
		// silently collapsing it to the canonical mask of that family.
		frm.__ts_prev_series = frm.__ts_prev_series || {};
		frm.__ts_prev_series[is_wo ? "wo" : "nonwo"] = current;
		const remembered = frm.__ts_prev_series[wants_wo ? "wo" : "nonwo"];
		frm.set_value("naming_series", remembered || (wants_wo ? TS_WO_SERIES : TS_NONWO_SERIES));
	},
	naming_series(frm) {
		_ts_sync_po_type(frm);
	},
	validate(frm) {
		if (!frm.doc.cost_center) {
			frappe.validated = false;
			frappe.throw(__("Cost Center is mandatory on Purchase Orders for budget control."));
		}
	},
	before_submit(frm) {
		// v2.8.10: bilingual submit-on-behalf warning
		if (typeof window.ts_check_submit_on_behalf === "function") {
			return window.ts_check_submit_on_behalf(frm).then(proceed => {
				if (!proceed) {
					frappe.validated = false;  // blocks submit
					return Promise.reject();
				}
			});
		}
	}
});

function _load_approval_context(frm) {
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_po_approval.get_approval_context",
		args: { doctype: "Purchase Order", docname: frm.doc.name },
		callback(r) {
			if (!r.message) return;
			const ctx = r.message;
			if (!ctx.approval_enabled) return;

			_override_po_indicator(frm, ctx);
			_hide_po_standard_submit(frm, ctx);
			_render_stepper(frm, ctx);
			_render_amount_info(frm, ctx);
			_render_buttons(frm, ctx);
			_lock_fields(frm, ctx);
			_render_timeline(frm);
			// v2.28 Executive Hold — banner + hide ERPNext's own (ungated) Hold/Resume
			_render_po_hold_banner(frm, ctx);
			_hide_native_hold_buttons(frm);
			_render_wo_stock_banner(frm, ctx);  // 19 Nov 2026
		},
		error() {
			// Silently fail — approval UI just won't show
		}
	});
}

function _override_po_indicator(frm, ctx) {
	// v2.28 — the held pill wins over any approval status
	if (ctx.is_on_hold) {
		frm.page.set_indicator(__("On Hold"), "orange");
		return;
	}
	const status = ctx.status;
	if (!status) return;

	const colors = {
		"Approved": "green",
		"Rejected": "red",
		"Revised": "orange",
	};

	let color = colors[status];
	if (!color) {
		if (status.startsWith("Pending")) color = "blue";
		else if (status.startsWith("Awaiting")) color = "yellow";
		else color = "blue";
	}

	frm.page.set_indicator(status, color);
}

function _hide_po_standard_submit(frm, ctx) {
	// Only hide standard Submit on Draft POs (docstatus=0).
	// Do NOT clear primary action on Submitted (Cancel) or Cancelled (Amend) POs.
	if (frm.doc.docstatus === 0) {
		frm.page.clear_primary_action();
		_hide_frappe_po_submit_ui(frm);
	}
}

function _hide_frappe_po_submit_ui(frm) {
	$(frm.page.wrapper).find(".form-message.blue").each(function() {
		if ($(this).text().indexOf("Submit this document") !== -1) {
			$(this).hide();
		}
	});
}

function _show_ts_po_banner(frm, key, html, bgColor, borderColor) {
	$(frm.page.wrapper).find(`.ts-banner[data-key="${key}"]`).remove();
	const banner = `<div class="ts-banner" data-key="${key}" style="
		padding: 8px 15px;
		margin: 0 15px 8px;
		background: ${bgColor};
		border-left: 3px solid ${borderColor};
		border-radius: 4px;
		font-size: 12px;
	">${html}</div>`;
	// .first() is load-bearing: v15 forms can carry SEVERAL .form-dashboard-section
	// nodes, and jQuery .after() on a multi-element set inserts one copy per node
	// (seen live on the Budget Override form: 5 duplicate banners).
	const $dashboard = $(frm.page.wrapper).find(".form-dashboard-section").first();
	if ($dashboard.length) {
		$dashboard.after(banner);
	}
}

function _render_stepper(frm, ctx) {
	// Remove old stepper
	$(frm.fields_dict.ts_approval_section?.wrapper || frm.page.wrapper)
		.find(".bbf-stepper").remove();

	const chain = ctx.approval_chain || [];
	if (!chain.length) return;

	let html = '<div class="bbf-stepper" style="padding: 15px 0; margin: 10px 0;">';
	html += '<div style="display: flex; align-items: flex-start; justify-content: center; gap: 0;">';

	chain.forEach((step, i) => {
		// Circle color based on status and action_type
		let circleColor = "#d1d5db"; // pending gray
		let circleContent = i + 1;
		let labelColor = "#6b7280";
		let pulse = "";

		if (step.status === "done") {
			circleColor = "#10b981"; // green
			circleContent = "✓";
			labelColor = "#10b981";
		} else if (step.status === "current") {
			if (step.action_type === "Review") {
				circleColor = "#3b82f6"; // blue for review
			} else if (step.action_type === "Final Approve") {
				circleColor = "#10b981"; // green for final
			} else {
				circleColor = "#f59e0b"; // amber for approve
			}
			pulse = "animation: bbf-pulse 2s infinite;";
			labelColor = circleColor;
		} else if (step.status === "skipped") {
			circleColor = "#ef4444"; // red
			circleContent = "✕";
		}

		// Step circle
		html += '<div style="display: flex; flex-direction: column; align-items: center; min-width: 80px; max-width: 120px;">';
		html += `<div style="width: 36px; height: 36px; border-radius: 50%; background: ${circleColor}; color: white; display: flex; align-items: center; justify-content: center; font-weight: bold; font-size: 14px; ${pulse}">`;
		html += circleContent;
		html += '</div>';

		// Role label
		html += `<div style="font-size: 11px; color: ${labelColor}; margin-top: 6px; text-align: center; font-weight: 600;">`;
		html += frappe.utils.escape_html(step.role);
		html += '</div>';

		// Action type badge
		let badgeColor = "#e5e7eb";
		let badgeText = "#374151";
		if (step.action_type === "Review") { badgeColor = "#dbeafe"; badgeText = "#1d4ed8"; }
		else if (step.action_type === "Final Approve") { badgeColor = "#d1fae5"; badgeText = "#065f46"; }
		else if (step.action_type === "Approve") { badgeColor = "#fef3c7"; badgeText = "#92400e"; }

		html += `<div style="font-size: 9px; background: ${badgeColor}; color: ${badgeText}; padding: 1px 6px; border-radius: 8px; margin-top: 3px;">`;
		html += frappe.utils.escape_html(step.action_type);
		if (step.is_manual) html += " ⚡";
		html += '</div>';

		// Actor info
		if (step.by) {
			html += `<div style="font-size: 10px; color: #9ca3af; margin-top: 2px;">${frappe.utils.escape_html(step.by)}</div>`;
		}
		if (step.date) {
			html += `<div style="font-size: 9px; color: #d1d5db;">${frappe.utils.escape_html(step.date)}</div>`;
		}

		html += '</div>';

		// Connector line between steps
		if (i < chain.length - 1) {
			const lineColor = step.status === "done" ? "#10b981" : "#d1d5db";
			const lineStyle = chain[i + 1].is_manual ? "dashed" : "solid";
			html += `<div style="flex: 1; height: 2px; border-top: 2px ${lineStyle} ${lineColor}; margin-top: 18px; min-width: 30px;"></div>`;
		}
	});

	html += '</div></div>';

	// Only inject animation CSS once
	if (!document.getElementById("bbf-pulse-style")) {
		html += `<style id="bbf-pulse-style">
			@keyframes bbf-pulse {
				0%, 100% { box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.4); }
				50% { box-shadow: 0 0 0 8px rgba(59, 130, 246, 0); }
			}
		</style>`;
	}

	// Insert stepper
	const $section = $(frm.fields_dict.ts_approval_section?.wrapper);
	if ($section.length) {
		$section.prepend(html);
	}
}

// 5 Dec 2026 — the route as a line of names, and the rule that decided it
function _route_line(route, note) {
	const esc = frappe.utils.escape_html;
	const names = (route || []).map((r) => `<b>${esc(r)}</b>`).join(" → ");
	return names + (note ? `<div style="margin-top:2px;opacity:0.85">${esc(note)}</div>` : "");
}

function _render_amount_info(frm, ctx) {
	const pv = ctx.route_preview;
	if (pv && pv.route && pv.route.length && ["", "Draft", "Not Submitted", "Revised"].includes(ctx.status || "")) {
		_show_ts_po_banner(frm, "info", `${__("Route if sent now")}: ${_route_line(pv.route, pv.note)}`, "#eff6ff", "#3b82f6");
		return;
	}
	if (!ctx.status || ctx.status === "Draft" || ctx.status === "") return;

	const amount = format_currency(ctx.po_amount);
	let info = `<strong>${amount}</strong>`;

	if (ctx.purchase_category) {
		info += ` | <span style="color: #6366f1; font-weight: 600;">${frappe.utils.escape_html(ctx.purchase_category)}</span>`;
	}
	if (ctx.total_steps) {
		info += ` | ${ctx.total_steps} step${ctx.total_steps > 1 ? 's' : ''}`;
	}
	if (ctx.route_note) {
		info += `<div style="margin-top:2px;opacity:0.85">${frappe.utils.escape_html(ctx.route_note)}</div>`;
	}

	_show_ts_po_banner(frm, "info", info, "#eff6ff", "#3b82f6");
}

function _render_buttons(frm, ctx) {
	// Remove old approval buttons only (don't clear standard Frappe menu items)
	$(".bbf-approval-btn").remove();

	if (ctx.can_submit_for_approval) {
		frm.add_custom_button(__("Submit for Approval"), () => {
			frappe.call({
				method: "trustbit_ethanol.ts_gate_entry.ts_po_approval.get_submit_target",
				args: { doctype: "Purchase Order", docname: frm.doc.name },
				freeze: true,
				freeze_message: __("Checking..."),
				callback(r) {
					const target = r.message?.target_label || "Approver";
					const full = r.message?.route ? `<div style="margin-top:8px">${__("Route")}: ${_route_line(r.message.route, r.message.note)}</div>` : "";
					frappe.confirm(
						__("Submit this PO for approval? It will be sent to <b>{0}</b>.", [frappe.utils.escape_html(target)]) + full,
						() => _with_wo_stock_ack(ctx, (ack) => _call_action(frm, "submit_for_approval", { doctype: "Purchase Order", docname: frm.doc.name, ...ack }))
					);
				},
				error() {
					frappe.confirm(
						__("Submit this PO for approval?"),
						() => _with_wo_stock_ack(ctx, (ack) => _call_action(frm, "submit_for_approval", { doctype: "Purchase Order", docname: frm.doc.name, ...ack }))
					);
				}
			});
		}, null).addClass("btn-primary bbf-approval-btn");
	}

	if (ctx.can_review) {
		frm.add_custom_button(__("Reviewed & Forward"), () => {
			_show_comment_dialog(frm, "Review Comment", (comment) => {
				_call_action(frm, "approve_document", { doctype: "Purchase Order", docname: frm.doc.name, comment });
			});
		}, null).addClass("btn-primary bbf-approval-btn");
	}

	if (ctx.can_approve) {
		frm.add_custom_button(__("Approve & Forward"), () => {
			_show_comment_dialog(frm, "Approval Comment", (comment) => {
				_call_action(frm, "approve_document", { doctype: "Purchase Order", docname: frm.doc.name, comment });
			});
		}, null).addClass("btn-primary bbf-approval-btn");
	}

	if (ctx.can_final_approve) {
		frm.add_custom_button(__("Final Approve"), () => {
			_show_comment_dialog(frm, "Final Approval Comment", (comment) => {
				_call_action(frm, "approve_document", { doctype: "Purchase Order", docname: frm.doc.name, comment });
			});
		}, null).addClass("btn-success bbf-approval-btn");
	}

	if (ctx.can_send_to_md) {
		frm.add_custom_button(__("Send to MD"), () => {
			frappe.confirm(
				__("Send this PO to the Managing Director for final approval?"),
				() => {
					_show_comment_dialog(frm, "Comment for MD", (comment) => {
						frappe.call({
							method: "trustbit_ethanol.ts_gate_entry.ts_po_approval.send_to_md",
							args: { docname: frm.doc.name, comment },
							freeze: true,
							freeze_message: __("Sending to MD..."),
							callback() { frm.reload_doc(); },
							error() { frm.reload_doc(); }
						});
					});
				}
			);
		}, null).addClass("btn-warning bbf-approval-btn").css({ "color": "#92400e", "border-color": "#f59e0b", "background": "#fef3c7" });
	}

	if (ctx.can_revise) {
		frm.add_custom_button(__("Revise"), () => {
			_show_revise_dialog(frm);
		}, null).addClass("bbf-approval-btn");
	}

	if (ctx.can_reject) {
		frm.add_custom_button(__("Reject"), () => {
			_show_reject_dialog(frm);
		}, null).addClass("bbf-approval-btn");
	}

	// v2.28 Executive Hold — CEO/MD (+System Manager break-glass), any stage.
	// Client visibility is cosmetic; hold_po/resume_po re-enforce server-side.
	if (ctx.can_hold) {
		frm.add_custom_button(__("⏸ Hold"), () => {
			const d = new frappe.ui.Dialog({
				title: __("Hold Purchase Order"),
				fields: [
					{ fieldtype: "Small Text", fieldname: "reason", label: __("Hold Reason"), reqd: 1 }
				],
				primary_action_label: __("Hold PO"),
				primary_action(values) {
					d.hide();
					_call_action(frm, "hold_po", { docname: frm.doc.name, reason: values.reason });
				}
			});
			d.show();
		}, null).addClass("btn-warning bbf-approval-btn").css({ "color": "#92400e", "border-color": "#f59e0b", "background": "#fef3c7" });
	}

	if (ctx.can_resume) {
		frm.add_custom_button(__("▶ Resume"), () => {
			frappe.confirm(
				__("Resume this Purchase Order? Approvals and downstream documents will be unblocked."),
				() => _call_action(frm, "resume_po", { docname: frm.doc.name })
			);
		}, null).addClass("btn-success bbf-approval-btn");
	}

	// v2.72.0 — creator recalls a pending PO to edit it, then uses Resubmit. Full page
	// reload, not reload_doc: the pending-state field locks survive reload_doc.
	if (ctx.can_callback) {
		frm.add_custom_button(__("Callback"), () => {
			frappe.prompt(
				{ fieldtype: "Small Text", fieldname: "reason", label: __("What needs fixing?"), reqd: 1 },
				(values) => frappe.call({
					method: "trustbit_ethanol.ts_gate_entry.ts_po_approval.callback_po",
					args: { docname: frm.doc.name, reason: values.reason },
					freeze: true,
					callback: () => window.location.reload(),
				}),
				__("Call back this PO for editing?"),
				__("Callback")
			);
		}, null).addClass("bbf-approval-btn");
	}

	if (ctx.can_resubmit) {
		frm.add_custom_button(__("Resubmit for Approval"), () => {
			if (frm.is_dirty()) {
				frappe.confirm(
					__("You have unsaved changes. Save first, then resubmit?"),
					() => {
						frm.save().then(() => {
							frappe.confirm(
								__("Resubmit this PO for approval? It will restart from the first step."),
								() => _with_wo_stock_ack(ctx, (ack) => _call_action(frm, "resubmit_document", { doctype: "Purchase Order", docname: frm.doc.name, mode: "restart", ...ack }))
							);
						});
					}
				);
				return;
			}
			frappe.confirm(
				__("Resubmit this PO for approval? It will restart from the first step."),
				() => _with_wo_stock_ack(ctx, (ack) => _call_action(frm, "resubmit_document", { doctype: "Purchase Order", docname: frm.doc.name, mode: "restart", ...ack }))
			);
		}, null).addClass("btn-primary bbf-approval-btn");
	}
}

function _show_comment_dialog(frm, title, callback) {
	const d = new frappe.ui.Dialog({
		title: __(title),
		fields: [
			{ fieldtype: "Small Text", fieldname: "comment", label: __("Comment (optional)") }
		],
		primary_action_label: __("Confirm"),
		primary_action(values) {
			d.hide();
			callback(values.comment || "");
		}
	});
	d.show();
}

function _show_revise_dialog(frm) {
	const d = new frappe.ui.Dialog({
		title: __("Revise PO"),
		fields: [
			{ fieldtype: "Small Text", fieldname: "reason", label: __("Reason for Revision"), reqd: 1 },
			{ fieldtype: "Small Text", fieldname: "comment", label: __("Additional Comment (optional)") }
		],
		primary_action_label: __("Send for Revision"),
		primary_action(values) {
			d.hide();
			_call_action(frm, "revise_document", {
				doctype: "Purchase Order", docname: frm.doc.name,
				reason: values.reason, comment: values.comment || ""
			});
		}
	});
	d.show();
}

function _show_reject_dialog(frm) {
	const d = new frappe.ui.Dialog({
		title: __("Reject PO"),
		fields: [
			{ fieldtype: "Small Text", fieldname: "reason", label: __("Reason for Rejection"), reqd: 1 },
			{ fieldtype: "Small Text", fieldname: "comment", label: __("Additional Comment (optional)") }
		],
		primary_action_label: __("Reject"),
		primary_action(values) {
			d.hide();
			_call_action(frm, "reject_document", {
				doctype: "Purchase Order", docname: frm.doc.name,
				reason: values.reason, comment: values.comment || ""
			});
		}
	});
	d.show();
}

// 19 Nov 2026 — stock item on a Work Order PO: red banner + must-tick before Submit/Resubmit
function _wo_stock_rows_html(rows) {
	const esc = frappe.utils.escape_html;
	return rows.map(r => `Row ${cint(r.idx)}: <b>${esc(r.item_code)}</b> — ${esc(r.item_name)}`).join("<br>");
}

function _render_wo_stock_banner(frm, ctx) {
	$(frm.page.wrapper).find('.ts-banner[data-key="wo-stock"]').remove();
	const rows = ctx.wo_stock_rows || [];
	if (!rows.length) return;
	_show_ts_po_banner(frm, "wo-stock",
		`<div style="font-size:14px;font-weight:700;color:#b91c1c">⚠ Work Order mein STOCK ITEM hai — service item lagayein. / Stock item on a Work Order — use a service item.</div>
		<div style="margin-top:4px">${_wo_stock_rows_html(rows)}</div>`,
		"#fee2e2", "#dc2626");
}

function _with_wo_stock_ack(ctx, proceed) {
	const rows = (ctx && ctx.wo_stock_rows) || [];
	if (!rows.length) return proceed({});
	const d = new frappe.ui.Dialog({
		title: __("⚠ Stock Item on Work Order"),
		fields: [
			{ fieldtype: "HTML", options: `<div style="background:#dc2626;color:#fff;padding:10px 14px;border-radius:6px;font-weight:700">
				⚠ Yeh SERVICE PO hai — stock item galat hai!<br>⚠ This is a SERVICE PO — a stock item is wrong here!</div>
				<div style="margin:10px 0">${_wo_stock_rows_html(rows)}</div>` },
			{ fieldtype: "Check", fieldname: "ack",
				label: __("Main samajhta hoon yeh stock item hai / I understand this is a stock item"),
				onchange() { d.get_primary_btn().prop("disabled", !d.get_value("ack")); } },
		],
		primary_action_label: __("Submit anyway"),
		primary_action(v) {
			if (!v.ack) return;
			d.hide();
			proceed({ ack_wo_stock: 1 });
		},
	});
	d.show();
	d.get_primary_btn().prop("disabled", true);
}

function _call_action(frm, method, args) {
	frappe.call({
		method: `trustbit_ethanol.ts_gate_entry.ts_po_approval.${method}`,
		args,
		freeze: true,
		freeze_message: __("Processing..."),
		callback(r) {
			const reload = frm.reload_doc();
			// The reload above issues a getdoc whose response runs frappe.hide_msgprint()
			// (Frappe request cleanup), which would flash-dismiss any warning this action
			// queued server-side (e.g. budget / MR-variance). Re-surface the server messages
			// once the reload has settled so the user actually sees them.
			let msgs = null;
			if (r && r._server_messages) {
				try { msgs = JSON.parse(r._server_messages); } catch (e) { msgs = null; }
			}
			if (msgs && msgs.length) {
				const reshow = () => setTimeout(() => frappe.msgprint(msgs), 100);
				if (reload && typeof reload.then === "function") { reload.then(reshow); }
				else { setTimeout(reshow, 1200); }
			}
		},
		error() { frm.reload_doc(); }
	});
}

function _load_budget_indicator(frm) {
	if (frm.is_new() || !frm.doc.cost_center) return;

	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_budget.check_budget_for_po",
		args: { docname: frm.doc.name },
		callback(r) {
			if (!r.message) return;
			const b = r.message;

			// Remove old indicator
			$(frm.fields_dict.ts_approval_section?.wrapper || frm.page.wrapper)
				.find(".bbf-budget-indicator").remove();

			if (b.status === "no_cc" || b.status === "no_budget") return;

			const colors = { green: "#10b981", yellow: "#f59e0b", red: "#ef4444" };
			const bgColors = { green: "#d1fae5", yellow: "#fef3c7", red: "#fee2e2" };
			const borderColors = { green: "#6ee7b7", yellow: "#fcd34d", red: "#fca5a5" };
			const color = colors[b.color] || colors.green;
			const bg = bgColors[b.color] || bgColors.green;
			const border = borderColors[b.color] || borderColors.green;

			let html = `<div class="bbf-budget-indicator" style="padding: 10px 15px; margin: 8px 0; background: ${bg}; border: 1px solid ${border}; border-radius: 8px; font-size: 12px;">`;
			html += `<div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">`;

			// Budget bar
			const pct = Math.min(b.utilization_pct || 0, 100);
			html += `<div style="flex: 1; min-width: 200px;">`;
			html += `<div style="display: flex; justify-content: space-between; margin-bottom: 4px;">`;
			html += `<span style="font-weight: 600; color: ${color};">Budget: ${frappe.utils.escape_html(b.cost_center)}${b.fiscal_year ? ` <span style="font-weight:500;opacity:0.8;">· FY ${frappe.utils.escape_html(b.fiscal_year)}</span>` : ""}</span>`;
			html += `<span style="font-weight: 600; color: ${color};">${b.utilization_pct}% used</span>`;
			html += `</div>`;
			html += `<div style="height: 8px; background: #e5e7eb; border-radius: 4px; overflow: hidden;">`;
			html += `<div style="height: 100%; width: ${pct}%; background: ${color}; border-radius: 4px;"></div>`;
			html += `</div>`;
			html += `</div>`;

			// Numbers
			html += `<div style="display: flex; gap: 15px; font-size: 11px; color: #374151;">`;
			html += `<div><strong>Annual:</strong> ${format_currency(b.annual_budget)}</div>`;
			html += `<div><strong>Committed:</strong> ${format_currency(b.committed)}</div>`;
			html += `<div><strong>Spent:</strong> ${format_currency(b.actual_spent)}</div>`;
			html += `<div style="font-weight: 700; color: ${color};"><strong>Available:</strong> ${format_currency(b.available)}</div>`;
			html += `</div>`;

			html += `</div>`;

			if (b.status === "exceeded") {
				html += `<div style="margin-top: 6px; padding: 6px 10px; background: #fef2f2; border-radius: 4px; color: #991b1b; font-size: 11px; font-weight: 600;">`;
				html += `⚠ Budget exceeded by ${format_currency(b.shortfall)}. PO submission will be blocked. CEO can override during approval.`;
				html += `</div>`;
			}

			html += `</div>`;

			const $section = $(frm.fields_dict.ts_approval_section?.wrapper);
			if ($section.length) {
				$section.find(".bbf-budget-indicator").remove();
				$section.prepend(html);
			}
		},
		error() {} // Silent fail
	});
}

// v2.29.2 — MIRROR of mr_approval.js _check_cc_budget — keep in sync.
// Monthly Budget Status banner under the Cost Center field (informational only,
// no block). Same read-only endpoint the MR form uses; works on new AND saved POs.
function _check_cc_budget_po(frm) {
	if (!frm.doc.cost_center) return;

	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_budget.get_cc_budget_status",
		args: { cost_center: frm.doc.cost_center },
		callback(r) {
			// Remove old budget banner
			$(frm.page.wrapper).find(".bbf-budget-banner").remove();

			if (!r.message || !r.message.has_budget) return;

			const d = r.message;
			const pct = d.budget_monthly > 0 ? (d.used / d.budget_monthly * 100) : 0;

			let color, icon, status_text;
			if (d.used > d.budget_monthly) {
				color = "#ef4444"; icon = "⛔"; status_text = "EXCEEDED";
			} else if (pct > 80) {
				color = "#f59e0b"; icon = "⚠️"; status_text = "Nearing Limit";
			} else {
				color = "#10b981"; icon = "✅"; status_text = "Within Budget";
			}

			const fmt = (v) => "₹" + Math.round(v).toLocaleString("en-IN");

			const html = `
				<div class="bbf-budget-banner" style="
					background: ${d.used > d.budget_monthly ? '#fef2f2' : pct > 80 ? '#fffbeb' : '#ecfdf5'};
					border: 1px solid ${color};
					border-radius: 8px;
					padding: 10px 16px;
					margin: 8px 0;
					font-size: 12px;
				">
					<div style="font-weight:bold;color:${color};margin-bottom:4px;">
						${icon} Budget Status: ${status_text} — FY ${frappe.utils.escape_html(d.fiscal_year || "—")} · ${frappe.utils.escape_html(d.month_name)}
					</div>
					<table style="border:none;width:100%;font-size:11px;">
						<tr>
							<td style="border:none;padding:2px 8px;">Monthly Budget: <strong>${fmt(d.budget_monthly)}</strong></td>
							<td style="border:none;padding:2px 8px;">Used (PO committed): <strong style="color:${pct > 100 ? '#ef4444' : '#374151'}">${fmt(d.used_excl_gst != null ? d.used_excl_gst : d.used)}</strong>${d.used_excl_gst != null ? ` <span style="opacity:0.75;">(${fmt(d.used)} With GST)</span>` : ""}</td>
							<td style="border:none;padding:2px 8px;">Remaining: <strong style="color:${d.remaining < 0 ? '#ef4444' : '#10b981'}">${fmt(d.remaining)}</strong></td>
							<td style="border:none;padding:2px 8px;">Utilization: <strong>${pct.toFixed(1)}%</strong></td>
						</tr>
					</table>
				</div>`;

			// Insert after cost_center field
			const $cc_field = $(frm.fields_dict.cost_center?.wrapper);
			if ($cc_field.length) {
				$cc_field.after(html);
			}
		}
	});
}

function _lock_fields(frm, ctx) {
	// Lock PO fields during approval and after terminal states
	const status = ctx.status || "";
	const should_lock = ctx.is_pending || status.startsWith("Awaiting") || status === "Rejected" || status === "Approved";
	// NOTE: "Revised" intentionally excluded — creator must edit items before resubmitting (Lesson 81)
	if (!should_lock) return;

	// v2.8.12 — CEO + MD get unrestricted field access on unsubmitted docs.
	// Server-side before_save is the source of truth; Python re-checks roles.
	if (frm.doc.docstatus === 0 && typeof window.ts_is_executive_override_user === "function"
		&& window.ts_is_executive_override_user()) {
		return;
	}

	const fields_to_lock = [
		"supplier", "supplier_name", "schedule_date", "transaction_date",
		"currency", "buying_price_list", "price_list_currency",
		"plc_conversion_rate", "conversion_rate",
		"apply_discount_on", "additional_discount_percentage", "discount_amount",
		"items", "taxes", "pricing_rules",
		"tc_name", "terms",
		"payment_schedule", "payment_terms_template",
		"cost_center",
	];

	fields_to_lock.forEach(f => {
		frm.set_df_property(f, "read_only", 1);
	});
}

function _render_timeline(frm) {
	// Remove old timeline
	$(frm.fields_dict.ts_approval_log_section?.wrapper).find(".bbf-timeline").remove();

	const logs = frm.doc.ts_approval_log || [];
	if (!logs.length) return;

	let html = '<div class="bbf-timeline" style="padding: 10px 0;">';

	// Reverse to show newest first
	const sorted_logs = [...logs].sort((a, b) => {
		return new Date(b.action_date) - new Date(a.action_date);
	});

	sorted_logs.forEach(log => {
		const colors = {
			"Submitted": "#3b82f6",
			"Reviewed": "#3b82f6",
			"Forwarded": "#8b5cf6",
			"Approved": "#10b981",
			"Final Approved": "#10b981",
			"Sent to MD": "#f59e0b",
			"Revised": "#f97316",
			"Rejected": "#ef4444",
			"Resubmitted": "#6366f1",
			"Held": "#f97316",
			"Resumed": "#10b981",
		};
		const color = colors[log.action] || "#6b7280";
		const date = log.action_date ? frappe.datetime.str_to_user(log.action_date) : "";

		html += `<div style="display: flex; align-items: flex-start; margin-bottom: 8px;">`;
		html += `<div style="width: 10px; height: 10px; border-radius: 50%; background: ${color}; margin-top: 5px; margin-right: 10px; flex-shrink: 0;"></div>`;
		html += `<div style="flex: 1;">`;
		html += `<div style="font-size: 12px;"><strong style="color: ${color};">${frappe.utils.escape_html(log.action)}</strong>`;
		html += ` by ${frappe.utils.escape_html(log.action_by_name || log.action_by || "System")}`;
		if (log.action_by_role) html += ` <span style="color: #9ca3af;">(${frappe.utils.escape_html(log.action_by_role)})</span>`;
		html += `</div>`;
		html += `<div style="font-size: 11px; color: #9ca3af;">${frappe.utils.escape_html(log.from_state || "")} → ${frappe.utils.escape_html(log.to_state || "")}</div>`;
		if (log.comment) {
			html += `<div style="font-size: 11px; color: #6b7280; margin-top: 2px;">${frappe.utils.escape_html(log.comment)}</div>`;
		}
		html += `<div style="font-size: 10px; color: #d1d5db;">${frappe.utils.escape_html(date)}</div>`;
		html += `</div></div>`;
	});

	html += '</div>';

	const $section = $(frm.fields_dict.ts_approval_log_section?.wrapper);
	if ($section.length) {
		$section.prepend(html);
	}
}

/* ── Delivery Lifecycle Tracker ─────────────────────────────────────── */

function _ts_clear_stale_lifecycle_ui(frm) {
	// Remove the injected delivery-chain DOM (siblings of the form layout) and
	// empty the Stats-tab HTML field, so a form recycled for a New doc starts
	// clean instead of showing the previous PO's deliveries. Same selectors as
	// the cleanup at the top of _render_lifecycle().
	$(frm.page.wrapper).find(".bbf-lifecycle-tracker, .bbf-lifecycle-badge").remove();
	const $stats = frm.fields_dict.po_stats_html && frm.fields_dict.po_stats_html.$wrapper;
	if ($stats && $stats.length) $stats.empty();
}

function _ts_add_deliveries_button(frm) {
	// Deliveries only exist against a submitted PO (a Token / Gate Entry links to it).
	if (frm.doc.docstatus < 1) return;
	frm.add_custom_button(__("🚚 Deliveries"), () => _ts_show_deliveries_dialog(frm));
}

function _ts_show_deliveries_dialog(frm) {
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.api.get_po_lifecycle",
		args: { po_name: frm.doc.name },
		freeze: true,
		freeze_message: __("Loading deliveries…"),
		callback(r) {
			const data = r.message || {};
			const deliveries = data.deliveries || [];
			const d = new frappe.ui.Dialog({
				title: __("Deliveries — {0}", [frm.doc.name]),
				size: "large",
				primary_action_label: __("Close"),
				primary_action() { d.hide(); },
			});
			// Reuse the existing tracker renderer (it escapes its own values).
			const body = deliveries.length
				? _build_lifecycle_tracker_html(data)
				: `<div style="padding: 28px; text-align: center; color: #94a3b8; font-style: italic;">${__("No deliveries yet for this Purchase Order.")}</div>`;
			d.$body.html(body);
			d.show();
		},
		error() {
			frappe.msgprint({ title: __("Deliveries"), message: __("Could not load deliveries for this PO."), indicator: "red" });
		},
	});
}

function _load_lifecycle_tracker(frm) {
	// Only for submitted/cancelled POs (deliveries require submitted PO)
	if (frm.doc.docstatus < 1) return;

	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.api.get_po_lifecycle",
		args: { po_name: frm.doc.name },
		callback(r) {
			if (!r.message) return;
			_render_lifecycle(frm, r.message);
		},
		error() {} // Silent fail
	});
}

function _render_lifecycle(frm, data) {
	$(frm.page.wrapper).find(".bbf-lifecycle-tracker").remove();
	$(frm.page.wrapper).find(".bbf-lifecycle-badge").remove();

	const deliveries = data.deliveries || [];
	if (!deliveries.length) {
		// v2.8.7: even with zero deliveries, clear the Stats tab HTML if present
		_render_stats_tab_placeholder(frm, 0);
		return;
	}

	// v2.8.7: threshold-based rendering.
	// - count ≤ threshold: render full tracker inline on main form (UNCHANGED legacy behavior)
	// - count >  threshold: render compact badge on main form + full tracker inside Stats tab
	const threshold = data.stats_threshold || 5;
	const count = deliveries.length;
	const useStatsTab = count > threshold;

	if (useStatsTab) {
		_render_lifecycle_badge(frm, deliveries);
		_render_stats_tab_full(frm, data);
		return;
	}

	// Legacy inline rendering continues below for ≤ threshold (preserves v2.7+ behavior).
	_render_stats_tab_placeholder(frm, count);
	_render_lifecycle_inline(frm, data);
}

function _render_lifecycle_badge(frm, deliveries) {
	// v2.8.7: compact badge for >threshold POs — replaces the long inline tracker.
	const count = deliveries.length;
	const exited = deliveries.filter(d =>
		d.token_status === "Exited" ||
		d.token_status === "Campus Exited" ||
		d.token_status === "GRN Created"
	).length;
	const active = count - exited;

	let html = '<div class="bbf-lifecycle-badge" style="margin: 10px 15px 15px; padding: 12px 15px; border: 1px solid #e2e8f0; border-radius: 10px; background: #f0f9ff; display: flex; justify-content: space-between; align-items: center; gap: 10px;">';
	html += '<div style="display: flex; align-items: center; gap: 12px;">';
	html += `<div style="font-size: 20px; font-weight: 700; color: #1d4ed8;">${count}</div>`;
	html += '<div>';
	html += '<div style="font-weight: 600; font-size: 13px; color: #0f172a;">Deliveries</div>';
	let summary = [];
	if (exited) summary.push(`<span style="color: #10b981;">${exited} completed</span>`);
	if (active) summary.push(`<span style="color: #f59e0b;">${active} in progress</span>`);
	html += `<div style="font-size: 11px; color: #64748b;">${summary.join(" &middot; ") || "&nbsp;"}</div>`;
	html += '</div></div>';
	html += '<a class="bbf-lc-stats-jump" href="javascript:void(0)" style="font-size: 12px; color: #1d4ed8; text-decoration: none; font-weight: 600;">See all in Stats tab &rarr;</a>';
	html += '</div>';

	const $layout = $(frm.layout.wrapper);
	if ($layout.length) {
		$layout.before(html);
	}

	// Wire "See all in Stats tab" — v2.8.7.1: use Frappe v15 tab instance API.
	// frm.layout.tabs is an array of tab objects each with .df.fieldname + .set_active().
	// Previous version used frm.set_active_tab("stats_tab") which expects a tab instance,
	// not a string, so silently did nothing.
	$(frm.page.wrapper).find(".bbf-lc-stats-jump").off("click").on("click", function (e) {
		e.preventDefault();
		let switched = false;

		// Primary: Frappe v15 tab instance API
		if (frm.layout && Array.isArray(frm.layout.tabs)) {
			const tab = frm.layout.tabs.find(t => t && t.df && t.df.fieldname === "stats_tab");
			if (tab && typeof tab.set_active === "function") {
				tab.set_active();
				switched = true;
			}
		}

		// Fallback: click the Bootstrap tab anchor directly
		if (!switched) {
			const $tab_link = $(frm.$wrapper || frm.wrapper).find('.form-tabs-list a[data-fieldname="stats_tab"]').first();
			if ($tab_link.length) {
				$tab_link.tab ? $tab_link.tab("show") : $tab_link.trigger("click");
			}
		}
	});
}

function _render_stats_tab_full(frm, data) {
	// v2.8.7: render summary stats + full lifecycle tracker inside Stats tab HTML field.
	const $html = frm.fields_dict.po_stats_html && frm.fields_dict.po_stats_html.$wrapper;
	if (!$html || !$html.length) return;

	const deliveries = data.deliveries || [];
	const count = deliveries.length;
	const statusCounts = {};
	let totalNetKg = 0;
	deliveries.forEach(d => {
		const s = d.token_status || "Unknown";
		statusCounts[s] = (statusCounts[s] || 0) + 1;
		const wb = d.docs && d.docs.weighbridge;
		if (wb && wb.net_weight) totalNetKg += parseFloat(wb.net_weight) || 0;
	});

	// Stats summary card
	let summary = '<div style="padding: 15px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; margin-bottom: 15px;">';
	summary += '<div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">';
	summary += '<div style="font-weight: 700; font-size: 14px; color: #0f172a;">PO Delivery Statistics</div>';
	summary += `<div style="font-size: 12px; color: #64748b;">Threshold: ${data.stats_threshold} (configurable in TS Settings)</div>`;
	summary += '</div>';
	summary += '<div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px;">';
	summary += _lc_stat_cell("Total Deliveries", count, "#1d4ed8");
	summary += _lc_stat_cell("Total Net Weight", _lc_fmt_wt(totalNetKg), "#10b981");
	Object.keys(statusCounts).sort().forEach(s => {
		summary += _lc_stat_cell(s, statusCounts[s], _lc_status_color(s).text);
	});
	summary += '</div>';
	summary += '</div>';

	$html.html(summary);

	// Reuse the existing tracker renderer but inject INTO the Stats tab HTML field
	// instead of before frm.layout.wrapper. Build the same markup as legacy path.
	const trackerHtml = _build_lifecycle_tracker_html(data);
	$html.append(trackerHtml);
}

function _render_stats_tab_placeholder(frm, count) {
	const $html = frm.fields_dict.po_stats_html && frm.fields_dict.po_stats_html.$wrapper;
	if (!$html || !$html.length) return;
	const msg = count === 0
		? "No deliveries yet for this Purchase Order."
		: `This PO has ${count} delivery(ies) — shown on the main form (below threshold).`;
	$html.html(`<div style="padding: 20px; text-align: center; color: #94a3b8; font-style: italic;">${msg}</div>`);
}

function _lc_stat_cell(label, value, color) {
	return `<div style="padding: 10px; background: white; border: 1px solid #e2e8f0; border-radius: 6px;">`
		+ `<div style="font-size: 11px; color: #94a3b8; text-transform: uppercase;">${_lc_esc(label)}</div>`
		+ `<div style="font-size: 16px; font-weight: 700; color: ${color}; margin-top: 3px;">${value}</div>`
		+ `</div>`;
}

function _render_lifecycle_inline(frm, data) {
	// Inline path (≤ threshold): original v2.7 behavior preserved.
	const trackerHtml = _build_lifecycle_tracker_html(data);
	const $layout = $(frm.layout.wrapper);
	if ($layout.length) {
		$layout.before(trackerHtml);
	}
}

function _build_lifecycle_tracker_html(data) {
	const deliveries = data.deliveries || [];
	if (!deliveries.length) return "";

	// Inject pulse animation for lifecycle (amber)
	if (!document.getElementById("bbf-lifecycle-pulse-style")) {
		const style = document.createElement("style");
		style.id = "bbf-lifecycle-pulse-style";
		style.textContent = `
			@keyframes bbf-lc-pulse {
				0%, 100% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0.4); }
				50% { box-shadow: 0 0 0 6px rgba(245, 158, 11, 0); }
			}
		`;
		document.head.appendChild(style);
	}

	const exited = deliveries.filter(d => d.token_status === "Exited").length;
	const active = deliveries.length - exited;

	let html = '<div class="bbf-lifecycle-tracker" style="margin: 10px 15px 15px; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden; background: white;">';

	// Header
	html += '<div style="padding: 10px 15px; background: #f0f9ff; border-bottom: 1px solid #e2e8f0; display: flex; justify-content: space-between; align-items: center;">';
	html += `<div style="font-weight: 700; font-size: 13px; color: #0f172a;">Deliveries <span style="font-weight: 400; color: #64748b; font-size: 12px;">(${deliveries.length})</span></div>`;
	if (deliveries.length > 0) {
		let summary = [];
		if (exited) summary.push(`<span style="color: #10b981;">${exited} completed</span>`);
		if (active) summary.push(`<span style="color: #f59e0b;">${active} in progress</span>`);
		html += `<div style="font-size: 11px; color: #64748b;">${summary.join(" &middot; ")}</div>`;
	}
	html += "</div>";

	deliveries.forEach((d, idx) => {
		const isLast = idx === deliveries.length - 1;
		html += `<div style="padding: 14px 15px; ${!isLast ? "border-bottom: 1px solid #f1f5f9;" : ""}">`;

		// Row 1: Token + Vehicle | Status + Date
		html += '<div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">';
		html += '<div style="display: flex; align-items: center; gap: 10px;">';
		html += `<a href="/app/bbf-token/${encodeURIComponent(d.token)}" style="font-weight: 700; font-size: 13px; color: #1d4ed8; text-decoration: none;">${_lc_esc(d.token_number)}</a>`;
		if (d.vehicle_number) {
			html += `<span style="font-size: 12px; color: #475569; background: #f1f5f9; padding: 1px 8px; border-radius: 4px;">${_lc_esc(d.vehicle_number)}</span>`;
		}
		html += "</div>";
		html += '<div style="display: flex; align-items: center; gap: 8px;">';
		const sc = _lc_status_color(d.token_status);
		html += `<span style="font-size: 11px; padding: 2px 10px; border-radius: 12px; background: ${sc.bg}; color: ${sc.text}; font-weight: 600;">${_lc_esc(d.token_status)}</span>`;
		if (d.entry_date) {
			html += `<span style="font-size: 11px; color: #94a3b8;">${_lc_esc(d.entry_date)}</span>`;
		}
		html += "</div></div>";

		// Row 2: Flow type + Weight summary
		html += '<div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">';
		html += `<span style="font-size: 11px; color: #94a3b8;">${_lc_esc(d.stock_direction)} &middot; ${_lc_esc(d.material_flow)}</span>`;
		const wb = d.docs.weighbridge;
		if (wb && (wb.gross_weight || wb.tare_weight)) {
			html += '<span style="font-size: 11px; color: #64748b;">';
			if (wb.gross_weight) html += `Gross: ${_lc_fmt_wt(wb.gross_weight)}`;
			if (wb.tare_weight) html += ` | Tare: ${_lc_fmt_wt(wb.tare_weight)}`;
			if (wb.net_weight) html += ` | <strong>Net: ${_lc_fmt_wt(wb.net_weight)}</strong>`;
			html += "</span>";
		}
		html += "</div>";

		// Row 3: Progress stepper
		html += '<div style="display: flex; align-items: center; margin: 12px 0 10px; padding: 0 5px;">';
		d.steps.forEach((step, si) => {
			let cc = "#d1d5db", content = si + 1, lc = "#94a3b8", pulse = "";
			if (step.status === "done") {
				cc = "#10b981"; content = "&#10003;"; lc = "#10b981";
			} else if (step.status === "current") {
				cc = "#f59e0b"; pulse = "animation: bbf-lc-pulse 2s infinite;"; lc = "#f59e0b";
			}

			html += '<div style="display: flex; flex-direction: column; align-items: center; flex: 1; min-width: 0;">';
			html += `<div style="width: 26px; height: 26px; border-radius: 50%; background: ${cc}; color: white; display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 10px; ${pulse}">${content}</div>`;
			html += `<div style="font-size: 9px; color: ${lc}; margin-top: 3px; text-align: center; font-weight: 500;">${_lc_esc(step.short)}</div>`;
			html += "</div>";

			if (si < d.steps.length - 1) {
				const lineColor = step.status === "done" ? "#10b981" : "#e5e7eb";
				html += `<div style="flex: 0.5; height: 2px; border-top: 2px solid ${lineColor}; margin-bottom: 16px;"></div>`;
			}
		});
		html += "</div>";

		// Row 4: Document links
		html += '<div style="display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 11px; padding-top: 6px; border-top: 1px solid #f1f5f9;">';
		const links = _lc_get_doc_links(d);
		links.forEach(dl => {
			if (dl.doc) {
				const url = `/app/${_lc_slug(dl.dt)}/${encodeURIComponent(dl.doc.name)}`;
				html += `<span><span style="color: #94a3b8;">${dl.label}:</span> <a href="${url}" style="color: #1d4ed8; text-decoration: none; font-weight: 500;">${_lc_esc(dl.doc.name)}</a>`;
				if (dl.doc.status) {
					html += ` <span style="color: ${_lc_doc_status_color(dl.doc.status)}; font-size: 10px;">(${_lc_esc(dl.doc.status)})</span>`;
				}
				html += "</span>";
			} else {
				html += `<span style="color: #d1d5db;">${dl.label}: &mdash;</span>`;
			}
		});
		html += "</div>";

		html += "</div>"; // end delivery card
	});

	html += "</div>"; // end tracker

	// v2.8.7: return built HTML for caller to decide insertion point
	// (inline before frm.layout.wrapper for ≤threshold, or inside Stats tab for >threshold).
	return html;
}

function _lc_esc(v) {
	return frappe.utils.escape_html(v || "");
}

function _lc_fmt_wt(val) {
	if (!val) return "&mdash;";
	return parseFloat(val).toLocaleString("en-IN", { maximumFractionDigits: 2 }) + " KG";
}

function _lc_slug(doctype) {
	return doctype.toLowerCase().replace(/ /g, "-");
}

function _lc_status_color(status) {
	if (status === "Exited") return { bg: "#d1fae5", text: "#065f46" };
	if (status === "GRN Created" || status === "Dispatch Ready") return { bg: "#dcfce7", text: "#166534" };
	if (status === "Token Generated") return { bg: "#f1f5f9", text: "#475569" };
	return { bg: "#fef3c7", text: "#92400e" };
}

function _lc_doc_status_color(status) {
	if (["Completed", "Approved", "Submitted"].includes(status)) return "#10b981";
	if (["Pending", "Pending Inspection", "Draft"].includes(status)) return "#f59e0b";
	if (["Rejected", "Cancelled"].includes(status)) return "#ef4444";
	return "#94a3b8";
}

function _lc_get_doc_links(d) {
	const docs = d.docs;
	const links = [
		{ label: "Gate Entry", dt: "TS Gate Entry", doc: docs.gate_entry },
	];

	if (d.material_flow === "Raw Material") {
		links.push({ label: "Weighbridge", dt: "TS Weighbridge Log", doc: docs.weighbridge });
		links.push({ label: "Quality", dt: "TS Quality Inspection", doc: docs.quality_inspection });
		links.push({ label: "Deduction", dt: "TS Deduction Sheet", doc: docs.deduction_sheet });
	} else {
		if (docs.weighbridge) {
			links.push({ label: "Weighbridge", dt: "TS Weighbridge Log", doc: docs.weighbridge });
		}
		if (docs.material_inspection) {
			links.push({ label: "Inspection", dt: "TS Material Inspection", doc: docs.material_inspection });
		}
	}

	if (d.stock_direction === "Stock OUT") {
		links.push({ label: "Delivery Note", dt: "Delivery Note", doc: docs.delivery_note });
	} else {
		links.push({ label: "GRN", dt: "Purchase Receipt", doc: docs.purchase_receipt });
	}

	return links;
}

function _force_po_grid_columns(frm) {
	try {
		["ts_delivery_location", "ts_item_remark"].forEach(fn => {
			let df = frappe.meta.get_docfield("Purchase Order Item", fn, frm.doc.name);
			if (df) {
				df.in_list_view = 1;
				df.columns = 2;
			}
		});

		const grid = frm.fields_dict.items?.grid;
		if (!grid) return;

		(grid.grid_rows || []).forEach(row => {
			(row.docfields || []).forEach(f => {
				if (["ts_delivery_location", "ts_item_remark"].includes(f.fieldname)) {
					f.in_list_view = 1;
					f.columns = 2;
				}
			});
		});

		grid.refresh();
	} catch(e) {}
}

// ═══════════════════════════════════════════════════════════
//  CUSTOM PRINT BUTTON — Direct PDF download (bypasses Frappe print preview)
// ═══════════════════════════════════════════════════════════

function _ts_add_print_button(frm, default_format) {
	// Hide ONLY Frappe's print icon (the printer button in toolbar)
	setTimeout(() => {
		// Target specifically the print icon button — not other buttons
		frm.page.wrapper.find('.btn[data-original-title="Print"], .btn-print-preview, a[title="Print"]').hide();
		// Hide "Print" from menu (... dropdown) — match exact text only
		frm.page.menu_btn_group.find('.dropdown-item').each(function() {
			if ($(this).text().trim() === "Print") $(this).hide();
		});
	}, 500);

	// Add our custom Print button as standalone (not inside Actions)
	frm.add_custom_button(__("🖨 Print PDF"), () => {
		// v2.9.8.31: BBPL Purchase Order added as the new default per-PDF-mockup format.
		const formats = ["BBPL Purchase Order", "Store Purchase Order Format", "Work Order Format", "TS Purchase Order", "TS Purchase Order (Clean)"];

		frappe.prompt({
			fieldtype: "Select",
			label: "Print Format",
			fieldname: "format",
			options: formats.join("\n"),
			default: default_format || formats[0],
			reqd: 1,
		}, (values) => {
			_ts_download_pdf(frm, values.format);
		}, __("Select Print Format"), __("Download PDF"));
	});
}

function _ts_download_pdf(frm, format) {
	const url = `/api/method/frappe.utils.print_format.download_pdf?doctype=${encodeURIComponent(frm.doc.doctype)}&name=${encodeURIComponent(frm.doc.name)}&format=${encodeURIComponent(format)}&no_letterhead=0`;
	window.open(url, "_blank");
}

// ─────────────────────────────────────────────────────────────────────────
// v2.9.0 Phase 3 Day 3 — PO Deduction Terms helpers
// ─────────────────────────────────────────────────────────────────────────

/**
 * Filter the Deduction Template Link dropdown to active masters only.
 * Plan v4 Gap 1 — only active masters should be selectable.
 */
function _ts_setup_deduction_template_query(frm) {
	if (!frm.fields_dict.ts_deduction_template) return; // seed not run yet
	frm.set_query("ts_deduction_template", () => ({
		filters: { is_active: 1 }
	}));
}

/**
 * When user picks (or changes / clears) the Deduction Template:
 *   - cleared    → reset ts_deduction_overrides + template_loaded=0
 *   - changed    → confirm replace if rows already populated, then refetch
 *   - first pick → fetch rows + populate child grid + flag template_loaded=1
 *
 * Server returns rounded-to-4-decimal default_rate (Plan v4 Gap 2). We never
 * pre-fill override_rate / override_rate_type / override_reason — those stay
 * blank for the user to fill in iff they want to override.
 */
function _ts_on_deduction_template_change(frm) {
	if (!frm.fields_dict.ts_deduction_template) return;

	const new_template = (frm.doc.ts_deduction_template || "").trim();
	const had_rows = (frm.doc.ts_deduction_overrides || []).length > 0;

	// Cleared selection — reset rows + flag.
	if (!new_template) {
		if (had_rows) {
			frm.clear_table("ts_deduction_overrides");
			frm.refresh_field("ts_deduction_overrides");
		}
		frm.set_value("ts_deduction_template_loaded", 0);
		return;
	}

	// If already loaded with rows from a different template, confirm replace.
	if (had_rows && frm.doc.ts_deduction_template_loaded) {
		frappe.confirm(
			__("Replace existing deduction rows with rows from <b>{0}</b>? Any local overrides will be lost.", [frappe.utils.escape_html(new_template)]),
			() => _ts_fetch_and_populate_template(frm, new_template),
			() => {
				// User cancelled — revert template selection back to previous loaded one.
				// We don't track previous explicitly; safest is to clear flag so they can re-pick.
				// Skipping revert here because Frappe doesn't easily support undo of Link change without tracking.
			}
		);
		return;
	}

	// First-time selection or empty rows — fetch + populate.
	_ts_fetch_and_populate_template(frm, new_template);
}

function _ts_fetch_and_populate_template(frm, template_name) {
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_deduction_master_api.get_template_rows",
		type: "POST",
		args: { template_name },
		freeze: true,
		freeze_message: __("Loading deduction template…"),
		callback(r) {
			if (!r.message) return;
			const data = r.message;
			if (!data.rows || data.rows.length === 0) {
				frappe.msgprint({
					title: __("Empty Template"),
					indicator: "orange",
					message: __("Template <b>{0}</b> has no active rows. Pick another template.", [frappe.utils.escape_html(template_name)]),
				});
				return;
			}

			// Wipe existing rows then add fresh.
			frm.clear_table("ts_deduction_overrides");
			data.rows.forEach((src) => {
				const child = frm.add_child("ts_deduction_overrides");
				child.deduction_code = src.deduction_code;
				child.deduction_label = src.deduction_label;
				child.default_rate = src.default_rate;
				child.default_rate_type = src.default_rate_type;
				// override_* fields intentionally left blank — user fills in iff overriding.
			});

			frm.set_value("ts_deduction_template_loaded", 1);
			frm.refresh_field("ts_deduction_overrides");

			frappe.show_alert({
				message: __("Loaded {0} deduction row(s) from <b>{1}</b> ({2})",
					[data.rows.length, frappe.utils.escape_html(template_name), frappe.utils.escape_html(data.category || "")]),
				indicator: "green",
			}, 4);
		},
		error(err) {
			// Permission / inactive / not-found errors come back as Frappe throws.
			// Frappe auto-shows the error dialog — nothing extra needed here.
		}
	});
}

/**
 * Show a small banner on PO form when backend silently fell back to the
 * category default Deduction Master (Plan v4 Gap 1, Approach B).
 *
 * The backend sets a transient flag during before_save which doesn't survive
 * the round-trip — but we infer the same condition client-side: if the doc
 * has a Grain item and template is now populated, but the user didn't pick
 * it themselves (template_loaded is still 0), it was the silent fallback.
 *
 * Kept lightweight — no DOM injection beyond a single dashboard alert that
 * Frappe garbage-collects when the form re-renders.
 */
function _ts_render_deduction_fallback_banner(frm) {
	if (!frm.fields_dict.ts_deduction_template) return;
	if (!frm.doc.ts_deduction_template) return;
	// Only show on saved drafts (after at least one save round-trip).
	if (frm.is_new()) return;
	if (frm.doc.docstatus !== 0) return;
	if (frm.doc.ts_deduction_template_loaded) return; // user-picked, not fallback

	frm.dashboard.add_comment(
		__("Deduction template <b>{0}</b> auto-applied (category default).", [frappe.utils.escape_html(frm.doc.ts_deduction_template)]),
		"blue",
		true
	);
}


// ═══════════════════════════════════════════════════════════
//  v2.10.0 — Linked Budget Override banner (PO side)
// ═══════════════════════════════════════════════════════════

function _render_po_budget_override_banner(frm) {
	if (frm.is_new()) return;
	if (!frm.doc.name) return;
	const showWhilePending = (frm.doc.ts_approval_status === "Pending Budget Override");
	const showAfterAction = !!frm.doc.ts_budget_override_ref;
	if (!showWhilePending && !showAfterAction) {
		$(frm.page.wrapper).find('.ts-banner[data-key="budget-override"]').remove();
		return;
	}
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_budget_override.get_budget_override_for_doc",
		args: { reference_doctype: "Purchase Order", reference_name: frm.doc.name },
		callback(r) {
			if (!r || !r.message) {
				$(frm.page.wrapper).find('.ts-banner[data-key="budget-override"]').remove();
				return;
			}
			_render_po_budget_override_banner_html(frm, r.message);
		},
	});
}

function _render_po_budget_override_banner_html(frm, ov) {
	const name = frappe.utils.escape_html(ov.name);
	const status = frappe.utils.escape_html(ov.status || "");
	let label, bgColor, borderColor, icon;
	if (status === "Pending CEO") {
		label = __("Awaiting CEO Budget Approval");
		bgColor = "#fffbeb"; borderColor = "#f59e0b"; icon = "⏸";
	} else if (status === "Approved") {
		label = __("Budget Override Approved");
		bgColor = "#ecfdf5"; borderColor = "#10b981"; icon = "✓";
	} else if (status === "Rejected") {
		label = __("Budget Override Rejected");
		bgColor = "#fef2f2"; borderColor = "#ef4444"; icon = "✗";
	} else if (status === "Cancelled") {
		label = __("Budget Override Cancelled");
		bgColor = "#f3f4f6"; borderColor = "#6b7280"; icon = "○";
	} else {
		return;
	}
	const comment = ov.ceo_comment ? frappe.utils.escape_html(ov.ceo_comment) : "";
	const commentLine = comment ? `<div style="margin-top:4px;color:#374151;font-size:11px;">${__("Comment")}: ${comment}</div>` : "";
	const html = `
		<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;">
			<div>
				<span style="color:${borderColor};font-weight:600;">${icon} ${frappe.utils.escape_html(label)}</span>
				— ${__("Linked Override")}:
				<a href="/app/ts-budget-override-approval/${name}" target="_blank" style="font-weight:500;">${name}</a>
				${commentLine}
			</div>
			<button class="btn btn-xs btn-default ts-po-budget-override-open">${__("Open Override")}</button>
		</div>`;
	// v2.10.0 ui-designer P1 fix: use shared _show_ts_banner_po helper
	// (mirror of mr_approval.js _show_ts_banner) so PO + MR banners share contract.
	_show_ts_banner_po(frm, "budget-override", html, bgColor, borderColor);
	$(frm.page.wrapper).find('.ts-banner[data-key="budget-override"] .ts-po-budget-override-open').off("click").on("click", () => {
		frappe.set_route("Form", "TS Budget Override Approval", ov.name);
	});
}


// ═══════════════════════════════════════════════════════════
//  v2.10.0 — TS Banner DOM helper (PO side)
//  MIRROR of mr_approval.js _show_ts_banner — keep in sync.
//  Per ui-designer P1 audit: PO previously inlined the same DOM
//  pattern in 3 places; now centralized here. If styling changes,
//  update BOTH this and mr_approval.js _show_ts_banner.
// ═══════════════════════════════════════════════════════════

function _show_ts_banner_po(frm, key, html, bgColor, borderColor) {
	// Remove old banner with same key (idempotent on form refresh)
	$(frm.page.wrapper).find(`.ts-banner[data-key="${key}"]`).remove();
	const banner = `<div class="ts-banner" data-key="${key}" style="
		padding: 8px 15px;
		margin: 0 15px 8px;
		background: ${bgColor};
		border-left: 3px solid ${borderColor};
		border-radius: 4px;
		font-size: 12px;
	">${html}</div>`;
	// .first() is load-bearing: v15 forms can carry SEVERAL .form-dashboard-section
	// nodes, and jQuery .after() on a multi-element set inserts one copy per node
	// (seen live on the Budget Override form: 5 duplicate banners).
	const $dashboard = $(frm.page.wrapper).find(".form-dashboard-section").first();
	if ($dashboard.length) {
		$dashboard.after(banner);
	}
}


// ═══════════════════════════════════════════════════════════
//  v2.28 — Executive Hold (CEO/MD, any stage)
// ═══════════════════════════════════════════════════════════

function _render_po_hold_banner(frm, ctx) {
	$(frm.page.wrapper).find('.ts-banner[data-key="po-hold"]').remove();
	if (!ctx.is_on_hold) return;
	const who = frappe.utils.escape_html(ctx.held_by || "");
	const reason = frappe.utils.escape_html(ctx.hold_reason || "");
	let html = `<b>⏸ ${__("This Purchase Order is On Hold")}</b>`;
	if (who) html += ` — ${__("held by {0}", [who])}`;
	if (reason) html += `<br><b>${__("Reason")}:</b> ${reason}`;
	html += `<br>${__("Approvals, Submit, and downstream documents (GRN / Invoice / Payment) are blocked until an executive Resumes it.")}`;
	_show_ts_banner_po(frm, "po-hold", html, "#fff7ed", "#f97316");
}

function _hide_native_hold_buttons(frm) {
	// ERPNext's own Status ▸ Hold / Resume drive the core update_status endpoint —
	// a competing hold path that does NOT set ts_po_on_hold, so nothing is actually
	// blocked by it. Remove them so only the executive Hold/Resume governs.
	// Close / Re-open are legitimate and deliberately left alone.
	//
	// v2.28.3: this MUST stay independent of the approval-context call. It used to
	// run as the last line of that async callback, so any early return (approval
	// kill-switch off, empty response) or a throw in an earlier renderer skipped it
	// and the native button survived — exactly what the user reported.
	if (frm.doc.docstatus !== 1) return;   // native Status group only exists on submitted POs
	frm.remove_custom_button(__("Hold"), __("Status"));

	// Native "Resume" is removed ONLY when OUR flag governs the hold. A PO put on
	// hold natively before this feature (status "On Hold", ts_po_on_hold = 0) must
	// keep its native Resume or it could never be released again.
	const ours = cint(frm.doc.ts_po_on_hold);
	if (ours) frm.remove_custom_button(__("Resume"), __("Status"));

	// Belt: neutralise the underlying handlers so a stale browser-cached button
	// (form scripts are client-cached) cannot still act. Cosmetic/UX only — the
	// real enforcement is server-side and keys on ts_po_on_hold, never on status.
	if (frm.cscript && !frm.cscript._bbf_hold_neutralised) {
		frm.cscript._bbf_hold_neutralised = true;
		frm.cscript.hold_purchase_order = function () {
			frappe.msgprint({
				title: __("Use the Executive Hold"),
				indicator: "orange",
				message: __("The standard Hold is disabled on Purchase Orders. Only CEO or MD can place a PO on hold, using the <b>⏸ Hold</b> button."),
			});
		};
		const _native_unhold = frm.cscript.unhold_purchase_order;
		frm.cscript.unhold_purchase_order = function () {
			if (cint(frm.doc.ts_po_on_hold)) {
				frappe.msgprint({
					title: __("Use the Executive Resume"),
					indicator: "orange",
					message: __("This PO is on executive hold. Only CEO or MD can release it, using the <b>▶ Resume</b> button."),
				});
				return;
			}
			// legacy native hold — let the standard flow clear it
			if (typeof _native_unhold === "function") return _native_unhold.apply(this, arguments);
		};
	}
}

// ═══════════════════════════════════════════════════════════
//  v2.30.1 — PO Type dropdown + Service-Request-capable MR mapper
// ═══════════════════════════════════════════════════════════

function _ts_sync_po_type(frm) {
	// Editable only while unsaved — the series freezes at first save (it is
	// set_only_once), so the label must freeze with it. NEVER write to a
	// saved doc: a set_value there would dirty the form (phantom "unsaved
	// changes"). Pre-feature POs are labelled from their NAME by
	// setup._align_po_type_with_name() at migrate, never from here.
	frm.set_df_property("ts_po_type", "read_only", frm.is_new() ? 0 : 1);
	if (!frm.is_new()) return;
	const type = (frm.doc.naming_series || "").startsWith("BBPL-WO")
		? "Work Order" : "Non-Work Order";
	if (frm.doc.ts_po_type !== type) {
		frm.set_value("ts_po_type", type);
	}
}

function _ts_replace_mr_mapper_button(frm) {
	// Re-add core's Get Items From ▸ Material Request with two changes: the
	// picker also lists Service Request MRs, and the mapper endpoint is ours
	// (ts_sr_to_po.map_mr_to_po — flips SR→Purchase around core's mapper and
	// stamps Work Order on the unsaved target). Ordering is safe either way:
	// this new-style handler runs BEFORE erpnext's old-style controller
	// refresh, and page.add_inner_button dedupes grouped buttons on label
	// WITHOUT rebinding the action — so the first add (ours) wins; if core
	// ever ran first, remove_custom_button clears it before we re-add.
	if (frm.doc.docstatus !== 0) return;
	frm.remove_custom_button(__("Material Request"), __("Get Items From"));
	frm.add_custom_button(
		__("Material Request"),
		function () {
			erpnext.utils.map_current_doc({
				method: "trustbit_ethanol.ts_gate_entry.ts_sr_to_po.map_mr_to_po",
				source_doctype: "Material Request",
				target: frm,
				setters: {
					schedule_date: undefined,
				},
				get_query_filters: {
					material_request_type: ["in", ["Purchase", "Service Request"]],
					docstatus: 1,
					status: ["!=", "Stopped"],
					per_ordered: ["<", 100],
					company: frm.doc.company,
				},
				allow_child_item_selection: true,
				child_fieldname: "items",
				child_columns: ["item_code", "item_name", "qty", "ordered_qty"],
			});
		},
		__("Get Items From")
	);
}

// v2.84.4 — the Project box (ts_project) lists only projects of the form's
// company (same filter ERPNext puts on the hidden native `project`); a project
// of another company is cleared when the company changes.
function _ts_project_company_query(frm) {
	frm.set_query("ts_project", (doc) => ({ filters: { company: doc.company } }));
}
function _ts_clear_foreign_project(frm) {
	const p = frm.doc.ts_project;
	if (!p || !frm.doc.company) return;
	frappe.db.get_value("Project", p, "company").then((r) => {
		const c = r && r.message && r.message.company;
		if (c && c !== frm.doc.company && frm.doc.ts_project === p) {
			frm.set_value("ts_project", null);
			frappe.show_alert({ message: __("Project {0} belongs to another company and was cleared.", [p]), indicator: "orange" });
		}
	});
}
