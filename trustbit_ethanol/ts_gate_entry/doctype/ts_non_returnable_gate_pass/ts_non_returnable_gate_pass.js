// Copyright (c) 2026, Trustbit Software and contributors
// TS Non Returnable Gate Pass — form UX (v2.50.0, Phase N1: approval half).
//
// Ships from the doctype folder (embedded server-side in meta __js) — deploy
// needs L332: frappe.clear_cache(doctype=...) + clear_global_cache(); a
// supervisor restart alone leaves the old script in Redis and the change
// looks absent.

const NRGP_INDICATORS = {
	"Draft": "gray",
	"Pending Approval": "orange",
	"Approved": "blue",
	"Rejected": "red",
	"Issued": "yellow",
	"Out of Plant": "purple",
	"Dispatched - Closed": "green",
	"Cancelled": "red",
};

function nrgp_post(frm, method, args, done_msg) {
	frappe.call({
		method: "trustbit_ethanol.ts_gate_entry.ts_nrgp." + method,
		type: "POST",
		args: Object.assign({ nrgp: frm.doc.name }, args || {}),
		freeze: true,
		freeze_message: __("Working…"),
		callback: () => {
			if (done_msg) {
				frappe.show_alert({ message: done_msg, indicator: "green" }, 6);
			}
			frm.reload_doc();
		},
	});
}

function nrgp_confirm(msg_en, msg_hi, action) {
	frappe.confirm(`${msg_en}<br><span class="text-muted">${msg_hi}</span>`, action);
}

function nrgp_banner(frm, html, tone) {
	// tone: "orange" | "blue" | "red" — framework token pairs flip correctly
	// in dark mode (ui-designer #2: RGP's hardcoded #fef2f2 is unreadable
	// there; never hardcode banner hex).
	$(frm.page.wrapper).find(".ts-nrgp-banner").remove();
	if (!html || frm.is_new()) return;
	const $banner = $(
		`<div class="ts-nrgp-banner"
		     style="margin: 10px 0; padding: 10px 14px; border-radius: 6px;
		            background: var(--bg-${tone}); color: var(--text-on-${tone});
		            border-left: 3px solid var(--text-on-${tone});">${html}</div>`);
	// L425/RGP walkthrough fix: anchor AFTER the dashboard section on the
	// page wrapper — frm.$wrapper anchors can land inside a hidden container.
	$banner.insertAfter($(frm.page.wrapper).find(".form-dashboard-section").first());
}

// Display mirror of the server's _DECLARATIONS — the drafter must SEE the
// document mode + declaration while drafting (read-only + empty renders as
// nothing). Server _compute() in validate() stays authoritative (L425 note:
// change BOTH when wording changes; CA sign-off pending on the final text).
const NRGP_DECLARATIONS = {
	"Warranty Dispatch": "Goods dispatched to the vendor under warranty — transportation for reasons other than by way of supply (Rule 55(1)(c), CGST Rules 2017). Not a supply; no tax charged.",
	"Free Issue": "Goods issued without consideration for the company's own contracted work — transportation for reasons other than by way of supply (Rule 55(1)(c), CGST Rules 2017). Not a supply; no tax charged.",
	"Disposal": "Goods removed for disposal/destruction — transportation for reasons other than by way of supply (Rule 55(1)(c), CGST Rules 2017). Input tax credit reversal under Section 17(5)(h) to be evaluated by Accounts.",
};

frappe.ui.form.on("TS Non Returnable Gate Pass", {
	setup(frm) {
		frm.set_query("sales_invoice", () => ({
			filters: { docstatus: 1, company: frm.doc.company },
		}));
		frm.set_query("party_address", () => {
			if (frm.doc.party_type === "Supplier" && frm.doc.supplier) {
				return {
					filters: {
						link_doctype: "Supplier",
						link_name: frm.doc.supplier,
					},
				};
			}
			if (frm.doc.party_type === "Customer" && frm.doc.customer) {
				return {
					filters: {
						link_doctype: "Customer",
						link_name: frm.doc.customer,
					},
				};
			}
			return {};
		});
		frm.set_query("cost_center", () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0 },
		}));
		frm.set_query("project", () => ({
			filters: { company: frm.doc.company },
		}));
	},

	scenario(frm) {
		if (frm.doc.docstatus !== 0) return; // draft-only (L166)
		// Symmetric ITC handling (ui-designer #11): Disposal sets the tick,
		// LEAVING Disposal clears it — else Disposal→Sale keeps paging Accounts.
		frm.set_value("itc_reversal_required", frm.doc.scenario === "Disposal" ? 1 : 0);
		if (frm.doc.scenario !== "Sale - Invoice Linked" && frm.doc.sales_invoice) {
			frm.set_value("sales_invoice", null);
		}
		// Visible-while-drafting mirror (ui-designer #1); server recomputes.
		if (frm.doc.scenario === "Sale - Invoice Linked") {
			frm.set_value("document_mode", "Against Tax Invoice");
			frm.set_value("declaration_text",
				__("This gate pass is an internal control document. The statutory "
					+ "document for this movement is the linked Tax Invoice."));
		} else if (frm.doc.scenario) {
			frm.set_value("document_mode", "Rule 55 Delivery Challan");
			frm.set_value("declaration_text", NRGP_DECLARATIONS[frm.doc.scenario] || "");
		}
	},

	refresh(frm) {
		nrgp_banner(frm, null);
		if (frm.is_new()) return;

		// docstatus 1 only (ui-designer #7): indicator.js handles Draft (red)
		// and Cancelled itself — overriding those diverges from every other
		// submittable doctype in the app.
		if (frm.doc.docstatus === 1) {
			frm.page.set_indicator(__(frm.doc.status || "Draft"),
				NRGP_INDICATORS[frm.doc.status] || "gray");
		}

		frappe.call({
			method: "trustbit_ethanol.ts_gate_entry.ts_nrgp.get_nrgp_context",
			args: { nrgp: frm.doc.name },
			callback: (r) => {
				const ctx = r.message;
				if (!ctx) return;
				nrgp_render(frm, ctx);
			},
		});
	},
});

function nrgp_render(frm, ctx) {
	if (ctx.terminal) {
		frm.disable_save();
	}

	// E-way transparency (ui-designer #8): a blocked Issue with an invisible
	// threshold is the worst version of that control — and while the company
	// GSTIN is empty, the two derived checkboxes ASSERT "not required" when
	// the truth is "could not derive".
	let eway_hint = __("Threshold applied: ₹{0} ({1}).",
		[Number(ctx.eway_threshold_applied || 0).toLocaleString("en-IN"),
		 ctx.is_interstate ? __("inter-state") : __("intra-MP")]);
	if (ctx.company_gstin_missing) {
		eway_hint += " " + __("⚠ Company GSTIN is not set — inter-state "
			+ "detection cannot work; verify the e-way position manually.");
	}
	frm.set_df_property("eway_bill_required", "description", eway_hint);

	// Photo evidence required before Issue (ON-2) — surface it client-side
	// once Approved instead of throwing after the confirm (ui-designer #12).
	if (ctx.status === "Approved" && ctx.is_stores) {
		frm.set_df_property("issue_photo_1", "reqd", 1);
	}

	// ── banners ────────────────────────────────────────────────────────
	if (ctx.status === "Pending Approval") {
		nrgp_banner(frm, ctx.dh_reviewed
			? __("Department Head review done — awaiting <b>CEO approval</b>.")
			: __("Awaiting <b>Department Head review</b> (then CEO approval)."),
			"orange");
	} else if (ctx.status === "Approved") {
		nrgp_banner(frm, __("Approved — Stores can now <b>Issue Gate Pass</b> "
			+ "(attach the issue photo first)."), "blue");
	} else if (ctx.status === "Rejected") {
		nrgp_banner(frm, __("Rejected: {0} — recovery is <b>Amend</b> "
			+ "(a corrected new pass).", [frappe.utils.escape_html(
				frm.doc.rejection_reason || "")]), "red");
	} else if (ctx.status === "Issued") {
		nrgp_banner(frm, __("Issued — print the challan (triplicate) and send "
			+ "the vehicle to <b>G2 gate</b>."), "blue");
	} else if (ctx.status === "Out of Plant") {
		nrgp_banner(frm, __("Endorsed at G2 — awaiting <b>G1 final exit</b> "
			+ "(the stock issue posts there)."), "orange");
	} else if (ctx.status === "Dispatched - Closed") {
		nrgp_banner(frm, frm.doc.stock_entry
			? __("Dispatched — material left permanently; stock issued via "
				+ "<b>{0}</b>.", [frappe.utils.escape_html(frm.doc.stock_entry)])
			: __("Dispatched — material left permanently (register-only: no "
				+ "stock lines)."), "blue");
	}

	// ── Phase N2: challan print + gate endorsement ─────────────────────
	if (frm.doc.docstatus === 1 && !["Pending Approval", "Rejected", "Cancelled"]
			.includes(ctx.status)) {
		frm.add_custom_button(__("Print Challan"), () => {
			frappe.set_route("print", frm.doc.doctype, frm.doc.name);
		});
	}
	const gate_post = (checkpoint, done_msg) => {
		frappe.prompt(
			{ fieldname: "remark", fieldtype: "Data", label: __("Remark (optional)") },
			(v) => frappe.call({
				method: "trustbit_ethanol.ts_gate_entry.ts_nrgp_gate.nrgp_gate_out",
				type: "POST",
				args: { nrgp: frm.doc.name, checkpoint: checkpoint, remark: v.remark },
				freeze: true,
				freeze_message: __("Endorsing…"),
				callback: () => {
					frappe.show_alert({ message: done_msg, indicator: "green" }, 7);
					frm.reload_doc();
				},
			}),
			__("{0} — Endorse OUT", [checkpoint]), __("Endorse"));
	};
	if (ctx.can_g2_out) {
		frm.add_custom_button(__("G2 · Endorse OUT"), () => nrgp_confirm(
			__("Endorse this dispatch OUT at the plant gate (G2)?"),
			"प्लांट गेट (G2) से इस डिस्पैच के बाहर जाने की पुष्टि करें?",
			() => gate_post("G2", __("G2 endorsed — vehicle proceeds to G1"))),
		).addClass("btn-warning");
	}
	if (ctx.can_g1_out) {
		frm.add_custom_button(__("G1 · Final Exit OUT"), () => nrgp_confirm(
			__("FINAL exit at the campus gate (G1)? Stock items will be "
				+ "issued from their warehouses — this is permanent."),
			"कैम्पस गेट (G1) से अंतिम निकास? स्टॉक सामान स्थायी रूप से जारी होगा।",
			() => gate_post("G1", __("Dispatched — pass closed"))),
		).addClass("btn-warning");
	}

	// ── approval buttons ───────────────────────────────────────────────
	if (ctx.can_review) {
		frm.add_custom_button(__("Department Head Review"), () => {
			frappe.prompt(
				{ fieldname: "remark", fieldtype: "Data", label: __("Remark (optional)") },
				(v) => nrgp_confirm(
					__("Confirm Department Head review of this gate pass?"),
					"इस गेट पास की विभागाध्यक्ष समीक्षा की पुष्टि करें?",
					() => nrgp_post(frm, "review_nrgp", { remark: v.remark },
						__("Reviewed — awaiting CEO"))),
				__("Department Head Review"), __("Review"));
		}).addClass("btn-primary");
	}
	if (ctx.can_approve) {
		frm.add_custom_button(__("Approve"), () => {
			frappe.prompt(
				{ fieldname: "remark", fieldtype: "Data", label: __("Remark (optional)") },
				(v) => nrgp_confirm(
					__("Give FINAL approval? Material on this pass will leave permanently."),
					"अंतिम स्वीकृति दें? इस पास का सामान स्थायी रूप से बाहर जाएगा।",
					() => nrgp_post(frm, "approve_nrgp", { remark: v.remark },
						__("Approved"))),
				__("CEO Approval"), __("Approve"));
		}).addClass("btn-success");
	}
	if (ctx.can_reject) {
		frm.add_custom_button(__("Reject"), () => {
			frappe.prompt(
				{ fieldname: "reason", fieldtype: "Small Text",
				  label: __("Rejection reason (min 10 characters)"), reqd: 1,
				  description: __("Rejection is FINAL — the corrected request "
					+ "comes back as an amended new pass.") },
				(v) => nrgp_post(frm, "reject_nrgp", { reason: v.reason },
					__("Rejected")),
				__("Reject Gate Pass"), __("Reject"));
		}).addClass("btn-danger");
	}
	if (ctx.can_issue) {
		frm.add_custom_button(__("Issue Gate Pass"), () => nrgp_confirm(
			__("Issue this gate pass? The challan date will be stamped today."),
			"यह गेट पास जारी करें? चालान तिथि आज की लगेगी।",
			() => nrgp_post(frm, "issue_nrgp", {},
				__("Issued — print the challan"))),
		).addClass("btn-primary");
	}
}
