import frappe
from frappe import _
from frappe.utils import now_datetime, flt, cint, add_to_date, time_diff_in_hours, format_datetime
from trustbit_ethanol.ts_gate_entry.ts_budget import validate_budget_on_po_submit
from trustbit_ethanol.ts_gate_entry.doctype.ts_cc_approval_config.ts_cc_approval_config import (
	get_cc_config, get_cc_users_for_step, get_cc_approvers_for_step,
	get_cc_creators, get_cc_notify_only_users,
)
from trustbit_ethanol.ts_gate_entry.ts_executive_override import (
	is_executive_override_user,
	get_override_role_label,
	EXECUTIVE_OVERRIDE_ROLES,
	collect_business_changes,
	log_executive_edit,
	notify_executive_edit,
)


ALLOWED_DOCTYPES = ("Purchase Order", "Material Request")


def _validate_doctype(doctype):
	if doctype not in ALLOWED_DOCTYPES:
		frappe.throw(_("Invalid document type for approval: {0}").format(doctype))


def _require_post():
	"""v2.31.0 — L366: methods=["POST"] is enforced on the TOP-LEVEL cmd only
	(handler.py::is_valid_http_method). Reached through core's bare-whitelist
	mapper trampolines (make_mapped_doc takes 1 positional arg, map_docs takes
	2 — every mutation below fits one of those shapes), a mutation stays
	GET-reachable with CSRF entirely skipped. Re-assert POST in-body, where
	every caller passes. request is None for background jobs / console /
	tests, which stay allowed (precedent: ts_sr_to_po._map_service_request)."""
	_req = getattr(frappe.local, "request", None)
	if _req is not None and _req.method != "POST":
		raise frappe.PermissionError


def _block_if_mr_transfer(doc):
	"""v2.9.9 — Reject Purchase-chain endpoints for Material Transfer / Material Issue MRs.

	Called at top of every internal MR action handler (_submit_mr_for_approval,
	_approve_mr, _revise_mr, _reject_mr, hold_mr, resume_mr, resubmit_document
	when type=MR, approve_as_avp_deputy). Transfer + Issue flow uses
	ts_mr_transfer endpoints exclusively.

	Gated by kill-switch — when ts_material_transfer_flow_enabled=0, this
	block lifts and these MRs route through legacy Purchase chain.
	"""
	if not isinstance(doc, str) and not hasattr(doc, "material_request_type"):
		return  # not an MR doc
	if isinstance(doc, str):
		mtype = frappe.db.get_value("Material Request", doc, "material_request_type")
	else:
		mtype = doc.material_request_type
	# Stores flow types: Material Transfer + Material Issue
	if mtype not in ("Material Transfer", "Material Issue"):
		return
	# Kill switch — if disabled, allow legacy Purchase chain to handle them
	if not cint(frappe.db.get_single_value("TS Settings", "ts_material_transfer_flow_enabled")):
		return
	frappe.throw(
		_("This action is not available for {0} MRs. "
		  "Use the Stores Manager workflow buttons (Submit for Stores Approval / "
		  "Approve & Create Stock Entry / Reject) instead.").format(mtype),
		exc=frappe.ValidationError,
	)


# ═══════════════════════════════════════════════════════════════════════
#  PUBLIC API — Whitelisted methods called from JS
# ═══════════════════════════════════════════════════════════════════════

@frappe.whitelist()
def get_approval_context(doctype, docname):
	"""Return approval context for the current user on a PO or MR."""
	_validate_doctype(doctype)
	doc = frappe.get_doc(doctype, docname)
	# v2.31.0 — doc-level read fence (L224/L297): without it ANY logged-in user
	# could read any PO/MR's approval context + chain by name, confidential
	# grain POs included (this routes through has_permission_purchase_order).
	# Fenced AGAINST THE LOADED DOC so has_permission does not re-load the
	# full document a second time on every form refresh (predictor audit).
	frappe.has_permission(doctype, doc=doc, throw=True)

	settings = frappe.get_single("TS Settings")
	if doctype == "Purchase Order" and not settings.enable_po_approval:
		return {"approval_enabled": False}
	if doctype == "Material Request" and not settings.enable_mr_approval:
		return {"approval_enabled": False}

	if doctype == "Material Request":
		return _get_mr_approval_context(doc, settings)

	return _get_po_approval_context(doc, settings)


@frappe.whitelist()
def get_submit_target(doctype, docname=None):
	"""Return the target step info for the submit confirmation dialog."""
	_validate_doctype(doctype)
	# v2.31.0 — same doc-level read fence as get_approval_context: leaks only a
	# route label, but it is the same read-any-doc-by-name shape (predictor B).
	if docname:
		frappe.has_permission(doctype, doc=docname, throw=True)
	if doctype == "Material Request" and docname:
		doc = frappe.get_doc("Material Request", docname)
		cost_center = _get_mr_cost_center(doc)
		if cost_center:
			route = _find_mr_route(cost_center, doc.material_request_type)
			if route:
				route_doc = frappe.get_doc("TS MR Approval Route", route)
				steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
				if steps:
					target = _get_target_step_for_mr(steps, frappe.session.user, cost_center, route=route_doc)
					return {"target_label": target.role_label or target.role}
		return {"target_label": "Department Head"}

	if doctype == "Purchase Order" and docname:
		doc = frappe.get_doc("Purchase Order", docname)
		preview = _po_route_preview(doc, quiet=False)  # errors surface, as before
		if preview:
			return {"target_label": preview["route"][0], "route": preview["route"], "note": preview["note"]}
		return {"target_label": "CEO"}

	return {"target_label": "Approver"}


@frappe.whitelist(methods=["POST"])
def submit_for_approval(doctype, docname):
	"""Submit a Draft PO/MR into the approval chain."""
	_require_post()  # L366 — trampoline-reachable
	_validate_doctype(doctype)
	doc = frappe.get_doc(doctype, docname, for_update=True)

	if doctype == "Purchase Order":
		return _submit_po_for_approval(doc)
	elif doctype == "Material Request":
		next_state = _submit_mr_for_approval(doc)
		return {"status": "ok", "next_state": next_state}


@frappe.whitelist(methods=["POST"])
def approve_document(doctype, docname, comment=""):
	"""Approve/Review action — handles Review, Approve, Final Approve based on step config."""
	_require_post()  # L366 — trampoline-reachable
	_validate_doctype(doctype)
	comment = (comment or "")[:2000]
	doc = frappe.get_doc(doctype, docname, for_update=True)

	if doctype == "Material Request":
		return _approve_mr(doc, comment)

	return _approve_po(doc, comment)


@frappe.whitelist(methods=["POST"])
def send_to_md(docname, comment=""):
	"""CEO manually triggers MD approval step. Only available when next step is manual-trigger."""
	_require_post()  # L366 — trampoline-reachable
	comment = (comment or "")[:2000]
	doc = frappe.get_doc("Purchase Order", docname, for_update=True)
	_block_if_on_hold(doc)  # v2.28 — executive hold freezes the chain
	_validate_po_is_pending(doc)
	_validate_not_self_approving(doc)
	_validate_amount_unchanged(doc)

	rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(doc.ts_current_step)

	# Find current and next step
	current_step = next((s for s in steps if s.step_order == current_step_order), None)
	next_step = _get_next_step(steps, current_step_order)

	if not current_step or not next_step or not next_step.is_manual_trigger:
		frappe.throw(_("Cannot send to MD — no manual trigger step configured for this PO"))

	# Validate user has the current step's role
	user_roles = frappe.get_roles(frappe.session.user)
	if current_step.role not in user_roles:
		frappe.throw(_("Only the current approver ({0}) can send to MD").format(
			current_step.role_label or current_step.role))

	current_state = doc.ts_approval_status
	next_label = next_step.role_label or next_step.role
	next_state = f"Pending {next_label}"
	role_display = current_step.role_label or current_step.role

	_log_approval_action(doc, "Sent to MD", current_state, next_state,
		comment=comment, po_amount=flt(doc.grand_total),
		step_order=next_step.step_order, purchase_category=doc.ts_purchase_category)

	doc.db_set({
		"ts_approval_status": next_state,
		"ts_current_step": next_step.step_order,
		"ts_can_send_to_md": 0,
		"ts_last_action": f"Sent to {next_label} by {role_display} on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	_send_approval_notification(doc, "pending_approval",
		_get_role_users(next_step.role),
		extra={"forwarded_by": role_display, "next_role": next_label})

	return {"status": "sent_to_md", "next_state": next_state}


@frappe.whitelist(methods=["POST"])
def revise_document(doctype, docname, reason, revise_to_level=None, comment=""):
	"""Send a PO/MR back for revision."""
	_require_post()  # L366 — trampoline-reachable
	_validate_doctype(doctype)
	comment = (comment or "")[:2000]
	reason = (reason or "")[:2000]
	if not reason:
		frappe.throw(_("Revision reason is mandatory"))

	doc = frappe.get_doc(doctype, docname, for_update=True)
	# v2.29.2 — L224: whitelist alone is not a permission check. DOCTYPE-level
	# read on purpose, twice over: chain roles act via the role/step validation
	# below and do not all hold write DocPerm, and a doc-level check collides
	# with item-scoped Cost Center User Permissions (live-data audit: a
	# configured CC approver was denied on an MR whose item CC differed from
	# its header CC). This fences out users with no MR/PO access at all.
	frappe.has_permission(doctype, throw=True)

	if doctype == "Material Request":
		return _revise_mr(doc, reason, comment)

	_block_if_on_hold(doc)  # v2.28 — held-but-Pending would pass _validate_po_is_pending
	_block_if_budget_override_pending(doc)  # v2.29.2 — frozen while the CEO decision is pending
	_validate_po_is_pending(doc)
	_validate_user_can_act_on_po(doc)

	current_state = doc.ts_approval_status
	current_step = cint(doc.ts_current_step)
	role_display = _get_user_step_role(doc, current_step)

	_log_approval_action(doc, "Revised", current_state, "Revised",
		comment=comment or reason, po_amount=flt(doc.grand_total),
		step_order=current_step, purchase_category=doc.ts_purchase_category)

	doc.db_set({
		"ts_approval_status": "Revised",
		"ts_revision_count": cint(doc.ts_revision_count) + 1,
		"ts_revision_reason": reason,
		"ts_revised_by": f"{frappe.session.user} ({role_display})",
		"ts_can_send_to_md": 0,
		"ts_last_action": f"Revised by {role_display} on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	# Notify the original submitter
	recipients = []
	if doc.ts_submitted_by:
		recipients.append(doc.ts_submitted_by)
	if doc.owner and doc.owner not in recipients:
		recipients.append(doc.owner)

	_send_approval_notification(doc, "revised", recipients,
		extra={"revised_by": role_display, "reason": reason})

	return {"status": "revised", "message": f"PO {doc.name} has been sent back for revision"}


@frappe.whitelist(methods=["POST"])
def reject_document(doctype, docname, reason, comment=""):
	"""Reject a PO/MR. Terminal state."""
	_require_post()  # L366 — trampoline-reachable
	_validate_doctype(doctype)
	comment = (comment or "")[:2000]
	reason = (reason or "")[:2000]
	if not reason:
		frappe.throw(_("Rejection reason is mandatory"))

	doc = frappe.get_doc(doctype, docname, for_update=True)
	# v2.29.2 — L224 doctype-level read fence; see revise_document.
	frappe.has_permission(doctype, throw=True)

	if doctype == "Material Request":
		return _reject_mr(doc, reason, comment)

	_block_if_on_hold(doc)  # v2.28 — executive hold freezes the chain
	_block_if_budget_override_pending(doc)  # v2.29.2 — frozen while the CEO decision is pending
	_validate_po_is_pending(doc)
	_validate_user_can_act_on_po(doc)

	current_state = doc.ts_approval_status
	current_step = cint(doc.ts_current_step)
	role_display = _get_user_step_role(doc, current_step)

	_log_approval_action(doc, "Rejected", current_state, "Rejected",
		comment=comment or reason, po_amount=flt(doc.grand_total),
		step_order=current_step, purchase_category=doc.ts_purchase_category)

	doc.db_set({
		"ts_approval_status": "Rejected",
		"ts_can_send_to_md": 0,
		"ts_last_action": f"Rejected by {role_display} on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	# Rejected PO stays as Draft with "Rejected" status — fields are locked in JS
	# (cancel() is invalid on Draft docs; docstatus 0 → 2 is not allowed by Frappe)

	# Notify all stakeholders
	all_users = _get_chain_users(doc)
	if doc.ts_submitted_by:
		all_users.add(doc.ts_submitted_by)

	_send_approval_notification(doc, "rejected", list(all_users),
		extra={"rejected_by": role_display, "reason": reason})
	_send_post_approval_notification(doc, "rejection")

	return {"status": "rejected", "message": f"PO {doc.name} has been rejected"}


@frappe.whitelist(methods=["POST"])
def resubmit_document(doctype, docname, mode="restart"):
	"""Resubmit a revised PO/MR back into the approval chain."""
	_require_post()  # L366 — trampoline-reachable
	_validate_doctype(doctype)
	doc = frappe.get_doc(doctype, docname, for_update=True)
	# v2.29.2 — L224 doctype-level read fence; see revise_document.
	frappe.has_permission(doctype, throw=True)

	if doctype == "Material Request":
		_block_if_mr_transfer(doc)  # v2.9.9
		return _resubmit_mr(doc)

	_block_if_on_hold(doc)  # v2.28 — executive hold freezes the chain
	if doc.ts_approval_status != "Revised":
		frappe.throw(_("Only revised POs can be resubmitted"))

	_validate_resubmit_permission(doc)
	_cc_route_checks(doc)  # 5 Dec 2026 — before the budget divert

	# v2.72.0 — a resubmitted PO re-enters the budget gate, like _resubmit_mr: the
	# amount may have changed during revision (approver Revise or creator Callback)
	if _maybe_divert_po_for_budget(doc, from_state="Revised"):
		return {"status": "resubmitted", "next_state": "Pending Budget Override"}

	# Re-resolve category and rule (amount, cost centre or switch may have changed)
	route = _route_po(doc)
	category, rule_name = route["category"], route["rule"]
	rule = frappe.get_doc("TS PO Approval Rule", rule_name)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)

	# Always restart from step 1 (with self-skip)
	target = _get_target_step_with_skip(steps, frappe.session.user)
	next_state = f"Pending {target.role_label or target.role}"

	_log_approval_action(doc, "Resubmitted", "Revised", next_state,
		po_amount=flt(doc.grand_total), resubmit_mode=mode,
		step_order=target.step_order, purchase_category=category)

	doc.db_set({
		"ts_approval_status": next_state,
		"ts_purchase_category": category,
		"ts_approval_rule": rule_name,
		"ts_current_step": target.step_order,
		"ts_total_steps": len(steps),
		"ts_can_send_to_md": 0,
		"ts_amount_at_submission": flt(doc.grand_total),
		# v2.72.0 — recompute (was left stale from the first submit); same formula as first submit
		"ts_self_skip_impossible": 1 if (target == steps[0] and target.role in frappe.get_roles(frappe.session.user) and len(steps) == 1) else 0,
		"ts_route_basis": route["basis"],
		"ts_md_line_used": route["line"],
		"ts_resubmit_mode": f"Restarted from {target.role_label or target.role}",
		"ts_last_action": f"Resubmitted on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	_send_approval_notification(doc, "pending_approval",
		_get_role_users(target.role),
		extra={"next_role": target.role_label or target.role, "resubmitted": True})

	return {"status": "resubmitted", "next_state": next_state}


@frappe.whitelist(methods=["POST"])
def hold_mr(docname, reason):
	"""Put an MR on hold. Only Reviewers (HOD) can hold."""
	_require_post()  # L366 — trampoline-reachable
	reason = (reason or "")[:2000]
	if not reason:
		frappe.throw(_("Hold reason is mandatory"))

	doc = frappe.get_doc("Material Request", docname, for_update=True)
	_block_if_mr_transfer(doc)  # v2.9.9
	status = doc.ts_mr_status or ""

	if not status.startswith("Pending"):
		frappe.throw(_("Only pending MRs can be put on hold (status: {0})").format(status))

	_validate_user_can_act_on_mr(doc)

	route_name = doc.ts_mr_approval_route
	if not route_name:
		frappe.throw(_("This MR has no approval route set."))

	route_doc = frappe.get_doc("TS MR Approval Route", route_name)
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(doc.ts_mr_current_step)
	current_step = next((s for s in steps if s.step_order == current_step_order), None)

	if not current_step:
		frappe.throw(_("Current MR approval step not found"))

	# Only Review steps (HOD) can hold — Final Approvers should approve or reject
	if current_step.action_type != "Review":
		frappe.throw(_("Hold is only available for Review steps (not {0})").format(current_step.action_type))

	role_display = current_step.role_label or current_step.role
	current_state = doc.ts_mr_status
	# v2.28.1 — store the PLAIN seeded option "On Hold" (was "On Hold - {role}").
	# The role-suffixed value was never a legal ts_mr_status Select option, so it
	# (a) made the list "Approval Status" filter return 0 rows for held MRs,
	# (b) never matched approval_flow_explorer / health-check IN ('On Hold') lists,
	# (c) made any later doc.save() of a held MR fail _validate_selects.
	# Who held it stays on the doc: ts_mr_held_by "user (Role)" + ts_mr_held_at_step,
	# and the TS Approval Log "Held" row keeps the acting role.
	hold_state = "On Hold"

	_log_mr_action(doc, "Held", current_state, hold_state,
		comment=reason, step_order=current_step_order,
		purchase_category=route_name)

	# v2.28.4 — friendly attribution (was the raw login id), same as the PO side
	mr_actor = _hold_actor_label(role_display)
	doc.db_set({
		"ts_mr_status": hold_state,
		"ts_mr_hold_reason": reason,
		"ts_mr_held_by": mr_actor,
		"ts_mr_held_at_step": current_step_order,
	}, update_modified=True)

	# v2.28.3 — same Activity-feed visibility as the PO hold (after the state write)
	_add_hold_activity_comment(doc, _("Put On Hold"), mr_actor, reason)

	# Notify creator
	recipients = [doc.owner]
	mr_submitted_by = doc.ts_mr_submitted_by if hasattr(doc, "ts_mr_submitted_by") else None
	if mr_submitted_by and mr_submitted_by not in recipients:
		recipients.append(mr_submitted_by)

	_send_approval_notification(doc, "mr_held", recipients,
		extra={"held_by": role_display, "reason": reason})

	return {"status": "held", "hold_state": hold_state}


@frappe.whitelist(methods=["POST"])
def resume_mr(docname, comment=""):
	"""Resume a held MR. Returns it to Pending at the same step."""
	_require_post()  # L366 — trampoline-reachable
	comment = (comment or "")[:2000]
	doc = frappe.get_doc("Material Request", docname, for_update=True)
	_block_if_mr_transfer(doc)  # v2.9.9
	status = doc.ts_mr_status or ""

	if not status.startswith("On Hold"):
		frappe.throw(_("Only held MRs can be resumed (status: {0})").format(status))

	_validate_user_can_act_on_mr(doc)

	route_name = doc.ts_mr_approval_route
	if not route_name:
		frappe.throw(_("This MR has no approval route set."))

	route_doc = frappe.get_doc("TS MR Approval Route", route_name)
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)

	# Restore to the step where it was held
	held_step_order = cint(doc.ts_mr_held_at_step) if hasattr(doc, "ts_mr_held_at_step") else cint(doc.ts_mr_current_step)
	held_step = next((s for s in steps if s.step_order == held_step_order), None)

	if not held_step:
		frappe.throw(_("Cannot find the approval step to resume at"))

	role_display = held_step.role_label or held_step.role
	pending_state = f"Pending {role_display}"

	_log_mr_action(doc, "Resumed", status, pending_state,
		comment=comment, step_order=held_step_order,
		purchase_category=route_name)

	mr_held_by_before = doc.get("ts_mr_held_by") or ""
	doc.db_set({
		"ts_mr_status": pending_state,
		"ts_mr_current_step": held_step_order,
		"ts_mr_hold_reason": "",
		"ts_mr_held_by": "",
		"ts_mr_held_at_step": 0,
	}, update_modified=True)

	# v2.28.3/.4 — Activity-feed entry mirroring the PO resume (see resume_po for the
	# same de-dup rule: only name the original holder when it was somebody else)
	_mr_resumer = _hold_actor_label(role_display)
	if mr_held_by_before and mr_held_by_before != _mr_resumer:
		_mr_resumer = _("{0} — originally held by {1}").format(_mr_resumer, mr_held_by_before)
	_add_hold_activity_comment(doc, _("Resumed from Hold"), _mr_resumer, comment)

	# Notify the step's approvers so they know it's back
	cost_center = _get_mr_cost_center(doc)
	cc_config = get_cc_config(cost_center)
	recipients = []
	if cc_config:
		recipients = get_cc_users_for_step(cc_config, held_step_order, route=route_doc)
	if not recipients:
		recipients = _get_role_users(held_step.role)

	_send_approval_notification(doc, "mr_pending", recipients,
		extra={"next_role": role_display, "resumed": True})

	return {"status": "resumed", "pending_state": pending_state}


@frappe.whitelist(methods=["POST"])
def callback_mr(docname, reason):
	"""v2.69.0 — the creator recalls their own pending MR to fix a mistake.
	Moves it to the existing "Revised" state (editable); the creator then uses
	the normal Resubmit, which restarts the route from the first step."""
	_require_post()  # L366 — trampoline-reachable
	reason = (reason or "")[:2000]
	if not reason:
		frappe.throw(_("Callback reason is mandatory"))
	doc = frappe.get_doc("Material Request", docname, for_update=True)
	frappe.has_permission("Material Request", throw=True)  # L224 fence
	if frappe.session.user not in (doc.owner, doc.ts_mr_submitted_by or ""):
		frappe.throw(_("Only the MR creator or submitter can call it back"))
	_block_if_mr_transfer(doc)
	_block_if_budget_override_pending(doc)
	if doc.docstatus != 0 or not (doc.ts_mr_status or "").startswith("Pending"):
		frappe.throw(_("Only a pending MR can be called back (status: {0})").format(doc.ts_mr_status))
	_log_mr_action(doc, "Revised", doc.ts_mr_status, "Revised",
		comment=_("Called back by creator: {0}").format(reason),
		step_order=cint(doc.ts_mr_current_step), purchase_category=doc.ts_mr_approval_route)
	# escaped: db_set skips sanitising and the Small Text field renders as HTML
	doc.db_set({"ts_mr_status": "Revised",
		"ts_mr_revision_reason": frappe.utils.escape_html(reason)}, update_modified=True)
	return {"status": "revised"}


@frappe.whitelist(methods=["POST"])
def callback_po(docname, reason):
	"""v2.72.0 — PO twin of callback_mr: the creator recalls their own pending PO
	to the existing editable "Revised" state; Resubmit then restarts from step 1."""
	_require_post()  # L366 — trampoline-reachable
	reason = (reason or "")[:2000]
	if not reason:
		frappe.throw(_("Callback reason is mandatory"))
	doc = frappe.get_doc("Purchase Order", docname, for_update=True)
	frappe.has_permission("Purchase Order", throw=True)  # L224 fence
	# creator check FIRST, so no other message tells a non-owner about this PO
	if frappe.session.user not in (doc.owner, doc.ts_submitted_by or ""):
		frappe.throw(_("Only the PO creator or submitter can call it back"))
	_block_if_on_hold(doc)
	_block_if_budget_override_pending(doc)
	status = doc.ts_approval_status or ""
	if doc.docstatus != 0 or not status.startswith(("Pending", "Awaiting")):
		frappe.throw(_("Only a pending PO can be called back (status: {0})").format(status))
	_log_approval_action(doc, "Revised", status, "Revised",
		comment=_("Called back by creator: {0}").format(reason), po_amount=flt(doc.grand_total),
		step_order=cint(doc.ts_current_step), purchase_category=doc.ts_purchase_category)
	# escaped: db_set skips sanitising and the Small Text field renders as HTML
	doc.db_set({
		"ts_approval_status": "Revised",
		"ts_revision_count": cint(doc.ts_revision_count) + 1,
		"ts_revision_reason": frappe.utils.escape_html(reason),
		"ts_revised_by": f"{frappe.session.user} (Creator)",
		"ts_can_send_to_md": 0,
		"ts_last_action": f"Called back by creator on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)
	return {"status": "revised"}


# ═══════════════════════════════════════════════════════════════════════
#  v2.28 — EXECUTIVE PO HOLD (CEO/MD, any stage)
#  Held-ness = ts_po_on_hold (tamper-guarded Check), orthogonal to
#  ts_approval_status. Enforcement keys ONLY on the flag — never on native
#  `status`, which ERPNext's ungated update_status lets any authenticated
#  user flip. Native "On Hold" is written on docstatus-1 holds purely as a
#  cosmetic mirror (list consistency + core Create-button hiding).
# ═══════════════════════════════════════════════════════════════════════

def _po_hold_authorized():
	"""CEO / MD may hold/resume POs (System Manager kept as IT break-glass)."""
	return is_executive_override_user() or "System Manager" in frappe.get_roles(frappe.session.user)


def _executive_role_label(user=None):
	"""v2.28.4 — the ONE role to attribute a hold to.

	`get_override_role_label()` joins every match ("CEO + MD"), which reads in the
	Activity feed as a hybrid authority that doesn't exist. For attribution we name
	a single role, first match wins in EXECUTIVE_OVERRIDE_ROLES order (CEO, MD).
	That shared helper is deliberately left untouched — it feeds the executive-edit
	audit trail and other callers.
	"""
	roles = set(frappe.get_roles(user or frappe.session.user))
	for role in EXECUTIVE_OVERRIDE_ROLES:
		if role in roles:
			return role
	if "System Manager" in roles:
		return "System Manager"
	return ""


def _hold_actor_label(role_label=None):
	"""'Full Name (ROLE)' — human-readable attribution for the hold fields + Activity.

	Was `frappe.session.user`, i.e. a login id (an email address for real users).
	The precise identity is NOT lost: TS Approval Log keeps action_by / action_by_name
	/ action_by_role, and the Comment keeps its owner.
	"""
	user = frappe.session.user
	name = frappe.utils.get_fullname(user) or user
	role = role_label or _executive_role_label()
	return f"{name} ({role})" if role else name


def _add_hold_activity_comment(doc, action, actor_label, reason):
	"""v2.28.3 — surface hold/resume in the standard Activity (Comment) feed.

	The reason previously lived only on the doc fields + the TS Approval Log row,
	so the document's Activity tab showed nothing — users could not see WHY a doc
	was held without opening the approval history. ERPNext's own native Hold posts
	a comment for exactly this reason; this mirrors it for the executive flow.

	Never allowed to break the hold: wrapped + clear_messages (L238 / L276).
	"""
	try:
		reason_html = frappe.utils.escape_html(reason or "")
		# escape EVERY interpolated value — `action` carries the stored held_by on the
		# resume paths, and on the MR side that embeds ts_mr_approval_step.role_label,
		# free text set by whoever administers the approval routes. Comment content is
		# rendered as HTML and bleach keeps class/data-* (mention forgery) and <a>/<img>.
		# Escaping here, not at the call sites, keeps a future 5th caller safe too.
		# NOTE: only values are escaped — the literal <br><b> markup below stays raw.
		text = _("{0} by {1}").format(
			frappe.utils.escape_html(action or ""),
			frappe.utils.escape_html(actor_label),
		)
		if reason_html:
			text += f"<br><b>{_('Reason')}:</b> {reason_html}"
		doc.add_comment("Comment", text=text)
	except Exception:
		frappe.clear_messages()
		try:
			frappe.log_error(
				title=f"Hold activity comment skipped ({doc.name})",
				message=frappe.get_traceback()[:1000],
			)
		except Exception:
			pass


def _block_if_on_hold(doc):
	"""Refuse any progression action while a PO is executive-held."""
	if cint(doc.get("ts_po_on_hold")):
		frappe.throw(
			_("This Purchase Order is On Hold ({0}). It must be Resumed before any further action.").format(
				frappe.utils.escape_html(doc.get("ts_po_held_by") or _("by an executive"))
			),
			title=_("PO On Hold"),
		)


@frappe.whitelist(methods=["POST"])
def hold_po(docname, reason):
	"""Executive hold: freeze a PO at ANY stage (draft, mid-chain, submitted)."""
	_require_post()  # L366 — trampoline-reachable
	if not _po_hold_authorized():
		frappe.clear_messages()
		frappe.throw(_("Only CEO or MD can hold a Purchase Order."), frappe.PermissionError)

	reason = (reason or "").strip()[:2000]
	if not reason:
		frappe.throw(_("Hold reason is mandatory"))

	doc = frappe.get_doc("Purchase Order", docname, for_update=True)
	# get_doc performs NO permission check (L224) — enforce doc-level perms explicitly.
	# Routes through has_permission_purchase_order, so confidential POs stay protected.
	frappe.has_permission("Purchase Order", "write", doc=doc, throw=True)

	if cint(doc.get("ts_po_on_hold")):
		frappe.throw(_("This PO is already on hold."))
	if doc.docstatus == 2:
		frappe.throw(_("A cancelled PO cannot be put on hold."))
	if doc.docstatus == 1 and (doc.get("status") or "") in ("Closed", "Delivered"):
		# Self-referential status_map states can't be recomputed back on resume — refuse.
		frappe.throw(_("A {0} PO cannot be put on hold. Re-open it first.").format(doc.status))

	role_label = _executive_role_label() or "System Manager"
	held_by = _hold_actor_label(role_label)

	# Audit row FIRST — the flag flip is the last thing that happens (L288).
	_log_approval_action(doc, "Held", doc.ts_approval_status or "Draft", "On Hold",
		comment=reason, po_amount=flt(doc.grand_total),
		step_order=cint(doc.ts_current_step), purchase_category=doc.get("ts_purchase_category") or "")

	values = {
		"ts_po_on_hold": 1,
		"ts_po_hold_reason": reason,
		"ts_po_held_by": held_by,
	}
	if doc.docstatus == 1:
		values["status"] = "On Hold"  # cosmetic mirror only — never read for enforcement
	doc.db_set(values, update_modified=True)
	# Activity feed entry AFTER the state write (L288) so a comment failure can
	# never leave a half-applied hold.
	_add_hold_activity_comment(doc, _("Put On Hold"), held_by, reason)
	doc.notify_update()

	recipients = []
	if doc.get("ts_submitted_by"):
		recipients.append(doc.ts_submitted_by)
	if doc.owner and doc.owner not in recipients:
		recipients.append(doc.owner)
	_send_approval_notification(doc, "po_held", recipients,
		extra={"held_by": role_label, "reason": reason})

	return {"status": "held"}


@frappe.whitelist(methods=["POST"])
def resume_po(docname, comment=""):
	"""Executive resume: lift the hold, restoring the exact prior approval state."""
	_require_post()  # L366 — trampoline-reachable
	if not _po_hold_authorized():
		frappe.clear_messages()
		frappe.throw(_("Only CEO or MD can resume a held Purchase Order."), frappe.PermissionError)

	comment = (comment or "").strip()[:2000]
	doc = frappe.get_doc("Purchase Order", docname, for_update=True)
	frappe.has_permission("Purchase Order", "write", doc=doc, throw=True)

	if not cint(doc.get("ts_po_on_hold")):
		frappe.throw(_("This PO is not on hold."))

	held_by_before = doc.get("ts_po_held_by") or ""
	_log_approval_action(doc, "Resumed", "On Hold", doc.ts_approval_status or "Draft",
		comment=comment, po_amount=flt(doc.grand_total),
		step_order=cint(doc.ts_current_step), purchase_category=doc.get("ts_purchase_category") or "")

	doc.db_set({
		"ts_po_on_hold": 0,
		"ts_po_hold_reason": "",
		"ts_po_held_by": "",
	}, update_modified=True)

	if doc.docstatus == 1 and (doc.get("status") or "") == "On Hold":
		# Undo the cosmetic mirror: recompute native status. Safe because
		# Closed/Delivered holds were refused at hold time.
		doc.db_set("status", "Draft", update_modified=False)
		doc.set_status(update=True)

	# "Resumed from Hold by <actor>" — and only name the original holder when it was
	# somebody else, so the line stops saying the same person twice. (The comparison
	# is on the display label: if a holder's role changed between hold and resume the
	# clause appears for the same person — harmless and still accurate.)
	_resumer = _hold_actor_label(_executive_role_label() or "System Manager")
	if held_by_before and held_by_before != _resumer:
		_resumer = _("{0} — originally held by {1}").format(_resumer, held_by_before)
	_add_hold_activity_comment(doc, _("Resumed from Hold"), _resumer, comment)
	doc.notify_update()

	recipients = []
	if doc.get("ts_submitted_by"):
		recipients.append(doc.ts_submitted_by)
	if doc.owner and doc.owner not in recipients:
		recipients.append(doc.owner)
	_send_approval_notification(doc, "po_resumed", recipients,
		extra={"resumed_by": get_override_role_label() or "System Manager", "reason": comment})

	return {"status": "resumed"}


def po_before_submit_block_hold(doc, method=None):
	"""doc_event (PO before_submit): a held PO cannot be docstatus-submitted.
	Closes the REST doc.submit() bypass — native Submit is only JS-hidden."""
	_block_if_on_hold(doc)
	# 6 Dec 2026 — a PO routed by its Cost Center is submitted only with every row on that Cost Center
	if (doc.get("ts_route_basis") or "").startswith("Cost Center"):
		rows = [str(r.idx) for r in doc.get("items") or [] if r.get("cost_center") and r.cost_center != doc.cost_center]
		if rows:
			frappe.throw(_("This PO was routed by Cost Center {0}, but row(s) {1} are on another Cost Center. "
				"Ask the approver to revise the PO first.").format(doc.cost_center, ", ".join(rows)))


def block_docs_against_held_po(doc, method=None):
	"""doc_event (PR/PI before_validate, Payment Entry validate): block any
	downstream document that references an executive-held PO. Reads
	item.purchase_order unconditionally — also closes the native PI-from-PR
	path, which skips core's PO status check when purchase_receipt is set."""
	po_names = set()
	if doc.doctype in ("Purchase Receipt", "Purchase Invoice"):
		for item in (doc.get("items") or []):
			if item.get("purchase_order"):
				po_names.add(item.get("purchase_order"))
	elif doc.doctype == "Payment Entry":
		for ref in (doc.get("references") or []):
			if ref.get("reference_doctype") == "Purchase Order" and ref.get("reference_name"):
				po_names.add(ref.get("reference_name"))
	if not po_names:
		return
	# Restart-before-migrate window: column may not exist yet — fail open, not 500.
	if not frappe.db.has_column("Purchase Order", "ts_po_on_hold"):
		return
	held = frappe.get_all("Purchase Order",
		filters={"name": ["in", sorted(po_names)], "ts_po_on_hold": 1},
		pluck="name")
	if held:
		frappe.throw(
			_("Cannot proceed — Purchase Order(s) on hold: {0}. An executive (CEO/MD) must Resume the PO first.").format(
				frappe.utils.escape_html(", ".join(held))
			),
			title=_("PO On Hold"),
		)


# ═══════════════════════════════════════════════════════════════════════
#  PO-SPECIFIC HANDLERS
# ═══════════════════════════════════════════════════════════════════════

def _warn_if_over_budget(doc):
	"""Show the creator a NON-BLOCKING budget warning at 'Submit for Approval' when the PO
	breaches its cost-center budget, so an over-budget PO is no longer a surprise that only
	surfaces later at the CEO (via the budget-override approval).

	Uses the project's own cost-center budget engine (detect_budget_breach_for_po — the same
	one the v2.10.0 override divert uses), NOT ERPNext's account-based native budget (which
	rarely matches these POs). It is READ-ONLY and does NOT change routing: an over-budget PO
	still proceeds, and (for non-MR POs) still diverts to the CEO Budget Override Approval
	exactly as before. Fail-soft — any error here is swallowed so a heads-up warning can never
	stop a submit.
	"""
	try:
		from trustbit_ethanol.ts_gate_entry.ts_budget import detect_budget_breach_for_po

		breach = detect_budget_breach_for_po(doc)
		if not breach.get("has_breach"):
			return

		shortfall = max(
			flt(breach.get("annual_breach_delta", 0)),
			flt(breach.get("monthly_breach_delta", 0)),
		)
		cur = {"fieldtype": "Currency"}
		frappe.msgprint(
			_(
				"⚠ This Purchase Order exceeds the budget for <b>{0}</b>.<br><br>"
				"Annual Budget: {1}<br>"
				"Already Committed (POs): {2}<br>"
				"Already Spent (Invoices): {3}<br>"
				"Available: {4}<br>"
				"This PO: {5}<br>"
				"<b>Over budget by: {6}</b><br><br>"
				"You can still submit this PO — reduce the amount to fit the budget, "
				"or proceed to route it for the required budget approval."
			).format(
				breach.get("cost_center", ""),
				frappe.format_value(breach.get("annual_budget_amount", 0), cur),
				frappe.format_value(breach.get("annual_committed_amount", 0), cur),
				frappe.format_value(breach.get("annual_spent_amount", 0), cur),
				frappe.format_value(breach.get("annual_available", 0), cur),
				frappe.format_value(breach.get("source_amount", 0), cur),
				frappe.format_value(shortfall, cur),
			),
			title=_("Budget Warning"),
			indicator="orange",
		)
	except Exception:
		# A heads-up warning must never block submission.
		pass


def _warn_if_po_differs_from_mr(doc):
	"""Non-blocking warning at 'Submit for Approval' when PO lines deviate from their source
	Material Request — a different QUANTITY (any difference), or a different PRICE where the MR
	line set a rate — so the approver knows the PO no longer matches the approved MR. Read-only
	and fail-soft (a heads-up warning must never block a submit).

	Quantity is compared in stock UOM (stock_qty) so a UOM change does not false-trigger, and is
	aggregated per source MR line (one MR line may be split across several PO lines). Price is
	only checked for lines whose MR line carries a rate (>0) — most MRs here do not set a rate.
	"""
	try:
		from collections import defaultdict

		def _q(v):
			v = flt(v)
			return str(int(v)) if v == int(v) else ("%s" % v)

		tol = 0.01
		mri_names = set()
		po_sqty_by_mri = defaultdict(float)
		price_rows = []  # (item_code, mri, po_rate)
		for it in (doc.get("items") or []):
			mri = it.get("material_request_item")
			if not mri:
				continue
			mri_names.add(mri)
			po_sqty_by_mri[mri] += flt(it.get("stock_qty"))
			price_rows.append((it.get("item_code"), mri, flt(it.get("rate"))))

		if not mri_names:
			return

		mr_item = {}
		for mri in mri_names:
			mr_item[mri] = frappe.db.get_value(
				"Material Request Item", mri,
				["item_code", "stock_qty", "stock_uom", "rate"], as_dict=True,
			)

		cur = {"fieldtype": "Currency"}
		lines = []
		# Quantity deviations (aggregated per MR line, compared in stock UOM)
		for mri, po_sqty in po_sqty_by_mri.items():
			mv = mr_item.get(mri)
			if not mv:
				continue
			if abs(po_sqty - flt(mv.stock_qty)) > tol:
				lines.append(_("• <b>{0}</b> — quantity: MR {1} → PO {2} {3}").format(
					mv.item_code, _q(mv.stock_qty), _q(po_sqty), mv.stock_uom or ""))
		# Price deviations (only where the MR line set a rate)
		for item_code, mri, po_rate in price_rows:
			mv = mr_item.get(mri)
			if not mv or flt(mv.rate) <= 0:
				continue
			if abs(po_rate - flt(mv.rate)) > tol:
				lines.append(_("• <b>{0}</b> — price: MR {1} → PO {2}").format(
					item_code,
					frappe.format_value(flt(mv.rate), cur),
					frappe.format_value(po_rate, cur)))

		if not lines:
			return

		frappe.msgprint(
			_(
				"⚠ This Purchase Order differs from its Material Request:<br><br>"
				"{0}<br><br>"
				"You can still submit — please confirm the change is intended."
			).format("<br>".join(lines)),
			title=_("PO differs from Material Request"),
			indicator="orange",
		)
	except Exception:
		# A heads-up warning must never block submission.
		pass


def _submit_po_for_approval(doc):
	"""Submit a PO for approval using category-based routing."""
	_block_if_on_hold(doc)  # v2.28 — executive hold freezes the chain
	_validate_po_submittable(doc)

	# Non-blocking creator-facing budget warning: if this PO breaches its cost-center
	# budget, show the shortfall now (at 'Submit for Approval') instead of letting it
	# surface only at the CEO. Does NOT block and does NOT change routing — the existing
	# v2.10.0 override divert below still runs unchanged.
	_warn_if_over_budget(doc)

	# Non-blocking creator-facing MR-variance warning: if any PO line differs from its
	# source Material Request (quantity, or price where the MR set a rate), show the
	# deviations now so the approver knows the PO doesn't match the approved MR.
	_warn_if_po_differs_from_mr(doc)

	_cc_route_checks(doc)  # 5 Dec 2026 — refused before a budget override is made

	diverted = _maybe_divert_po_for_budget(doc)
	if diverted:
		return diverted
	return _start_po_approval_chain(doc)


def _maybe_divert_po_for_budget(doc, from_state="Draft"):
	"""v2.10.0 budget fork, split out v2.72.0 so first submit AND resubmit share it
	(PO twin of _maybe_divert_mr_for_budget). Returns the response dict when the PO
	was diverted to 'Pending Budget Override', else None."""
	# v2.10.0 — Budget breach detection.
	# Kill switch ON (default): breach diverts PO to 'Pending Budget Override' and
	#   auto-creates a TS Budget Override Approval doc. NO throw.
	# Kill switch OFF: legacy hard-throw behavior preserved via validate_budget_on_po_submit.
	#
	# v2.10.0.3 — PO inherited from an approved Material Request bypasses the
	# breach detector. The MR was the gating event in the procurement lifecycle
	# (it either fit budget at submit, or was approved through the override flow
	# itself). Re-checking at PO submit produced false positives on every MR→PO
	# conversion. Trade-off: PO line rates inflated beyond MR estimate aren't
	# re-vetted here; the actual GL spend at PI/payment posting catches real
	# overruns. Standalone POs (no item.material_request) still hit the check.
	# Fail-closed: forged `material_request` values that don't reference an
	# Approved + submitted MR are ignored — every claimed MR must verify.
	# v2.29.2 — the bypass NARROWS: "the MR was the gating event" holds only if
	# (1) EVERY line traces to an MR — a mixed PO's standalone lines were never
	#     vetted anywhere,
	# (2) every claimed MR verifies (unchanged, fail-closed), and
	# (3) every claimed MR was actually breach-checkable at its own submit — an
	#     MR with any unrated item was skipped there (mr_no_rate), so its PO
	#     must be checked here, the first document in the chain with real amounts.
	claimed_mr_names = {
		item.get("material_request")
		for item in (doc.get("items") or [])
		if item.get("material_request")
	}
	every_line_mr_sourced = bool(doc.get("items")) and all(
		item.get("material_request") for item in doc.get("items")
	)
	po_has_mr_source = False
	if claimed_mr_names and every_line_mr_sourced:
		verified = frappe.db.count(
			"Material Request",
			filters={
				"name": ["in", list(claimed_mr_names)],
				"docstatus": 1,
				"ts_mr_status": "Approved",
				"company": doc.company,  # defense-in-depth: same-company MR only
			},
		)
		if verified == len(claimed_mr_names):
			from trustbit_ethanol.ts_gate_entry.ts_budget import mr_amount_is_resolvable

			po_has_mr_source = all(mr_amount_is_resolvable(n) for n in claimed_mr_names)
	settings = frappe.get_single("TS Settings")
	if not po_has_mr_source and cint(settings.enable_budget_check) and not frappe.flags.get("in_budget_override_approval"):
		from trustbit_ethanol.ts_gate_entry.ts_budget import (
			_is_override_flow_enabled as _bo_enabled,
			detect_budget_breach_for_po,
		)

		if _bo_enabled():
			breach = detect_budget_breach_for_po(doc)
			if breach.get("has_breach"):
				from trustbit_ethanol.ts_gate_entry.ts_budget_override import (
					create_budget_override_for_doc,
				)

				override = create_budget_override_for_doc("Purchase Order", doc.name)
				frappe.flags.in_budget_override_approval = True
				try:
					doc.db_set({
						"ts_approval_status": "Pending Budget Override",
						"ts_budget_override_ref": override["name"],
						"ts_budget_breach_flag": 1,
						"ts_amount_at_submission": flt(doc.grand_total),
						"ts_submitted_by": frappe.session.user,
						"ts_last_action": f"Held pending budget approval on {now_datetime().strftime('%d %b %Y %H:%M')}",
					}, update_modified=True)
				finally:
					frappe.flags.in_budget_override_approval = False
				# v2.10.0.1 — Lesson 238 best-effort audit log.
				# TS Approval Log action Select doesn't include "Held for Budget Override" yet
				# (will be added via PropertySetter in a follow-up). Wrap so the docstatus
				# transition + override creation NEVER block on the audit row.
				try:
					_log_approval_action(
						doc,
						"Held for Budget Override",
						from_state,
						"Pending Budget Override",
						comment=f"Linked override: {override['name']} ({breach.get('breach_type')})",
						po_amount=flt(doc.grand_total),
						step_order=0,
						purchase_category=doc.get("ts_purchase_category") or "",
					)
				except Exception:
					try:
						frappe.log_error(
							title="budget override log skipped (PO)",
							message=f"doc={doc.name} override={override['name']} err={frappe.get_traceback()[:500]}",
						)
					except Exception:
						pass
				return {
					"status": "ok",
					"next_state": "Pending Budget Override",
					"override": override["name"],
				}
		else:
			# Kill switch OFF — legacy hard-throw.
			validate_budget_on_po_submit(doc)
	return None


def _start_po_approval_chain(doc):
	"""First-submit routing, after the budget check: category → rule → first step."""
	status = doc.ts_approval_status
	if status and status not in ("", "Draft", "Not Submitted"):
		frappe.throw(_("This PO is already in the approval chain (status: {0})").format(status))

	# Resolve category from PO items → Item Group → TS Purchase Category (+ Cost Center way)
	route = _route_po(doc)
	category, rule_name = route["category"], route["rule"]
	rule = frappe.get_doc("TS PO Approval Rule", rule_name)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)

	# Self-skip: if creator has step 1's role, start at step 2
	target = _get_target_step_with_skip(steps, frappe.session.user)
	next_state = f"Pending {target.role_label or target.role}"

	_log_approval_action(doc, "Submitted", "Draft", next_state,
		po_amount=flt(doc.grand_total),
		step_order=target.step_order, purchase_category=category)

	# Track if self-skip was impossible (single-step rule where submitter has the role)
	# In this case, self-approval must be allowed or the PO would be stuck forever
	self_skip_impossible = (target == steps[0] and target.role in frappe.get_roles(frappe.session.user) and len(steps) == 1)

	doc.db_set({
		"ts_approval_status": next_state,
		"ts_purchase_category": category,
		"ts_approval_rule": rule_name,
		"ts_current_step": target.step_order,
		"ts_total_steps": len(steps),
		"ts_can_send_to_md": 0,
		"ts_submitted_by": frappe.session.user,
		"ts_self_skip_impossible": 1 if self_skip_impossible else 0,
		"ts_amount_at_submission": flt(doc.grand_total),
		"ts_route_basis": route["basis"],
		"ts_md_line_used": route["line"],
		"ts_last_action": f"Submitted for approval on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	_send_approval_notification(doc, "pending_approval",
		_get_role_users(target.role),
		extra={"next_role": target.role_label or target.role})

	return {"status": "ok", "next_state": next_state}


def _approve_po(doc, comment=""):
	"""Approve/Review/Forward a PO based on the current step's action_type."""
	_block_if_on_hold(doc)  # v2.28 — executive hold freezes the chain
	_validate_po_is_pending(doc)
	_validate_not_self_approving(doc)
	_validate_amount_unchanged(doc)

	# v2.10.0 — Block normal-route approval while a budget override is still pending.
	# (The override approval endpoint itself sets frappe.flags.in_budget_override_approval
	# to bypass this check during the resume transition.)
	if doc.get("ts_approval_status") == "Pending Budget Override" and not frappe.flags.get(
		"in_budget_override_approval"
	):
		ref = doc.get("ts_budget_override_ref")
		frappe.throw(
			_("This PO is awaiting CEO budget-override approval ({0}). Approve the override first.").format(
				ref or "(unlinked)"
			)
		)

	if not doc.ts_approval_rule:
		frappe.throw(_("This PO has no approval rule set. Please resubmit."))

	rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(doc.ts_current_step)

	current_step = next((s for s in steps if s.step_order == current_step_order), None)
	if not current_step:
		frappe.throw(_("Current approval step not found"))

	# Validate user has the current step's role (or higher step role for override)
	user_roles = frappe.get_roles(frappe.session.user)
	can_act = False
	for step in steps:
		if step.step_order >= current_step_order and step.role in user_roles:
			can_act = True
			break
	if not can_act:
		frappe.throw(_("You don't have permission to act on this PO at this step"))

	po_amount = flt(doc.grand_total)
	current_state = doc.ts_approval_status
	# Use the acting user's actual approval role (not the step's role) for display
	role_display = _get_user_step_role(doc, current_step_order)

	if current_step.action_type == "Final Approve":
		# FINAL APPROVAL — submit the PO
		_log_approval_action(doc, "Final Approved", current_state, "Approved",
			comment=comment, po_amount=po_amount,
			step_order=current_step_order, purchase_category=doc.ts_purchase_category)

		doc.db_set({
			"ts_approval_status": "Approved",
			"ts_approved_by": frappe.session.user,
			"ts_approved_date": now_datetime(),
			"ts_can_send_to_md": 0,
			"ts_last_action": f"Final Approved by {role_display} on {now_datetime().strftime('%d %b %Y %H:%M')}",
		}, update_modified=True)

		# Submit the PO (docstatus 0 → 1)
		doc.reload()
		doc.submit()

		# Notify all stakeholders
		all_users = _get_chain_users(doc)
		if doc.ts_submitted_by:
			all_users.add(doc.ts_submitted_by)
		_send_approval_notification(doc, "final_approved", list(all_users),
			extra={"approved_by": role_display})
		_send_post_approval_notification(doc, "approval")

		return {"status": "approved", "message": f"PO {doc.name} has been final approved and submitted"}

	else:
		# REVIEW or APPROVE — forward to next step
		next_step = _get_next_step(steps, current_step_order)

		if next_step and next_step.is_manual_trigger:
			# Next step is MD (manual trigger) — mark current step as done, show "Send to MD" button
			action_label = "Reviewed" if current_step.action_type == "Review" else "Approved"
			_log_approval_action(doc, action_label, current_state,
				f"Awaiting Send to {next_step.role_label or next_step.role}",
				comment=comment, po_amount=po_amount,
				step_order=current_step_order, purchase_category=doc.ts_purchase_category)

			doc.db_set({
				"ts_approval_status": f"Awaiting Send to {next_step.role_label or next_step.role}",
				"ts_can_send_to_md": 1,
				"ts_last_action": f"{action_label} by {role_display} on {now_datetime().strftime('%d %b %Y %H:%M')} — awaiting manual send to {next_step.role_label or next_step.role}",
			}, update_modified=True)

			return {"status": "awaiting_md", "message": f"PO reviewed. CEO must now send to {next_step.role_label or next_step.role}."}

		elif next_step:
			# Auto-forward to next step
			next_label = next_step.role_label or next_step.role
			next_state = f"Pending {next_label}"
			action_label = "Reviewed" if current_step.action_type == "Review" else "Forwarded"

			_log_approval_action(doc, action_label, current_state, next_state,
				comment=comment, po_amount=po_amount,
				step_order=current_step_order, purchase_category=doc.ts_purchase_category)

			doc.db_set({
				"ts_approval_status": next_state,
				"ts_current_step": next_step.step_order,
				"ts_can_send_to_md": 0,
				"ts_last_action": f"{action_label} by {role_display} to {next_label} on {now_datetime().strftime('%d %b %Y %H:%M')}",
			}, update_modified=True)

			_send_approval_notification(doc, "pending_approval",
				_get_role_users(next_step.role),
				extra={"forwarded_by": role_display, "next_role": next_label})

			return {"status": "forwarded", "next_state": next_state}

		else:
			frappe.throw(_("No next approval step configured. Cannot forward."))


# ═══════════════════════════════════════════════════════════════════════
#  MR-SPECIFIC HANDLERS (cost-center-based routing)
# ═══════════════════════════════════════════════════════════════════════

def _submit_mr_for_approval(doc):
	"""Submit MR for approval — routes by Cost Center."""
	_block_if_mr_transfer(doc)  # v2.9.9 — Transfer uses ts_mr_transfer endpoints
	if doc.docstatus != 0:
		frappe.throw(_("Only Draft Material Requests can be submitted for approval"))

	if not (doc.get("items") or []):
		frappe.throw(_("MR must have at least one item to submit for approval"))

	status = doc.ts_mr_status
	if status and status not in ("", "Draft", "Not Submitted"):
		frappe.throw(_("This MR is already in the approval chain (status: {0})").format(status))

	cost_center = _get_mr_cost_center(doc)
	if not cost_center:
		frappe.throw(_("Cost Center is required for MR approval routing. Please set it on the MR or its items."))

	# v2.10.0 — Budget breach detection (extracted to a helper in v2.29.2 so the
	# resubmit path shares it). Runs BEFORE route selection so a breach diverts
	# straight to override approval.
	if _maybe_divert_mr_for_budget(doc, from_state="Draft"):
		return "Pending Budget Override"

	route_name = _find_mr_route(cost_center, doc.material_request_type)
	if not route_name:
		frappe.throw(_("No MR approval route configured for Cost Center: {0}").format(cost_center))

	route_doc = frappe.get_doc("TS MR Approval Route", route_name)
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)

	# Self-skip (role-based) + CC config skip (no Reviewer for step)
	target = _get_target_step_for_mr(steps, frappe.session.user, cost_center, route=route_doc)
	next_state = f"Pending {target.role_label or target.role}"

	# Track if self-skip was impossible (single-step route where submitter has the role)
	self_skip_impossible = (target == steps[0] and target.role in frappe.get_roles(frappe.session.user) and len(steps) == 1)

	_log_mr_action(doc, "Submitted", "Draft", next_state,
		step_order=target.step_order, purchase_category=route_name)

	doc.db_set({
		"ts_mr_status": next_state,
		"ts_mr_route": route_name,
		"ts_mr_approval_route": route_name,
		"ts_mr_current_step": target.step_order,
		"ts_mr_total_steps": len(steps),
		"ts_mr_submitted_by": frappe.session.user,
		"ts_mr_self_skip_impossible": 1 if self_skip_impossible else 0,
	}, update_modified=True)

	# CC-aware notification: notify only mapped users if CC config exists
	cost_center = _get_mr_cost_center(doc)
	cc_config = get_cc_config(cost_center)
	recipients = []
	if cc_config:
		recipients = get_cc_users_for_step(cc_config, target.step_order, route=route_doc)
	if not recipients:
		recipients = _get_role_users(target.role)

	_send_approval_notification(doc, "mr_pending", recipients,
		extra={"next_role": target.role_label or target.role})

	return next_state


def _approve_mr(doc, comment=""):
	"""Approve/Review MR based on current step."""
	_block_if_mr_transfer(doc)  # v2.9.9

	# v2.10.0 — Block normal-route approval while a budget override is still pending.
	if doc.get("ts_mr_status") == "Pending Budget Override" and not frappe.flags.get(
		"in_budget_override_approval"
	):
		ref = doc.get("ts_budget_override_ref")
		frappe.throw(
			_("This MR is awaiting CEO budget-override approval ({0}). Approve the override first.").format(
				ref or "(unlinked)"
			)
		)

	if not (doc.ts_mr_status or "").startswith("Pending"):
		frappe.throw(_("This MR is not pending approval (status: {0})").format(doc.ts_mr_status))

	# Prevent self-approval — check both creator and submitter
	# Exception: when self-skip was impossible (single-step route where submitter has the only role)
	mr_self_skip_impossible = cint(doc.ts_mr_self_skip_impossible) if hasattr(doc, "ts_mr_self_skip_impossible") else 0
	mr_submitted_by = doc.ts_mr_submitted_by if hasattr(doc, "ts_mr_submitted_by") else None
	if not mr_self_skip_impossible:
		if doc.owner == frappe.session.user:
			frappe.throw(_("You cannot approve a Material Request that you created."))
		if mr_submitted_by and mr_submitted_by == frappe.session.user:
			frappe.throw(_("You cannot approve a Material Request that you submitted for approval."))

	route_name = doc.ts_mr_approval_route
	if not route_name:
		frappe.throw(_("This MR has no approval route set. Please resubmit."))

	route_doc = frappe.get_doc("TS MR Approval Route", route_name)
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(doc.ts_mr_current_step)

	current_step = next((s for s in steps if s.step_order == current_step_order), None)
	if not current_step:
		frappe.throw(_("Current MR approval step not found"))

	# Validate user can act — CC config check + role-based higher-level override
	_validate_user_can_act_on_mr(doc)

	role_display = _get_user_mr_step_role(doc, current_step_order) or current_step.role_label or current_step.role
	current_state = doc.ts_mr_status

	if current_step.action_type == "Final Approve":
		# FINAL APPROVAL
		_log_mr_action(doc, "Final Approved", current_state, "Approved",
			comment=comment, step_order=current_step_order, purchase_category=route_name)

		doc.db_set({
			"ts_mr_status": "Approved",
			"ts_mr_approved_by": frappe.session.user,
			"ts_mr_approved_date": now_datetime(),
		}, update_modified=True)

		# Submit the MR (docstatus 0 → 1). v2.52.0: the flag is the ONLY thing
		# mr_before_submit_block_direct accepts (payload status strings are
		# forgeable); set it on the reloaded instance, L176 try/finally.
		doc.reload()
		doc.flags.ts_approval_workflow_call = True
		try:
			doc.submit()
		finally:
			doc.flags.pop("ts_approval_workflow_call", None)

		# Notify owner + CC Notify Only users (Purchase team for MR→PO conversion)
		notify_only = []
		cc_config = get_cc_config(_get_mr_cost_center(doc))
		if cc_config:
			notify_only = get_cc_notify_only_users(cc_config)
		# v2.59.0 — the groups ticked in TS Notification Audience (default: owner +
		# notify-only + Purchase Manager/User). audience() never raises.
		from trustbit_ethanol.ts_gate_entry.ts_notification_routing import audience
		# v2.75.0 — the cost centre's own Department Head (same rule as the inspection notices).
		try:
			from trustbit_ethanol.ts_gate_entry.doctype.ts_material_inspection.ts_material_inspection import _department_heads
			heads = _department_heads(doc.name, doc.owner)
		except Exception:
			heads = []
		mr_approved_recipients = audience("mr_approved", raised_by=doc.owner, dept_heads=heads, cc_notify=notify_only)
		_send_approval_notification(doc, "mr_approved", mr_approved_recipients,
			extra={"approved_by": role_display})
		_send_post_approval_notification(doc, "mr_approval")

		return {"status": "approved", "message": f"MR {doc.name} has been approved and submitted"}

	else:
		# REVIEW — forward to next step
		next_step = _get_next_step(steps, current_step_order)
		if not next_step:
			frappe.throw(_("No next MR approval step configured. Cannot forward."))

		next_label = next_step.role_label or next_step.role
		next_state = f"Pending {next_label}"

		_log_mr_action(doc, "Reviewed", current_state, next_state,
			comment=comment, step_order=current_step_order, purchase_category=route_name)

		doc.db_set({
			"ts_mr_status": next_state,
			"ts_mr_current_step": next_step.step_order,
		}, update_modified=True)

		# CC-aware notification (with fallback to role-based)
		cost_center = _get_mr_cost_center(doc)
		cc_config = get_cc_config(cost_center)
		recipients = []
		if cc_config:
			recipients = get_cc_users_for_step(cc_config, next_step.step_order, route=route_doc)
		if not recipients:
			recipients = _get_role_users(next_step.role)

		_send_approval_notification(doc, "mr_pending", recipients,
			extra={"forwarded_by": role_display, "next_role": next_label})

		return {"status": "forwarded", "next_state": next_state}


def _maybe_divert_mr_for_budget(doc, from_state="Draft"):
	"""v2.10.0 budget fork, extracted v2.29.2 so first-submit AND resubmit share it.

	Returns True when the MR was diverted to 'Pending Budget Override'.
	When the check cannot run because items lack rates (mr_no_rate), warns loudly
	instead of skipping silently, then lets the MR route normally.
	"""
	settings = frappe.get_single("TS Settings")
	if not cint(settings.enable_budget_check) or frappe.flags.get("in_budget_override_approval"):
		return False
	from trustbit_ethanol.ts_gate_entry.ts_budget import (
		_is_override_flow_enabled as _bo_enabled,
		detect_budget_breach_for_mr,
	)

	if not _bo_enabled():
		return False
	breach = detect_budget_breach_for_mr(doc)
	if breach.get("reason") == "mr_no_rate":
		_warn_budget_check_skipped(doc)
		return False
	if not breach.get("has_breach"):
		return False
	from trustbit_ethanol.ts_gate_entry.ts_budget_override import (
		create_budget_override_for_doc,
	)

	override = create_budget_override_for_doc("Material Request", doc.name)
	frappe.flags.in_budget_override_approval = True
	try:
		fields = {
			"ts_mr_status": "Pending Budget Override",
			"ts_budget_override_ref": override["name"],
			"ts_budget_breach_flag": 1,
			"ts_mr_submitted_by": frappe.session.user,
		}
		if from_state == "Revised":
			fields["ts_mr_revision_reason"] = ""
		doc.db_set(fields, update_modified=True)
	finally:
		frappe.flags.in_budget_override_approval = False
	# v2.10.0.1 — Lesson 238 best-effort audit log (see PO branch above).
	try:
		_log_mr_action(
			doc,
			"Held for Budget Override",
			from_state,
			"Pending Budget Override",
			step_order=0,
			purchase_category=breach.get("breach_type") or "",
		)
	except Exception:
		try:
			frappe.log_error(
				title="budget override log skipped (MR)",
				message=f"doc={doc.name} override={override['name']} err={frappe.get_traceback()[:500]}",
			)
		except Exception:
			pass
	return True


def _warn_budget_check_skipped(doc):
	"""v2.29.2 — the mr_no_rate skip used to be silent; a skip nobody can see is
	indistinguishable from a passing check. Durable trace first, msgprint second,
	and neither may ever block the submit (Lesson 238)."""
	from frappe.utils import escape_html

	cc = escape_html(_get_mr_cost_center(doc) or "")
	try:
		doc.add_comment(
			"Comment",
			text=_(
				"Budget check skipped — one or more items have no rate, so this "
				"Material Request could not be compared against the {0} budget. "
				"It continues through the normal approval route unchecked."
			).format(cc or _("cost centre")),
		)
	except Exception:
		frappe.clear_messages()  # L276 — a caught exception still leaks its message
		try:
			frappe.log_error(
				title="budget check skipped (MR)",
				message=f"doc={doc.name} cc={doc.get('cost_center')} — comment write failed: {frappe.get_traceback()[:500]}",
			)
		except Exception:
			pass
	frappe.msgprint(
		_(
			"Budget check skipped: this Material Request has items without rates, so "
			"it could not be checked against the cost-centre budget. Add an estimated "
			"rate on every item if you want it budget-checked. The request will "
			"continue for approval as normal."
		),
		title=_("Budget Check Skipped"),
		indicator="orange",
	)


def _block_if_budget_override_pending(doc):
	"""v2.29.2 — freeze Revise/Reject while a budget override awaits the CEO.

	Only an override actively 'Pending CEO' blocks. A Cancelled/Rejected/missing
	override leaves Revise open on purpose: after cancel_budget_override the
	source doc can only move again via Revise → Resubmit, so blocking
	unconditionally would strand it forever. On resubmit both re-run the
	budget fork (MR: _maybe_divert_mr_for_budget; PO since v2.72.0:
	_maybe_divert_po_for_budget), so a cancelled override cannot slip back
	into the chain unchecked.
	"""
	status_field = "ts_approval_status" if doc.doctype == "Purchase Order" else "ts_mr_status"
	if doc.get(status_field) != "Pending Budget Override":
		return
	if frappe.flags.get("in_budget_override_approval"):
		return
	from trustbit_ethanol.ts_gate_entry.ts_budget_override import _find_active_override

	override = _find_active_override(doc.doctype, doc.name)
	if override and override.get("status") == "Pending CEO":
		frappe.throw(
			_(
				"This {0} is awaiting CEO budget-override approval ({1}). "
				"It cannot be revised or rejected while that decision is pending."
			).format(_(doc.doctype), override.get("name"))
		)


def _revise_mr(doc, reason, comment=""):
	"""Revise MR — send back to creator."""
	_block_if_mr_transfer(doc)  # v2.9.9
	_block_if_budget_override_pending(doc)  # v2.29.2 — after transfer guard (test-pinned order)
	if not (doc.ts_mr_status or "").startswith("Pending"):
		frappe.throw(_("This MR is not pending approval (status: {0})").format(doc.ts_mr_status))

	_validate_user_can_act_on_mr(doc)

	current_step = cint(doc.ts_mr_current_step)
	role_display = _get_user_mr_step_role(doc, current_step)
	current_state = doc.ts_mr_status

	_log_mr_action(doc, "Revised", current_state, "Revised",
		comment=comment or reason, step_order=current_step,
		purchase_category=doc.ts_mr_approval_route)

	doc.db_set({
		"ts_mr_status": "Revised",
		"ts_mr_revision_reason": reason,
	}, update_modified=True)

	notify_users = list(set(filter(None, [doc.owner, doc.ts_mr_submitted_by])))
	_send_approval_notification(doc, "mr_revised", notify_users,
		extra={"revised_by": role_display, "reason": reason})

	return {"status": "revised"}


def _reject_mr(doc, reason, comment=""):
	"""Reject MR."""
	_block_if_mr_transfer(doc)  # v2.9.9
	_block_if_budget_override_pending(doc)  # v2.29.2 — after transfer guard (test-pinned order)
	if not (doc.ts_mr_status or "").startswith("Pending"):
		frappe.throw(_("This MR is not pending approval (status: {0})").format(doc.ts_mr_status))

	_validate_user_can_act_on_mr(doc)

	current_step = cint(doc.ts_mr_current_step)
	role_display = _get_user_mr_step_role(doc, current_step)
	current_state = doc.ts_mr_status

	_log_mr_action(doc, "Rejected", current_state, "Rejected",
		comment=comment or reason, step_order=current_step,
		purchase_category=doc.ts_mr_approval_route)

	doc.db_set({
		"ts_mr_status": "Rejected",
	}, update_modified=True)

	# Rejected MR stays as Draft with "Rejected" status — fields are locked in JS
	# (cancel() is invalid on Draft docs; docstatus 0 → 2 is not allowed by Frappe)

	notify_users = list(set(filter(None, [doc.owner, doc.ts_mr_submitted_by])))
	_send_approval_notification(doc, "mr_rejected", notify_users,
		extra={"rejected_by": role_display, "reason": reason})
	_send_post_approval_notification(doc, "mr_rejection")

	return {"status": "rejected"}


def _resubmit_mr(doc):
	"""Resubmit a revised MR."""
	if doc.ts_mr_status != "Revised":
		frappe.throw(_("Only revised MRs can be resubmitted"))

	mr_submitted_by = doc.ts_mr_submitted_by if hasattr(doc, "ts_mr_submitted_by") else None
	allowed_users = {doc.owner, "Administrator"}
	if mr_submitted_by:
		allowed_users.add(mr_submitted_by)
	if frappe.session.user not in allowed_users:
		frappe.throw(_("Only the MR creator or original submitter can resubmit after revision"))

	# v2.29.2 — a resubmitted MR re-enters the budget gate: amounts may have
	# changed during revision, and the cancel-override dialog's promise
	# ("Re-submit will create a fresh override request") must be true.
	if _maybe_divert_mr_for_budget(doc, from_state="Revised"):
		return {"status": "resubmitted", "next_state": "Pending Budget Override"}

	cost_center = _get_mr_cost_center(doc)
	route_name = _find_mr_route(cost_center, doc.material_request_type)
	if not route_name:
		frappe.throw(_("No MR approval route configured for Cost Center: {0}").format(cost_center))

	route_doc = frappe.get_doc("TS MR Approval Route", route_name)
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)

	target = _get_target_step_for_mr(steps, frappe.session.user, cost_center, route=route_doc)
	next_state = f"Pending {target.role_label or target.role}"

	_log_mr_action(doc, "Resubmitted", "Revised", next_state,
		step_order=target.step_order, purchase_category=route_name)

	doc.db_set({
		"ts_mr_status": next_state,
		"ts_mr_route": route_name,
		"ts_mr_approval_route": route_name,
		"ts_mr_current_step": target.step_order,
		"ts_mr_total_steps": len(steps),
		"ts_mr_submitted_by": frappe.session.user,
		"ts_mr_revision_reason": "",
	}, update_modified=True)

	# CC-aware notification (with fallback to role-based)
	cc_config = get_cc_config(cost_center)
	recipients = []
	if cc_config:
		recipients = get_cc_users_for_step(cc_config, target.step_order, route=route_doc)
	if not recipients:
		recipients = _get_role_users(target.role)
	_send_approval_notification(doc, "mr_pending", recipients,
		extra={"next_role": target.role_label or target.role, "resubmitted": True})

	return {"status": "resubmitted"}


# ═══════════════════════════════════════════════════════════════════════
#  CATEGORY & RULE ROUTING (PO)
# ═══════════════════════════════════════════════════════════════════════

def _resolve_po_category(doc, md=None, amount=None):
	"""Auto-detect TS Purchase Category from PO items → Item Group mapping."""
	item_codes = [item.item_code for item in (doc.get("items") or []) if item.item_code]
	item_groups = set()
	if item_codes:
		results = frappe.get_all("Item",
			filters={"name": ["in", item_codes]},
			fields=["item_group"],
			pluck="item_group")
		item_groups = set(results)

	if not item_groups:
		settings = frappe.get_single("TS Settings")
		if settings.default_po_category:
			return settings.default_po_category
		frappe.throw(_("Cannot determine purchase category — no items with Item Groups on this PO"))

	# Map each Item Group to its TS Purchase Category (batch query)
	categories = set()
	if item_groups:
		cat_results = frappe.db.sql("""
			SELECT item_group, parent FROM `tabTS Purchase Category Item`
			WHERE item_group IN %s
		""", [list(item_groups)], as_dict=True)
		for row in cat_results:
			categories.add(row.parent)

	if not categories:
		settings = frappe.get_single("TS Settings")
		if settings.default_po_category:
			return settings.default_po_category
		frappe.throw(_(
			"No purchase category mapped for Item Group(s): {0}. "
			"Please configure TS Purchase Category or set a default in TS Settings."
		).format(", ".join(item_groups)))

	if len(categories) == 1:
		return categories.pop()

	# Mixed categories — pick the one with the strictest (most steps) rule
	return _pick_strictest_category(categories, flt(doc.grand_total) if amount is None else amount, md=md)


def _pick_strictest_category(categories, amount, md=None):
	"""Pick the category requiring the most approval steps for this amount."""
	max_steps = 0
	strictest = None

	for cat in categories:
		rule_name = _find_po_approval_rule(cat, amount, md=md)
		if rule_name:
			step_count = frappe.db.count("TS PO Approval Step",
				filters={"parent": rule_name})
			if step_count > max_steps:
				max_steps = step_count
				strictest = cat

	return strictest or list(categories)[0]


def _find_po_approval_rule(category, amount, md=None):
	"""Find the matching TS PO Approval Rule for this category + amount.

	md=None: the Purchase Category way (rules of the Cost Center way are left out).
	md=0/1: the Cost Center way — its rules only, the one whose "MD needed" tick
	equals md; with no rule without the MD the PO takes the one with the MD.
	"""
	cc_way = md is not None
	rules = frappe.get_all("TS PO Approval Rule",
		filters={"purchase_category": category, "is_active": 1, "for_cost_center_way": 1 if cc_way else 0},
		fields=["name", "min_amount", "max_amount", "priority", "md_needed"],
		order_by="priority asc")

	fits = [r for r in rules if amount >= flt(r.min_amount)
		and (flt(r.max_amount) == 0 or amount <= flt(r.max_amount))]
	if cc_way:
		fits = [r for r in fits if cint(r.md_needed) == md] or [r for r in fits if cint(r.md_needed)]
	if fits:
		return fits[0].name

	frappe.throw(_(
		"No approval rule configured for category '{0}' at amount {1}. "
		"Please configure TS PO Approval Rule."
	).format(category, frappe.format_value(amount, {"fieldtype": "Currency"})))


# ── 5 Dec 2026: PO approval by Cost Center + amount (second way, one switch) ──
_CC_LIMIT_DT = "TS PO Cost Center Limit"


def _po_route_by_cost_center():
	"""The switch TS Settings.ts_po_approval_basis. Only the exact value
	"Cost Center" turns the Cost Center way on; blank, any other value or a
	read error = the Purchase Category way (read from tabSingles, as _rgp_routing_enabled)."""
	try:
		val = frappe.db.sql(
			"""SELECT value FROM `tabSingles`
			   WHERE doctype = 'TS Settings' AND field = 'ts_po_approval_basis' LIMIT 1"""
		)
		return bool(val) and (val[0][0] or "") == "Cost Center"
	except Exception:
		frappe.clear_messages()
		return False


def _cc_route_checks(doc):
	"""Cost Center way only: the PO needs a header Cost Center, and a PO made
	from Material Requests must carry the Cost Center of those requests."""
	if not _po_route_by_cost_center():
		return
	if not doc.get("cost_center"):
		frappe.throw(_("Cost Center is required: it decides when the MD must approve this PO."))
	rows = [str(r.idx) for r in (doc.get("items") or []) if r.get("cost_center") and r.cost_center != doc.cost_center]
	if rows:
		frappe.throw(_("Every item row must carry the PO's Cost Center {0}. Change the Cost Center of row(s) {1}.").format(
			doc.cost_center, ", ".join(rows)))
	wrong = []
	for mr in sorted({r.material_request for r in (doc.get("items") or []) if r.get("material_request")}):
		mr_cc = frappe.db.get_value("Material Request", mr, "cost_center") or frappe.db.get_value(
			"Material Request Item", {"parent": mr, "cost_center": ["is", "set"]}, "cost_center")
		if mr_cc != doc.cost_center:
			wrong.append(mr)
	if wrong:
		frappe.throw(_("This PO must carry the Cost Center of its Material Request. "
			"Set the Cost Center of {0} on the PO.").format(", ".join(wrong)))


def _route_po(doc):
	"""The one routing helper: {"category", "rule", "basis", "line"}.
	basis/line are written on the PO as ts_route_basis / ts_md_line_used."""
	if not _po_route_by_cost_center():
		category = _resolve_po_category(doc)
		return {"category": category, "rule": _find_po_approval_rule(category, flt(doc.grand_total)),
			"basis": "", "line": 0}
	amount = flt(doc.get("base_grand_total")) or flt(doc.grand_total)  # rupees
	line = None
	if doc.get("cost_center"):
		line = frappe.db.get_value(_CC_LIMIT_DT,
			{"cost_center": doc.cost_center, "is_active": 1}, "md_approval_from")
	md = 1 if line is None or amount >= flt(line) else 0
	category = _resolve_po_category(doc, md=md, amount=amount)
	return {"category": category, "rule": _find_po_approval_rule(category, amount, md=md),
		"basis": "Cost Center" if line is not None else "Cost Center (no line)", "line": flt(line)}


def _po_route_preview(doc, quiet=True):
	"""Route the PO would take if sent now, for this user (after self-skip):
	{"route": [labels], "note"} or None. quiet: never raises, leaves no message."""
	try:
		r = _route_po(doc)
		steps = sorted(frappe.get_doc("TS PO Approval Rule", r["rule"]).approval_steps,
			key=lambda s: s.step_order)
		target = _get_target_step_with_skip(steps, frappe.session.user)
		return {"route": [s.role_label or s.role for s in steps if s.step_order >= target.step_order],
			"note": _route_note(r["rule"], r["basis"], r["line"], doc.get("cost_center"))}
	except Exception:
		if not quiet:
			raise
		frappe.clear_messages()
		return None


def _route_note(rule_name, basis, line, cost_center):
	"""The "Decided by ..." sentence shown on the PO form."""
	def inr(v):
		return frappe.utils.fmt_money(flt(v), 0, "INR")
	if basis == "Cost Center (no line)":
		return _("Decided by Cost Center: {0} has no limit, so every PO goes to the MD.").format(cost_center or "-")
	if basis == "Cost Center":
		if not flt(line):
			return _("Decided by Cost Center: {0} sends every PO to the MD.").format(cost_center)
		return _("Decided by Cost Center: {0} needs the MD from {1}.").format(cost_center, inr(line))
	r = frappe.db.get_value("TS PO Approval Rule", rule_name,
		["purchase_category", "min_amount", "max_amount"], as_dict=True) if rule_name else None
	if not r:
		return ""
	band = (_("{0} to {1}").format(inr(r.min_amount), inr(r.max_amount)) if flt(r.max_amount)
		else _("from {0}").format(inr(r.min_amount)))
	return _("Decided by Purchase Category: {0}, {1}.").format(r.purchase_category, band)


# ═══════════════════════════════════════════════════════════════════════
#  COST CENTER ROUTING (MR)
# ═══════════════════════════════════════════════════════════════════════

def _get_mr_cost_center(doc):
	"""Get Cost Center from MR — header first, then first item."""
	if hasattr(doc, "cost_center") and doc.cost_center:
		return doc.cost_center

	for item in (doc.get("items") or []):
		if item.cost_center:
			return item.cost_center

	return None


def _rgp_routing_enabled():
	"""v2.46 RGP A1 (decision O-2) — purpose-aware MR routing is armed only while
	TS Settings.ts_rgp_enabled = 1. Fail-CLOSED (L171/172: unset Singles Check
	reads None ⇒ 0 ⇒ routing behaves exactly as pre-v2.46).
	Reads tabSingles DIRECTLY: get_single_value THROWS on a site where the
	Custom Field is absent (seeder not yet run), and the caught throw would
	still leave a red popup in message_log on every MR submit (security M-1).
	"""
	try:
		val = frappe.db.sql(
			"""SELECT value FROM `tabSingles`
			   WHERE doctype = 'TS Settings' AND field = 'ts_rgp_enabled' LIMIT 1"""
		)
		return bool(val) and cint(val[0][0]) == 1
	except Exception:
		frappe.clear_messages()
		return False


def _find_mr_route(cost_center, purpose=None):
	"""Find the TS MR Approval Route for this Cost Center.

	v2.46 RGP A1 — two-pass, purpose-aware (flag-gated, decision O-2):
	Pass 1 (only when a purpose is given AND ts_rgp_enabled=1): an active route
	whose applies_to_purpose matches. A route WITH cost_centers rows must contain
	this CC; a route with NO cost_centers rows is a company-wide wildcard for the
	purpose (enumeration is impossible — _validate_cost_centers forbids a CC on
	two active routes, and every CC is already claimed). Explicit-CC match
	outranks wildcard; name breaks ties (the old LIMIT 1 had no ORDER BY).
	Pass 2 (fallback = legacy behaviour): the original CC-membership lookup,
	restricted to blank-purpose routes so a purpose route can never capture
	other purposes, with a deterministic ORDER BY added.
	"""
	if purpose and _rgp_routing_enabled():
		result = frappe.db.sql("""
			SELECT r.name
			FROM `tabTS MR Approval Route` r
			LEFT JOIN `tabTS MR Route Cost Center` cc
				ON cc.parent = r.name AND cc.cost_center = %(cc)s
			WHERE r.is_active = 1
			  AND r.applies_to_purpose = %(purpose)s
			  AND (cc.cost_center IS NOT NULL
			       OR NOT EXISTS (
			           SELECT 1 FROM `tabTS MR Route Cost Center` x
			           WHERE x.parent = r.name))
			ORDER BY (cc.cost_center IS NULL) ASC, r.name ASC
			LIMIT 1
		""", {"cc": cost_center, "purpose": purpose}, as_dict=True)
		if result:
			return result[0].name

	result = frappe.db.sql("""
		SELECT r.name
		FROM `tabTS MR Approval Route` r
		INNER JOIN `tabTS MR Route Cost Center` cc ON cc.parent = r.name
		WHERE cc.cost_center = %s AND r.is_active = 1
		  AND IFNULL(r.applies_to_purpose, '') = ''
		ORDER BY r.name ASC
		LIMIT 1
	""", cost_center, as_dict=True)

	return result[0].name if result else None


# ═══════════════════════════════════════════════════════════════════════
#  STEP HELPERS
# ═══════════════════════════════════════════════════════════════════════

def _get_target_step_with_skip(steps, user):
	"""Get the first step where user does NOT have the role (self-skip).
	Skips ALL consecutive steps where the submitter holds the role.
	Used for PO approval (no CC config awareness).
	"""
	if not steps:
		frappe.throw(_("No approval steps configured"))

	user_roles = frappe.get_roles(user)

	for step in steps:
		if step.role not in user_roles:
			return step

	# User has roles for ALL steps — return last step with self_skip_impossible
	return steps[-1]


def _get_target_step_for_mr(steps, user, cost_center, route=None):
	"""Get target step for MR with both role-based self-skip AND CC config skip.
	Skips steps where:
	  1. User has the step's role (self-skip), OR
	  2. CC config has no Reviewer/approver for that step (no HOD = skip)
	v2.46: `route` is threaded through so purpose-scoped routes match CC rows by
	ROLE (heterogeneous per-CC step numbering — see _purpose_role_for_step).
	"""
	if not steps:
		frappe.throw(_("No approval steps configured"))

	user_roles = frappe.get_roles(user)
	cc_config = get_cc_config(cost_center) if cost_center else None

	for step in steps:
		# Check 1: Role-based self-skip (user has this step's role)
		if step.role in user_roles:
			continue

		# Check 2: CC config skip — if CC config exists and has NO users for this step,
		# skip it (e.g., Civil CC has no Reviewer/HOD → skip Dept Head step)
		if cc_config and step.action_type == "Review":
			step_users = get_cc_approvers_for_step(cc_config, step.step_order, route=route)
			if not step_users:
				continue

		# This step has a valid approver and user doesn't hold the role — stop here
		return step

	# User has roles for ALL steps (or all skipped) — return last step
	return steps[-1]


def _get_next_step(steps, current_step_order):
	"""Get the next step after current_step_order."""
	for step in sorted(steps, key=lambda s: s.step_order):
		if step.step_order > current_step_order:
			return step
	return None


def _get_user_step_role(doc, current_step_order):
	"""Get the display label for the current user's role at the given step."""
	if not doc.ts_approval_rule:
		return frappe.utils.get_fullname(frappe.session.user)

	rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
	user_roles = frappe.get_roles(frappe.session.user)
	for step in sorted(rule.approval_steps, key=lambda s: s.step_order):
		if step.step_order >= current_step_order and step.role in user_roles:
			return step.role_label or step.role
	return frappe.utils.get_fullname(frappe.session.user)


def _get_user_mr_step_role(doc, current_step_order):
	"""Get the display label for the current user's role at the MR step."""
	if not doc.ts_mr_approval_route:
		return frappe.utils.get_fullname(frappe.session.user)

	route = frappe.get_doc("TS MR Approval Route", doc.ts_mr_approval_route)
	user_roles = frappe.get_roles(frappe.session.user)
	for step in sorted(route.approval_steps, key=lambda s: s.step_order):
		if step.step_order >= current_step_order and step.role in user_roles:
			return step.role_label or step.role
	return frappe.utils.get_fullname(frappe.session.user)


# ═══════════════════════════════════════════════════════════════════════
#  VALIDATION
# ═══════════════════════════════════════════════════════════════════════

def _validate_po_is_pending(doc):
	"""Ensure PO is in a Pending or Awaiting state."""
	status = doc.ts_approval_status or ""
	if not (status.startswith("Pending") or status.startswith("Awaiting")):
		frappe.throw(
			_("This PO is not pending approval (current status: {0}). "
			  "Only POs with 'Pending' or 'Awaiting' status can be acted upon.").format(status or "Draft")
		)


def _validate_not_self_approving(doc):
	"""Prevent the same user who submitted or created from approving their own PO.
	Exception: when self-skip was impossible (single-step rule where submitter has the only role).
	"""
	is_submitter = doc.ts_submitted_by and doc.ts_submitted_by == frappe.session.user
	is_creator = doc.owner and doc.owner == frappe.session.user
	if is_submitter or is_creator:
		if cint(doc.ts_self_skip_impossible):
			return
		frappe.throw(
			_("You cannot approve a PO that you created or submitted for approval. "
			  "A different approver must act on this PO.")
		)


def _validate_user_can_act_on_po(doc):
	"""Validate user has a role that can act on the PO at its current step."""
	if not doc.ts_approval_rule:
		return

	rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(doc.ts_current_step)
	user_roles = frappe.get_roles(frappe.session.user)

	for step in steps:
		if step.step_order >= current_step_order and step.role in user_roles:
			return

	frappe.throw(_("You don't have permission to act on this PO at this step"))


def _mr_actionable_steps(steps, current_step_order):
	"""v2.52.0 Strict Step — route steps whose ROLE may act while the MR sits at
	`current_step_order`.

	Default (every row after deploy): the current step plus every later step — the
	deliberate "higher-level override" (a CEO/AVP can act at a lower step). When the
	CURRENT step row is ticked `strict_step` (TS MR Approval Step Check, configured
	per route by IT Head/CEO/MD), only that row is returned: later-step roles get no
	buttons (_check_user_can_act) and the API refuses (_validate_user_can_act_on_mr)
	until the step clears. The in_avp_deputy bypass runs BEFORE this in the validator
	and is untouched. `.get()` so a route loaded before the column exists degrades to
	today's behaviour instead of raising (fail-open = production parity).
	"""
	cur = cint(current_step_order)
	current = next((s for s in steps if cint(s.step_order) == cur), None)
	if current is not None and cint(current.get("strict_step")):
		return [current]
	return [s for s in steps if cint(s.step_order) >= cur]


def _validate_user_can_act_on_mr(doc):
	"""Validate user has a role that can act on the MR at its current step.
	If CC config exists, also validate user is in the config for this step.

	v2.9.7 — AVP Deputy mode bypass: when frappe.flags.in_avp_deputy is set, the
	caller (ts_avp_deputy.approve_as_avp_deputy) has already validated kill switch
	+ CEO role + Pending AVP status + self-approval. Skip route/CC checks here so
	CEO can act at the AVP step on routes where AVP is the final approver
	(no higher CEO step in the route to enable the standard higher-level override).
	"""
	if getattr(frappe.flags, "in_avp_deputy", False):
		return
	if not doc.ts_mr_approval_route:
		return

	route = frappe.get_doc("TS MR Approval Route", doc.ts_mr_approval_route)
	steps = sorted(route.approval_steps, key=lambda s: s.step_order)
	# For On Hold MRs, use the held step (stored in ts_mr_held_at_step)
	status = doc.ts_mr_status or ""
	if status.startswith("On Hold"):
		current_step_order = cint(doc.ts_mr_held_at_step) if hasattr(doc, "ts_mr_held_at_step") else cint(doc.ts_mr_current_step)
	else:
		current_step_order = cint(doc.ts_mr_current_step)
	user_roles = frappe.get_roles(frappe.session.user)

	# Role check: current + later steps (higher-level override), or ONLY the current
	# step when it is ticked Strict Step (v2.52.0 — see _mr_actionable_steps)
	actionable = _mr_actionable_steps(steps, current_step_order)
	role_ok = any(step.role in user_roles for step in actionable)
	if not role_ok:
		if len(actionable) == 1 and cint(actionable[0].get("strict_step")):
			frappe.throw(_("Step {0} ({1}) is a Strict Step: only that role can act while this MR is pending here.").format(
				actionable[0].step_order,
				frappe.utils.escape_html(actionable[0].role_label or actionable[0].role or ""),
			))
		frappe.throw(_("You don't have permission to act on this MR at this step"))

	# CC config check — if config exists, verify user is mapped for this step
	cost_center = _get_mr_cost_center(doc)
	cc_config = get_cc_config(cost_center)
	if cc_config:
		cc_approvers = get_cc_approvers_for_step(cc_config, current_step_order, route=route)
		if cc_approvers and frappe.session.user not in cc_approvers:
			# Higher-level override: approver at ANY later step. `actionable` is just the
			# current step when it is strict, so there is no fallback then (v2.52.0).
			all_higher_approvers = []
			for step in actionable:
				if step.step_order > current_step_order:
					all_higher_approvers.extend(get_cc_approvers_for_step(cc_config, step.step_order, route=route))
			if frappe.session.user not in all_higher_approvers:
				frappe.throw(_("You are not configured as an approver for {0} at this step").format(cost_center))


def _validate_resubmit_permission(doc):
	"""Only the original submitter or PO owner can resubmit."""
	allowed_users = {doc.owner}
	if doc.ts_submitted_by:
		allowed_users.add(doc.ts_submitted_by)
	allowed_users.add("Administrator")

	if frappe.session.user not in allowed_users:
		frappe.throw(
			_("Only the PO creator or original submitter can resubmit after revision.")
		)


def _validate_po_submittable(doc):
	"""Validate PO can be submitted for approval."""
	if doc.docstatus != 0:
		frappe.throw(_("Only Draft POs can be submitted for approval"))

	if flt(doc.grand_total) <= 0:
		frappe.throw(_("PO must have a positive amount to submit for approval"))

	items = doc.get("items") or []
	if not items:
		frappe.throw(_("PO must have at least one item to submit for approval"))


def _validate_amount_unchanged(doc):
	"""Server-side check that PO amount hasn't been tampered with."""
	submitted_amount = flt(doc.ts_amount_at_submission)
	current_amount = flt(doc.grand_total)

	# Use explicit > 0 check (not falsy) to prevent bypass when amount is 0
	if submitted_amount > 0 and submitted_amount != current_amount:
		frappe.throw(
			_("PO amount has changed from {0} to {1} during approval. "
			  "This PO must be revised and resubmitted.").format(
				frappe.format_value(submitted_amount, {"fieldtype": "Currency"}),
				frappe.format_value(current_amount, {"fieldtype": "Currency"})
			)
		)


# ═══════════════════════════════════════════════════════════════════════
#  AUDIT LOG
# ═══════════════════════════════════════════════════════════════════════

def _log_approval_action(doc, action, from_state, to_state,
						 comment="", po_amount=0, revision_target="",
						 resubmit_mode="", step_order=0, purchase_category=""):
	"""Add an immutable row to the ts_approval_log child table."""
	user_roles = frappe.get_roles(frappe.session.user)
	user_role = ""
	if doc.ts_approval_rule:
		try:
			rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
			# Match role at or above the current step_order to get the correct role
			effective_step = cint(step_order) or cint(doc.ts_current_step)
			for step in sorted(rule.approval_steps, key=lambda s: s.step_order):
				if step.step_order >= effective_step and step.role in user_roles:
					user_role = step.role_label or step.role
					break
		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	log = frappe.get_doc({
		"doctype": "TS Approval Log",
		"parent": doc.name,
		"parenttype": doc.doctype,
		"parentfield": "ts_approval_log",
		"action": action,
		"from_state": from_state,
		"to_state": to_state,
		"action_by": frappe.session.user,
		"action_by_name": frappe.utils.get_fullname(frappe.session.user),
		"action_by_role": user_role,
		"action_date": now_datetime(),
		"comment": comment,
		"revision_target": revision_target,
		"resubmit_mode": resubmit_mode,
		"po_amount": po_amount or flt(doc.grand_total if hasattr(doc, "grand_total") else 0),
		"step_order": step_order,
		"purchase_category": purchase_category,
	})
	log.insert(ignore_permissions=True)


def _log_mr_action(doc, action, from_state, to_state, comment="",
				   step_order=0, purchase_category=""):
	"""Add an immutable row to the ts_mr_log child table."""
	user_roles = frappe.get_roles(frappe.session.user)
	user_role = ""
	if doc.ts_mr_approval_route:
		try:
			route = frappe.get_doc("TS MR Approval Route", doc.ts_mr_approval_route)
			# Match role at or above the current step_order to get the correct role
			effective_step = cint(step_order) or cint(doc.ts_mr_current_step if hasattr(doc, "ts_mr_current_step") else 0)
			for step in sorted(route.approval_steps, key=lambda s: s.step_order):
				if step.step_order >= effective_step and step.role in user_roles:
					user_role = step.role_label or step.role
					break
		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	log = frappe.get_doc({
		"doctype": "TS Approval Log",
		"parent": doc.name,
		"parenttype": "Material Request",
		"parentfield": "ts_mr_log",
		"action": action,
		"from_state": from_state,
		"to_state": to_state,
		"action_by": frappe.session.user,
		"action_by_name": frappe.utils.get_fullname(frappe.session.user),
		"action_by_role": user_role,
		"action_date": now_datetime(),
		"comment": comment,
		"po_amount": flt(doc.grand_total) if hasattr(doc, "grand_total") else 0,
		"step_order": step_order,
		"purchase_category": purchase_category,
	})
	log.insert(ignore_permissions=True)


# ═══════════════════════════════════════════════════════════════════════
#  NOTIFICATIONS
# ═══════════════════════════════════════════════════════════════════════

def _send_approval_notification(doc, action, recipients, extra=None):
	"""Send bell notification + email for approval actions."""
	if not recipients:
		return

	extra = extra or {}
	is_po = doc.doctype == "Purchase Order"
	doc_label = "PO" if is_po else "MR"
	amount_str = frappe.format_value(flt(doc.grand_total) if hasattr(doc, "grand_total") else 0,
		{"fieldtype": "Currency"})

	subjects = {
		"pending_approval": f"[Action Required] {doc_label} {doc.name} ({amount_str}) awaiting your approval",
		"final_approved": f"[Approved] {doc_label} {doc.name} ({amount_str}) — Final Approval Granted",
		"revised": f"[Revision Required] {doc_label} {doc.name} sent back for revision",
		"rejected": f"[Rejected] {doc_label} {doc.name} ({amount_str}) — Rejected",
		"mr_pending": f"[Action Required] MR {doc.name} awaiting your approval",
		"mr_approved": f"[Approved] MR {doc.name} — Approved",
		"mr_revised": f"[Revision Required] MR {doc.name} sent back for revision",
		"mr_rejected": f"[Rejected] MR {doc.name} — Rejected",
		"mr_held": f"[On Hold] MR {doc.name} — Put on Hold",
		"mr_resumed": f"[Resumed] MR {doc.name} — Resumed from Hold",
		"po_held": f"[On Hold] PO {doc.name} ({amount_str}) — Put on Hold by Executive",
		"po_resumed": f"[Resumed] PO {doc.name} ({amount_str}) — Resumed from Hold",
		"sla_breach": f"[CTL Alert] {doc_label} {doc.name} stuck at approval step",
	}
	subject = subjects.get(action, f"{doc_label} {doc.name} — Approval Update")

	message = _build_notification_message(doc, action, extra)
	recipients = list(set(r for r in recipients if r and r != "Administrator"))

	for user in recipients:
		try:
			notification = frappe.new_doc("Notification Log")
			notification.for_user = user
			notification.from_user = frappe.session.user
			notification.document_type = doc.doctype
			notification.document_name = doc.name
			notification.subject = subject
			notification.type = "Alert"
			notification.insert(ignore_permissions=True)
		except Exception:
			frappe.log_error(
				title=f"Approval Notification Error ({doc.name} → {user})",
				message=frappe.get_traceback()
			)

	try:
		# Queued send only — NEVER now=True here: this runs inside the approval
		# request, and an SMTP outage would block the request until worker-kill
		# (~120s per send; 18 Aug 2026 prod incident).
		frappe.sendmail(
			recipients=recipients,
			subject=subject,
			message=message,
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	except Exception:
		frappe.log_error(
			title=f"Approval Email Error ({doc.name})",
			message=frappe.get_traceback()
		)

	# v2.18.x — WhatsApp Phase 1b: instant nudge alongside the email/bell.
	# Lazy import + own try/except so it can NEVER break the approval/email path;
	# inert when the WhatsApp kill-switch is off (send_template no-ops).
	try:
		from trustbit_ethanol.ts_gate_entry.ts_whatsapp_notify import whatsapp_notify_for_approval
		whatsapp_notify_for_approval(doc, action, recipients, extra)
	except Exception:
		pass


def _send_post_approval_notification(doc, action_type):
	"""Send notifications to configured post-approval recipients in TS Settings."""
	try:
		settings = frappe.get_single("TS Settings")
		if not settings.post_approval_notify:
			return

		is_po = doc.doctype == "Purchase Order"
		recipients = []
		for row in settings.post_approval_notify:
			if action_type == "approval" and is_po and row.notify_on_po_approval:
				recipients.append(row.user)
			elif action_type == "mr_approval" and not is_po and row.notify_on_mr_approval:
				recipients.append(row.user)
			elif action_type in ("rejection", "mr_rejection") and row.notify_on_rejection:
				recipients.append(row.user)

		if recipients:
			_send_approval_notification(doc, "final_approved" if "approval" in action_type else "rejected",
				recipients)
	except Exception:
		frappe.log_error(
			title=f"Post-Approval Notification Error ({doc.name})",
			message=frappe.get_traceback()
		)


def _build_notification_message(doc, action, extra):
	"""Build HTML email message for approval notifications."""
	is_po = doc.doctype == "Purchase Order"
	doc_label = "Purchase Order" if is_po else "Material Request"
	amount_str = frappe.format_value(flt(doc.grand_total) if hasattr(doc, "grand_total") else 0,
		{"fieldtype": "Currency"})

	site_url = frappe.utils.get_url()
	doc_url = f"{site_url}/app/{frappe.scrub(doc.doctype)}/{doc.name}"

	items_html = ""
	if is_po:
		items = doc.get("items") or []
		items_summary = []
		for item in items[:3]:
			items_summary.append("{0} (Qty: {1})".format(
				frappe.utils.escape_html(item.item_name or item.item_code), item.qty))
		if len(items) > 3:
			items_summary.append(f"... and {len(items) - 3} more items")
		items_html = "<br>".join(items_summary)

	# Category/route info
	category_html = ""
	if is_po and doc.ts_purchase_category:
		category_html = f"<tr><td style='padding: 5px; font-weight: bold;'>Category:</td><td style='padding: 5px;'>{frappe.utils.escape_html(doc.ts_purchase_category)}</td></tr>"
	elif not is_po and hasattr(doc, "ts_mr_route") and doc.ts_mr_route:
		category_html = f"<tr><td style='padding: 5px; font-weight: bold;'>Route:</td><td style='padding: 5px;'>{frappe.utils.escape_html(doc.ts_mr_route)}</td></tr>"

	reason_html = ""
	if extra.get("reason"):
		reason_html = f"<p><strong>Reason:</strong> {frappe.utils.escape_html(extra['reason'])}</p>"

	forwarded_html = ""
	if extra.get("forwarded_by"):
		forwarded_html = f"<p>Forwarded by: <strong>{frappe.utils.escape_html(extra['forwarded_by'])}</strong></p>"

	status_value = doc.ts_approval_status if is_po else (doc.ts_mr_status if hasattr(doc, "ts_mr_status") else "")

	return f"""
	<div style="font-family: Arial, sans-serif; max-width: 600px;">
		<p>A {doc_label} requires your attention:</p>
		<table style="border-collapse: collapse; width: 100%; margin: 10px 0;">
			<tr><td style="padding: 5px; font-weight: bold;">{doc_label}:</td><td style="padding: 5px;">{doc.name}</td></tr>
			{"<tr><td style='padding: 5px; font-weight: bold;'>Supplier:</td><td style='padding: 5px;'>" + frappe.utils.escape_html(doc.supplier_name or doc.supplier or "") + "</td></tr>" if is_po else ""}
			<tr><td style="padding: 5px; font-weight: bold;">Amount:</td><td style="padding: 5px;">{amount_str}</td></tr>
			{category_html}
			{"<tr><td style='padding: 5px; font-weight: bold;'>Items:</td><td style='padding: 5px;'>" + items_html + "</td></tr>" if items_html else ""}
			<tr><td style="padding: 5px; font-weight: bold;">Status:</td><td style="padding: 5px;">{frappe.utils.escape_html(status_value)}</td></tr>
		</table>
		{forwarded_html}
		{reason_html}
		<p><a href="{doc_url}" style="background: #2490EF; color: white; padding: 8px 16px; text-decoration: none; border-radius: 4px;">View {doc_label}</a></p>
		<hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
		<p style="color: #888; font-size: 12px;">TS Gate Entry System — Betul Bio Fuel Pvt. Ltd.</p>
	</div>
	"""


def _get_role_users(role):
	"""Get all active users with a specific role (batch query).

	Every caller builds a NOTIFICATION recipient list (never an authority
	check), so v2.58.0 narrows it by TS Notification Routing."""
	from trustbit_ethanol.ts_gate_entry.ts_notification_routing import role_recipients
	return role_recipients(role)


def _get_chain_users(doc):
	"""Get all users who have acted on this document's approval chain."""
	logs = frappe.get_all("TS Approval Log",
		filters={"parent": doc.name, "parenttype": doc.doctype},
		fields=["action_by"])
	return set(l.action_by for l in logs if l.action_by)


# ═══════════════════════════════════════════════════════════════════════
#  APPROVAL CONTEXT (for JS)
# ═══════════════════════════════════════════════════════════════════════

def _get_po_approval_context(doc, settings):
	"""Build full approval context for PO form JS."""
	status = doc.ts_approval_status or ""
	current_step = cint(doc.ts_current_step)
	total_steps = cint(doc.ts_total_steps)
	po_amount = flt(doc.grand_total)
	is_pending = status.startswith("Pending") or status.startswith("Awaiting")
	on_hold = cint(doc.get("ts_po_on_hold"))  # v2.28 — cint(get()) handles pre-migrate NULL
	is_self_submitted = (doc.ts_submitted_by and doc.ts_submitted_by == frappe.session.user)
	self_skip_impossible = cint(doc.ts_self_skip_impossible) if hasattr(doc, "ts_self_skip_impossible") else 0
	# Allow self-approval when self-skip was impossible (single-step rule)
	effective_self_block = is_self_submitted and not self_skip_impossible

	ctx = {
		"approval_enabled": True,
		"status": status,
		"purchase_category": doc.ts_purchase_category or "",
		"rule_name": doc.ts_approval_rule or "",
		"current_step": current_step,
		"total_steps": total_steps,
		"po_amount": po_amount,
		"can_submit_for_approval": (doc.docstatus == 0 and status in ("", "Draft", "Not Submitted")),
		"can_review": False,
		"can_approve": False,
		"can_final_approve": False,
		"can_send_to_md": (cint(doc.ts_can_send_to_md) == 1 and not effective_self_block),
		"can_revise": False,
		"can_reject": False,
		"can_resubmit": (status == "Revised" and frappe.session.user in (doc.owner, doc.ts_submitted_by or "", "Administrator")),
		"can_callback": (is_pending and doc.docstatus == 0 and frappe.session.user in (doc.owner, doc.ts_submitted_by or "")),
		"self_skip_impossible": bool(self_skip_impossible),
		"is_pending": is_pending,
		"approval_chain": [],
	}

	# Build approval chain and determine user permissions from rule (single fetch)
	rule = None
	if doc.ts_approval_rule:
		try:
			rule = frappe.get_doc("TS PO Approval Rule", doc.ts_approval_rule)
			ctx["approval_chain"] = _build_po_approval_chain(doc, rule)
		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	# Determine user's permissions at current step
	if is_pending and rule:
		try:
			steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
			user_roles = frappe.get_roles(frappe.session.user)

			current_step_obj = next((s for s in steps if s.step_order == current_step), None)

			if current_step_obj:
				can_act = False
				for step in steps:
					if step.step_order >= current_step and step.role in user_roles:
						can_act = True
						break

				if can_act and not effective_self_block:
					if current_step_obj.action_type == "Review":
						ctx["can_review"] = True
					elif current_step_obj.action_type == "Approve":
						ctx["can_approve"] = True
					elif current_step_obj.action_type == "Final Approve":
						ctx["can_final_approve"] = True

					if current_step_obj.can_revise:
						ctx["can_revise"] = True
					if current_step_obj.can_reject:
						ctx["can_reject"] = True
		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	# If awaiting MD send, only CEO can see send_to_md + revise/reject
	if status.startswith("Awaiting") and rule:
		try:
			steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
			current_step_obj = next((s for s in steps if s.step_order == current_step), None)
			user_roles = frappe.get_roles(frappe.session.user)

			if current_step_obj and current_step_obj.role in user_roles and not effective_self_block:
				ctx["can_send_to_md"] = True
				ctx["can_revise"] = current_step_obj.can_revise
				ctx["can_reject"] = current_step_obj.can_reject
		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	# ── v2.28 Executive Hold context ──
	_exec = _po_hold_authorized()
	ctx["is_on_hold"] = bool(on_hold)
	ctx["hold_reason"] = ""
	ctx["held_by"] = ""
	if on_hold and frappe.has_permission("Purchase Order", "read", doc=doc):
		# read-perm-gated: the ctx endpoint has no doc-perm check of its own —
		# don't add new confidential data to a pre-existing exposure surface
		ctx["hold_reason"] = doc.get("ts_po_hold_reason") or ""
		ctx["held_by"] = doc.get("ts_po_held_by") or ""
	ctx["can_hold"] = bool(
		_exec and not on_hold and doc.docstatus in (0, 1)
		and (doc.get("status") or "") not in ("Closed", "Delivered")
	)
	ctx["can_resume"] = bool(_exec and on_hold and doc.docstatus != 2)
	if on_hold:
		# every progression action is frozen while held — server endpoints re-enforce
		for _k in ("can_submit_for_approval", "can_review", "can_approve",
				"can_final_approve", "can_send_to_md", "can_revise",
				"can_reject", "can_resubmit", "can_callback"):
			ctx[_k] = False

	# 5 Dec 2026 — "Decided by ..." (routed PO) / route if sent now (draft or revised PO)
	ctx["route_note"] = (_route_note(doc.ts_approval_rule, doc.get("ts_route_basis"),
		doc.get("ts_md_line_used"), doc.get("cost_center")) if rule and status != "Revised" else "")
	ctx["route_preview"] = (_po_route_preview(doc) if doc.docstatus == 0 and not doc.is_new()
		and status in ("", "Draft", "Not Submitted", "Revised") else None)

	return ctx


def _get_mr_approval_context(doc, settings):
	"""Build approval context for MR form JS."""
	# v2.9.9 — Stores flow branch (Material Transfer + Material Issue):
	# return Transfer/Issue context (different actions, no AVP/CEO/MD chain).
	# Kill-switch gated.
	if doc.material_request_type in ("Material Transfer", "Material Issue") and cint(
		frappe.db.get_single_value("TS Settings", "ts_material_transfer_flow_enabled")
	):
		from trustbit_ethanol.ts_gate_entry.ts_mr_transfer import get_transfer_context
		return get_transfer_context(doc)

	status = doc.ts_mr_status or ""
	is_pending = status.startswith("Pending")
	is_on_hold = status.startswith("On Hold")
	current_step = cint(doc.ts_mr_current_step) if hasattr(doc, "ts_mr_current_step") else 0
	mr_submitted_by = doc.ts_mr_submitted_by if hasattr(doc, "ts_mr_submitted_by") else None
	mr_self_skip_impossible = cint(doc.ts_mr_self_skip_impossible) if hasattr(doc, "ts_mr_self_skip_impossible") else 0
	is_self_submitted = ((is_pending or is_on_hold) and (
		doc.owner == frappe.session.user or
		(mr_submitted_by and mr_submitted_by == frappe.session.user)
	))
	# Allow self-approval when self-skip was impossible (single-step route)
	effective_mr_self_block = is_self_submitted and not mr_self_skip_impossible

	ctx = {
		"approval_enabled": True,
		"status": status,
		"mr_route": doc.ts_mr_route if hasattr(doc, "ts_mr_route") else "",
		"current_step": current_step,
		"total_steps": cint(doc.ts_mr_total_steps) if hasattr(doc, "ts_mr_total_steps") else 0,
		"can_submit_for_approval": (doc.docstatus == 0 and status in ("", "Draft", "Not Submitted")),
		"can_review": False,
		"can_approve": False,
		"can_final_approve": False,
		"can_hold": False,
		"can_resume": False,
		"can_revise": False,
		"can_reject": False,
		"can_resubmit": (status == "Revised" and frappe.session.user in (
			doc.owner, mr_submitted_by or "", "Administrator"
		)),
		# v2.69.0 — creator may recall a pending MR (server re-checks)
		"can_callback": is_pending and frappe.session.user in (doc.owner, mr_submitted_by or ""),
		"is_pending": is_pending,
		"is_on_hold": is_on_hold,
		"hold_reason": (doc.ts_mr_hold_reason if hasattr(doc, "ts_mr_hold_reason") else "") or "",
		# v2.31.0 — PO context exposes held_by; MR previously omitted it, so the
		# PWA's hold banner could never name the holder (ui-designer 6a).
		"held_by": (doc.ts_mr_held_by if hasattr(doc, "ts_mr_held_by") else "") or "",
		# v2.52.0 Strict Step — which step gates the user (held step when On Hold) and
		# whether it is strict, so the form can explain missing buttons instead of
		# silently hiding them.
		"current_step_strict": False,
		"current_step_role": "",
		"approval_chain": [],
	}

	# Build chain
	route_name = doc.ts_mr_approval_route if hasattr(doc, "ts_mr_approval_route") else None
	if route_name:
		try:
			route_doc = frappe.get_doc("TS MR Approval Route", route_name)
			ctx["approval_chain"] = _build_mr_approval_chain(doc, route_doc)

			# CC config for user-level validation
			cost_center = _get_mr_cost_center(doc)
			cc_config = get_cc_config(cost_center)

			# v2.52.0 — the gating step: the held step for On Hold, else the current one
			_gate_order = current_step
			if is_on_hold and hasattr(doc, "ts_mr_held_at_step") and cint(doc.ts_mr_held_at_step):
				_gate_order = cint(doc.ts_mr_held_at_step)
			_gate_step = next((s for s in route_doc.approval_steps if cint(s.step_order) == cint(_gate_order)), None)
			if _gate_step is not None:
				ctx["current_step_strict"] = bool(cint(_gate_step.get("strict_step")))
				ctx["current_step_role"] = _gate_step.role_label or _gate_step.role or ""

			if is_pending:
				steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
				user_roles = frappe.get_roles(frappe.session.user)
				current_step_obj = next((s for s in steps if s.step_order == current_step), None)

				if current_step_obj:
					can_act = _check_user_can_act(steps, current_step, user_roles, cc_config, effective_mr_self_block, route=route_doc)

					if can_act:
						if current_step_obj.action_type == "Review":
							ctx["can_review"] = True
							ctx["can_hold"] = True  # Reviewers can hold
						elif current_step_obj.action_type == "Final Approve":
							ctx["can_final_approve"] = True

						if current_step_obj.can_revise:
							ctx["can_revise"] = True
						if current_step_obj.can_reject:
							ctx["can_reject"] = True

			elif is_on_hold:
				# Only the HOD who held (or higher) can resume
				held_step_order = cint(doc.ts_mr_held_at_step) if hasattr(doc, "ts_mr_held_at_step") else current_step
				steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
				user_roles = frappe.get_roles(frappe.session.user)
				can_act = _check_user_can_act(steps, held_step_order, user_roles, cc_config, effective_mr_self_block, route=route_doc)
				if can_act:
					ctx["can_resume"] = True

		except Exception:
			frappe.log_error(title="Approval Context Error", message=frappe.get_traceback())

	return ctx


def _check_user_can_act(steps, current_step_order, user_roles, cc_config, effective_self_block, route=None):
	"""Check if current user can act at the given step, considering role + CC config + self-block.
	v2.46: `route` threads purpose-scoped role-matching into the CC lookups."""
	if effective_self_block:
		return False

	# Role check: current + later steps, or ONLY the current step when strict (v2.52.0)
	actionable = _mr_actionable_steps(steps, current_step_order)
	role_ok = any(step.role in user_roles for step in actionable)
	if not role_ok:
		return False

	# CC config check
	if cc_config:
		cc_approvers = get_cc_approvers_for_step(cc_config, current_step_order, route=route)
		if cc_approvers and frappe.session.user not in cc_approvers:
			# Check later steps — none when the current step is strict (v2.52.0)
			for step in actionable:
				if step.step_order > current_step_order:
					higher_approvers = get_cc_approvers_for_step(cc_config, step.step_order, route=route)
					if frappe.session.user in higher_approvers:
						return True
			return False

	return True


def _build_po_approval_chain(doc, rule):
	"""Build the approval chain for the PO stepper UI."""
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
	current_step = cint(doc.ts_current_step)
	status = doc.ts_approval_status or ""

	# Get log entries
	logs = frappe.get_all("TS Approval Log",
		filters={"parent": doc.name, "parenttype": doc.doctype,
				 "action": ["in", ["Reviewed", "Forwarded", "Approved", "Final Approved", "Sent to MD"]]},
		fields=["action_by_name", "action_by_role", "action_date", "action", "step_order"],
		order_by="action_date asc")

	log_by_step = {}
	for log in logs:
		log_by_step[cint(log.step_order)] = log

	chain = []
	for step in steps:
		log = log_by_step.get(step.step_order)
		item = {
			"step": step.step_order,
			"role": step.role_label or step.role,
			"action_type": step.action_type,
			"is_manual": step.is_manual_trigger,
			"status": "pending",
			"by": None,
			"date": None,
		}

		if log:
			item["status"] = "done"
			item["by"] = log.action_by_name
			item["date"] = format_datetime(log.action_date, "dd MMM yyyy HH:mm")
		elif step.step_order == current_step and (status.startswith("Pending") or status.startswith("Awaiting")):
			item["status"] = "current"
		elif status == "Approved":
			item["status"] = "done"
		elif status in ("Rejected", "Revised"):
			item["status"] = "skipped"

		chain.append(item)

	return chain


def _build_mr_approval_chain(doc, route_doc):
	"""Build the approval chain for the MR stepper UI."""
	steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
	current_step = cint(doc.ts_mr_current_step) if hasattr(doc, "ts_mr_current_step") else 0
	status = doc.ts_mr_status or ""

	logs = frappe.get_all("TS Approval Log",
		filters={"parent": doc.name, "parenttype": "Material Request",
				 "action": ["in", ["Reviewed", "Final Approved"]]},
		fields=["action_by_name", "action_by_role", "action_date", "action", "step_order"],
		order_by="action_date asc")

	log_by_step = {}
	for log in logs:
		log_by_step[cint(log.step_order)] = log

	chain = []
	for step in steps:
		log = log_by_step.get(step.step_order)
		item = {
			"step": step.step_order,
			"role": step.role_label or step.role,
			"action_type": step.action_type,
			"status": "pending",
			"by": None,
			"date": None,
		}

		if log:
			item["status"] = "done"
			item["by"] = log.action_by_name
			item["date"] = format_datetime(log.action_date, "dd MMM yyyy HH:mm")
		elif step.step_order == current_step and (status.startswith("Pending") or status.startswith("On Hold")):
			item["status"] = "current"
		elif status == "Approved":
			item["status"] = "done"
		elif status in ("Rejected", "Revised"):
			item["status"] = "skipped"

		chain.append(item)

	return chain


# ═══════════════════════════════════════════════════════════════════════
#  DOC EVENT HOOKS
# ═══════════════════════════════════════════════════════════════════════

def po_on_cancel(doc, method):
	"""Reset approval fields when PO is cancelled."""
	if doc.ts_approval_status:
		doc.db_set({
			"ts_approval_status": "Rejected",
			"ts_can_send_to_md": 0,
			"ts_last_action": f"Cancelled on {now_datetime().strftime('%d %b %Y %H:%M')}",
		}, update_modified=False)
	# v2.28 — cancelled ≠ held forever: clear the executive hold
	if cint(doc.get("ts_po_on_hold")):
		doc.db_set({
			"ts_po_on_hold": 0,
			"ts_po_hold_reason": "",
			"ts_po_held_by": "",
		}, update_modified=False)


def mr_on_amend(doc, method=None):
	"""v2.9.12 — Reset approval-tracking fields when MR is amended.

	Mirrors po_on_amend below. Without this hook, amended MR drafts retain
	the parent's ts_mr_status (e.g. "Approved", "Pending CEO") which makes
	`can_submit_for_approval` predicate fail (status not in eligible list)
	and the Submit-for-Approval button stays hidden — user can't progress.

	Resets ts_mr_status to "Not Submitted" + clears tracking fields. Writes
	go through `doc.set()` (in-memory before save), so the reset is part of
	the new amended doc's pre-save state and does not trigger
	_block_gate_field_tampering at validate-time.
	"""
	if doc.doctype != "Material Request":
		return
	if not doc.amended_from:
		return

	doc.ts_mr_status = "Not Submitted"
	for fname in (
		"ts_mr_route",
		"ts_mr_current_step",
		"ts_mr_total_steps",
		"ts_mr_submitted_by",
		"ts_amount_at_submission",
		"ts_last_action",
		"hold_reason",
		"held_by",
		"held_at_step",
		# v2.30.2: amend COPIES no_copy fields (create_new.js from_amend skips
		# is_no_copy) — the successor MR must not inherit the revision flag
		"ts_mr_revision_requested",
	):
		if hasattr(doc, fname):
			doc.set(fname, None)


def po_on_amend(doc, method):
	"""Reset approval fields when PO is amended."""
	if not doc.amended_from:
		return

	doc.ts_approval_status = "Draft"
	doc.ts_approved_by = None
	doc.ts_approved_date = None
	doc.ts_revision_count = 0
	doc.ts_last_action = ""
	doc.ts_submitted_by = None
	doc.ts_revision_reason = ""
	doc.ts_revised_by = ""
	doc.ts_resubmit_mode = ""
	doc.ts_amount_at_submission = 0
	doc.ts_last_sla_alert = None
	# v2.0 fields
	doc.ts_purchase_category = ""
	doc.ts_approval_rule = ""
	doc.ts_current_step = 0
	doc.ts_total_steps = 0
	doc.ts_can_send_to_md = 0
	doc.ts_self_skip_impossible = 0
	doc.ts_route_basis = ""  # 5 Dec 2026
	doc.ts_md_line_used = 0
	# v2.28 — PREFIXED names (the MR amend-clear used unprefixed names and silently no-ops)
	doc.ts_po_on_hold = 0
	doc.ts_po_hold_reason = ""
	doc.ts_po_held_by = ""


_PO_GATE_FIELDS = (
	"ts_approval_status",
	"ts_current_step",
	"ts_total_steps",
	"ts_current_level",
	"ts_required_level",
	"ts_self_skip_impossible",
	"ts_can_send_to_md",
	"ts_amount_at_submission",
	"ts_submitted_by",
	"ts_approval_rule",
	"ts_purchase_category",
	"ts_budget_overridden",
	# v2.28 Executive Hold — reason/held_by guarded too: read_only is UI-only,
	# and a REST-writable reason/held_by enables banner spoof + stored XSS
	"ts_po_on_hold",
	"ts_po_hold_reason",
	"ts_po_held_by",
	# 5 Dec 2026 — which way routed the PO, and the Cost Center line it used
	"ts_route_basis",
	"ts_md_line_used",
)

_MR_GATE_FIELDS = (
	"ts_mr_status",
	"ts_mr_route",
	"ts_mr_approval_route",
	"ts_mr_current_step",
	"ts_mr_total_steps",
	"ts_mr_self_skip_impossible",
	"ts_mr_submitted_by",
	"ts_mr_held_at_step",
	# v2.28.1 — hold audit fields. read_only=1 is UI-only (permlevel 0), so these
	# were REST-writable once held MRs became saveable again (before the "On Hold"
	# normalization every save died on _validate_selects, which masked this).
	# Mirrors the PO side, where all three hold fields are guarded.
	"ts_mr_hold_reason",
	"ts_mr_held_by",
)


def _block_gate_field_tampering(doc, gate_fields):
	"""Block REST API mutation of approval control-plane fields.

	Why: Custom Field defaults are permlevel 0, so any user with PO/MR write
	permission could call frappe.client.set_value to flip ts_self_skip_impossible,
	ts_amount_at_submission, ts_approval_status, etc. and bypass the entire
	approval chain. Legitimate controller writes use db_set() which skips save
	hooks entirely — so this guard only fires for unauthorised user mutations.

	v2.9.14.6 — Stores Workflow endpoints (submit_for_stores_approval +
	approve_transfer) need doc.save() to also docstatus-submit (0→1). They set
	doc.flags.ts_approval_workflow_call BEFORE save so this guard allows their
	legitimate ts_mr_status mutation through. doc.flags is per-instance, set
	only inside whitelisted endpoints — not reachable from REST API tamper.
	"""
	if doc.is_new():
		return
	if frappe.session.user == "Administrator":
		return
	if "System Manager" in frappe.get_roles(frappe.session.user):
		return
	if doc.flags.get("ts_approval_workflow_call"):
		return
	# v2.10.0 — Allow legitimate status mutations from the budget-override approval flow.
	# This flag is set ONLY by ts_budget_override.py helpers (server-side, not REST-reachable).
	if frappe.flags.get("in_budget_override_approval"):
		return
	for field in gate_fields:
		if doc.has_value_changed(field):
			frappe.throw(
				_("Field '{0}' is locked by the approval system. "
				  "Use the approval workflow buttons instead.").format(field),
				title=_("Approval Field Locked"),
			)


# ── v2.9.0 Day 3: PO Deduction Terms ──────────────────────────────────────
# Tolerance threshold for "override differs from default" — beyond this, a
# reason MUST be supplied. 5% per Plan v4 Day 3 Step E.
_PO_DEDUCTION_OVERRIDE_TOLERANCE_PCT = 5.0


def _validate_po_deduction_terms(doc):
	"""Validate v2.9.0 PO deduction terms section (Plan v4 Gaps 1, 2 + inactive guard).

	Rules enforced:
	1. If `ts_deduction_template` is empty AND PO has Grain-category items →
	   silent fallback to category default master (Plan v4 Gap 1, Approach B).
	   Sets the field via db_set so it shows on the form after save.
	2. If template is inactive → throw clear error.
	3. For every override row, round default_rate + override_rate to 4 decimals
	   (Plan v4 Gap 2). Round in-place on the row docfield.
	4. If override_rate is set AND differs from default_rate by more than
	   _PO_DEDUCTION_OVERRIDE_TOLERANCE_PCT → require override_reason. (Frappe's
	   `mandatory_depends_on` on the child JSON catches the "any override → reason"
	   case at form level; this server-side check enforces the >5% delta rule
	   that JSON cannot express, and acts as a defense-in-depth guard against
	   REST mutation.)

	Skips entirely if the Custom Fields are not yet seeded (defensive — covers
	the migrate-not-yet-run window).
	"""
	# Defensive: if seed hasn't run yet, the fields don't exist on the doc.
	if not hasattr(doc, "ts_deduction_template"):
		return

	# Rule 1 — Silent fallback to category default for Grain.
	# Only fire on draft (docstatus=0). On submitted/cancelled docs we don't
	# silently mutate — those edits go through the executive-override path.
	if doc.docstatus == 0 and not (doc.ts_deduction_template or "").strip():
		if _po_has_grain_items(doc):
			default_master = frappe.db.get_value(
				"TS Deduction Master",
				{"category": "Grain", "is_default": 1, "is_active": 1},
				"name",
			)
			if default_master:
				doc.ts_deduction_template = default_master
				# Banner / note message — flagged so JS can display "fallback applied".
				doc.flags.ts_deduction_template_fallback = default_master

	# Rule 2 — Inactive template guard.
	if doc.ts_deduction_template:
		template_active = frappe.db.get_value(
			"TS Deduction Master", doc.ts_deduction_template, "is_active"
		)
		if template_active is None:
			frappe.throw(
				_("Deduction Template '{0}' does not exist.").format(
					doc.ts_deduction_template
				)
			)
		if not template_active:
			frappe.throw(
				_("Deduction Template '{0}' is inactive. Pick an active template "
				  "or clear the field.").format(doc.ts_deduction_template)
			)

	# Rules 3 & 4 — round + check override-vs-default delta + enforce reason.
	for row in (doc.get("ts_deduction_overrides") or []):
		# Round to 4 decimals in place (Plan v4 Gap 2).
		row.default_rate = _round4(row.default_rate)
		row.override_rate = _round4(row.override_rate)

		default_rate = flt(row.default_rate)
		override_rate = flt(row.override_rate)

		# Only enforce the >5% reason rule when an override is actually present
		# AND a default exists to compare against.
		if not override_rate:
			continue
		if not default_rate:
			# No master rate to compare — JSON `mandatory_depends_on` already
			# made reason required; skip the delta check.
			continue

		delta_pct = abs(override_rate - default_rate) / default_rate * 100.0
		if delta_pct > _PO_DEDUCTION_OVERRIDE_TOLERANCE_PCT:
			if not (row.override_reason or "").strip():
				frappe.throw(
					_("Deduction row '{0}': override rate ({1}) differs from "
					  "master rate ({2}) by {3:.1f}% (>{4:.0f}%). Please provide "
					  "an override reason.").format(
						row.deduction_code or row.deduction_label or f"#{row.idx}",
						override_rate, default_rate, delta_pct,
						_PO_DEDUCTION_OVERRIDE_TOLERANCE_PCT,
					),
					title=_("Override Reason Required"),
				)


def _po_has_grain_items(doc) -> bool:
	"""True if at least one item on the PO maps to category=Grain.

	Mapping: Item → Item Group → ts_purchase_category (custom link). Falls back
	to checking item_group name contains 'grain' (case-insensitive) only if the
	custom category link is missing on Item Group. Defense-in-depth — never
	throws on missing meta.
	"""
	for item in (doc.get("items") or []):
		if not item.item_code:
			continue
		try:
			ig = frappe.db.get_value("Item", item.item_code, "item_group")
			if not ig:
				continue
			# Try the custom purchase category link first.
			category = frappe.db.get_value("Item Group", ig, "ts_purchase_category")
			if category and frappe.db.get_value(
				"TS Purchase Category", category, "category_name"
			) == "Grain":
				return True
			# Fallback heuristic — item group name contains 'grain'.
			if "grain" in (ig or "").lower():
				return True
		except Exception:
			continue
	return False


def _round4(val) -> float:
	"""Round to 4 decimals (Plan v4 Gap 2). Returns 0.0 if val is None / non-numeric."""
	try:
		return round(float(val or 0), 4)
	except (TypeError, ValueError):
		return 0.0
# ───────────────────────────────────────────────────────────────────────────


def po_before_save(doc, method):
	"""Prevent amount changes while PO is in approval chain + block duplicate PO from MR + copy project from MR."""
	# ── Duplicate PO from MR block ──
	if doc.is_new():
		# v2.28 — the tamper guard early-returns on is_new(): zero the hold fields
		# so frappe.client.insert cannot forge a held state / fake executive name
		doc.ts_po_on_hold = 0
		doc.ts_po_hold_reason = ""
		doc.ts_po_held_by = ""
		doc.ts_route_basis = ""  # 5 Dec 2026 — same reason
		doc.ts_md_line_used = 0
		_check_duplicate_po_from_mr(doc)

	# ── Copy project from MR to PO ──
	if not doc.project:
		_copy_project_from_mr(doc)

	# ── v2.9.8.37: Mirror ts_project → native project for ERPNext mapper compat ──
	# Native project field is hidden in form (v2.9.8.37); BBPL downstream reads
	# ts_project, but ERPNext PR/PI mappers + project-based reports still need
	# the native `project` column populated. Sync silently on every save.
	if doc.get("ts_project") and doc.project != doc.ts_project:
		doc.project = doc.ts_project

	# ── v2.9.0 Day 3: PO Deduction Terms validation (Plan v4 Gaps 1, 2, inactive guard) ──
	# Runs BEFORE tamper guard so even CEO/MD edits to template/overrides get
	# the rounding + reason-required + inactive-template checks. The new fields
	# are NOT control-plane (no permlevel=1 on parent Custom Field), so the
	# tamper guard does not need them in _PO_GATE_FIELDS.
	_validate_po_deduction_terms(doc)

	# ── Gate-field tamper guard (Security #14) ──
	# CEO + MD do NOT bypass this — control-plane fields stay protected.
	_block_gate_field_tampering(doc, _PO_GATE_FIELDS)

	# 5 Dec 2026 — the Cost Center decides when the MD approves: frozen while the
	# PO waits for approval (CEO + MD included; Administrator only for repairs)
	if (not doc.is_new() and frappe.session.user != "Administrator"
			and (doc.ts_approval_status or "").startswith(("Pending", "Awaiting"))
			and (doc.get("ts_route_basis") or _po_route_by_cost_center())):
		if doc.has_value_changed("cost_center"):
			frappe.throw(_("Cost Center cannot be changed while this PO waits for approval. "
				"Ask the approver to revise the PO first."))
		# item rows too: a kept row keeps its cost centre, a new row takes the PO's
		old = doc.get_doc_before_save()
		was = {r.name: r.get("cost_center") for r in (old.get("items") if old else None) or []}
		moved = [str(r.idx) for r in doc.get("items") or [] if (r.get("cost_center") != was[r.name]
			if r.name in was else (r.get("cost_center") or doc.cost_center) != doc.cost_center)]
		if moved:
			frappe.throw(_("Item row cost centre cannot be changed while this PO waits for approval (row {0}). "
				"Ask the approver to revise the PO first.").format(", ".join(moved)))

	# ── Executive (CEO + MD) override (v2.8.12) ──
	# Allow full business-field edit on Draft + in-approval docs. Capture
	# the changed-field set now; audit log + email are written in
	# po_on_update after the save has committed.
	if not doc.is_new() and doc.docstatus == 0 and is_executive_override_user():
		changes = collect_business_changes(doc)
		if changes:
			doc.flags.executive_override_changes = changes
		return  # skip amount guard for CEO/MD

	if not doc.ts_approval_status:
		return

	status = doc.ts_approval_status
	if status.startswith("Pending") or status.startswith("Awaiting"):
		old_amount = flt(doc.ts_amount_at_submission)
		new_amount = flt(doc.grand_total)
		if old_amount and old_amount != new_amount:
			frappe.throw(
				_("Cannot change PO amount while it is in the approval chain. "
				  "The approver must revise the PO first.")
			)


def po_on_update(doc, method):
	"""v2.8.12 — write executive override audit log + email after successful save.

	Wired as Frappe `on_update` doc_event (fires after both Insert and Update
	saves commit). If amount changed during override + PO is mid-chain, sync
	ts_amount_at_submission so subsequent approvers don't get blocked by
	_validate_amount_unchanged. db_set writes bypass the tamper guard
	(same pattern as legitimate controller writes).
	"""
	# Non-blocking SAVE-time warning: flag PO lines that differ from their source Material
	# Request (quantity any-difference, or price where the MR set a rate) so the buyer sees it
	# the moment they save — not only at Submit for Approval (which a ₹0 PO never reaches).
	# Read-only and self-wrapped fail-soft, so a variance warning can never break a save.
	_warn_if_po_differs_from_mr(doc)

	changes = getattr(doc.flags, "executive_override_changes", None)
	if not changes:
		return

	# Keep the approval chain silent: if amount changed, update the
	# baseline so the next approver's _validate_amount_unchanged passes.
	if "grand_total" in changes or "items" in changes or "taxes" in changes:
		if doc.ts_approval_status and doc.ts_approval_status.startswith("Pending"):
			new_amount = flt(doc.grand_total)
			if new_amount and flt(doc.ts_amount_at_submission) != new_amount:
				doc.db_set("ts_amount_at_submission", new_amount, update_modified=False)

	log_executive_edit(doc, changes)
	notify_executive_edit(doc, changes)


def _check_duplicate_po_from_mr(doc):
	"""Previously blocked duplicate POs from same MR. Removed because ERPNext
	natively supports multiple POs from one MR (partial orders, split suppliers).
	ERPNext tracks per_ordered on MR items to prevent over-ordering."""
	pass


def _copy_project_from_mr(doc):
	"""Auto-copy project + is_new_project from linked MR to PO when PO is created from MR."""
	for item in (doc.get("items") or []):
		if item.material_request:
			mr_data = frappe.db.get_value("Material Request", item.material_request,
				["ts_project", "ts_is_new_project"], as_dict=True)
			if mr_data:
				if mr_data.ts_project:
					doc.project = mr_data.ts_project
				if mr_data.ts_is_new_project:
					doc.ts_is_new_project = mr_data.ts_is_new_project
				return


def mr_before_submit_block_direct(doc, method=None):
	"""v2.9.17.9 — Server-side guard against bypassing the MR approval chain.

	Why: Stock User role has submit=1 on Material Request. Without this guard
	any user (or REST/API call) can submit a draft MR directly via native
	Submit / Ctrl+Shift+Enter / frappe.client.submit — bypassing the
	"Submit for Approval" workflow entirely. Three prod MRs (PR-CF-PRD-26-00008,
	00008-1, 00011) were submitted this way: docstatus=1 with ts_mr_status=
	'Not Submitted' and ts_mr_route=NULL, stranded outside any approval flow.

	State-based guard:
	- Material Transfer + Material Issue: bypass (they have their own Stores
	  Workflow at ts_mr_transfer.handle_before_save and explicit submit endpoints).
	- ts_mr_route set AND ts_mr_status='Approved' AND doc.flags.ts_approval_workflow_call
	  (v2.52.0): legitimate _approve_mr Final Approve path — sets the route + flips
	  status to 'Approved' via db_set, reload()s, sets the flag, then doc.submit().
	  The flag is required because on a submit action frappe runs only validate +
	  before_submit (never before_save, so the L162 tamper guard is not in play) and
	  frappe.client.submit / savedocs / insert(docstatus=1) build the doc from the
	  CALLER'S payload — a forged status/route used to pass this gate.
	- Else: throw with bilingual guidance pointing the user at the
	  'Submit for Approval' button.
	"""
	if not doc:
		return
	# Frappe `before_submit` fires AFTER docstatus is set to 1 in-memory but BEFORE the DB write.
	# So at this point doc.docstatus == 1 (not 0). We allow this hook to act on every submit
	# attempt; the state-based gate below decides legit vs. bypass.
	if (doc.material_request_type or "") in ("Material Transfer", "Material Issue"):
		return  # Stores Workflow has its own submit chain
	route = (doc.get("ts_mr_route") or doc.get("ts_mr_approval_route") or "").strip()
	status = (doc.get("ts_mr_status") or "").strip()
	# v2.52.0 — only the engine's own submit passes (_approve_mr sets the flag on the
	# instance it reloaded from the DB). Deliberately NO Administrator / System Manager
	# exemption: the ERPNext auto-reorder scheduler runs as Administrator and does
	# insert()+submit() on an unrouted Purchase MR — today it is (correctly) refused and
	# logged by reorder_item; an exemption would strand such MRs at docstatus 1.
	# Console repair: db_set state -> doc.reload() -> doc.flags.ts_approval_workflow_call
	# = True -> doc.submit().
	if doc.flags.get("ts_approval_workflow_call") and route and status == "Approved":
		return  # _approve_mr Final Approve path — set state, reload, flag, then submit
	frappe.throw(
		_(
			"Direct submission of Material Requests is not allowed. "
			"Please use the <b>Submit for Approval</b> button so this MR "
			"enters the proper approval chain. (Status: {0}, Route: {1})"
		).format(frappe.utils.escape_html(status or "—"), frappe.utils.escape_html(route or "—")),
		title=_("Use Submit for Approval"),
	)


def mr_before_save(doc, method):
	"""Prevent changes while MR is in approval chain."""
	# ── Gate-field tamper guard (Security #14) ──
	# CEO + MD do NOT bypass this — control-plane fields stay protected.
	_block_gate_field_tampering(doc, _MR_GATE_FIELDS)

	# ── v2.9.9: Stores flow type-branch (Material Transfer + Material Issue) ──
	# Skip ALL Purchase chain logic (cost_center auto-fill, exec override,
	# items-lock-by-status, ts_mr_log writes) for these types.
	# Tamper guard above STILL applies. Kill switch in TS Settings flips
	# this back to legacy behavior if needed (rollback path).
	if doc.material_request_type in ("Material Transfer", "Material Issue"):
		from trustbit_ethanol.ts_gate_entry.ts_mr_transfer import (
			_is_flow_enabled, handle_before_save,
		)
		if _is_flow_enabled():
			handle_before_save(doc)
			return  # SKIP all Purchase logic below

	# ── v2.9.0.6 (Bug 11.F): defensive CC fill ──
	# Frappe auto-fills item rows' cost_center from Item.default_cost_center
	# (often "Main - BBPL"), causing User Permission errors for users
	# restricted to specific CCs. JS handles the proactive fix; this is the
	# server-side safety net for API-driven creates / imports / programmatic
	# saves that bypass the JS layer.
	if doc.cost_center:
		for row in (doc.items or []):
			if not row.cost_center or row.cost_center != doc.cost_center:
				row.cost_center = doc.cost_center

	# ── Executive (CEO + MD) override (v2.8.12) ──
	if not doc.is_new() and doc.docstatus == 0 and is_executive_override_user():
		changes = collect_business_changes(doc)
		if changes:
			doc.flags.executive_override_changes = changes
		return  # skip items-in-chain guard for CEO/MD

	if not hasattr(doc, "ts_mr_status") or not doc.ts_mr_status:
		return

	status = doc.ts_mr_status
	if status.startswith("Pending") or status.startswith("On Hold") or status in ("Rejected",):
		if not doc.is_new() and doc.has_value_changed("items"):
			frappe.throw(
				_("Cannot modify MR items while it is in the approval chain (status: {0}). "
				  "The approver must revise the MR first.").format(status)
			)


def mr_on_update(doc, method):
	"""v2.8.12 — write executive override audit log + email after successful save.

	Wired as Frappe `on_update` doc_event (fires after both Insert and Update).
	"""
	changes = getattr(doc.flags, "executive_override_changes", None)
	if changes:
		log_executive_edit(doc, changes)
		notify_executive_edit(doc, changes)


# ═══════════════════════════════════════════════════════════════════════
#  SLA CHECKER
# ═══════════════════════════════════════════════════════════════════════

def check_approval_sla():
	"""Find POs stuck at any approval step beyond SLA hours."""
	settings = frappe.get_single("TS Settings")
	if not settings.approval_sla_hours:
		return

	sla_hours = cint(settings.approval_sla_hours)
	threshold = add_to_date(now_datetime(), hours=-1 * sla_hours)

	stuck_pos = frappe.get_all("Purchase Order",
		filters={
			"ts_approval_status": ["like", "Pending%"],
			"modified": ["<", threshold],
			"docstatus": 0,
		},
		fields=["name", "ts_approval_status", "grand_total", "modified",
				"ts_current_step", "ts_approval_rule", "ts_last_sla_alert"])

	if not stuck_pos:
		return

	for po_data in stuck_pos:
		# Lock the row to prevent duplicate SLA alerts from concurrent scheduler workers
		frappe.db.sql("SELECT name FROM `tabPurchase Order` WHERE name = %s FOR UPDATE", po_data.name)

		if po_data.ts_last_sla_alert:
			last_alert_hours = time_diff_in_hours(now_datetime(), po_data.ts_last_sla_alert)
			if last_alert_hours < sla_hours:
				continue

		hours_stuck = round(time_diff_in_hours(now_datetime(), po_data.modified), 1)

		frappe.db.set_value("Purchase Order", po_data.name,
			"ts_last_sla_alert", now_datetime(), update_modified=False)

		if settings.approval_sla_email:
			amount_str = frappe.format_value(flt(po_data.grand_total), {"fieldtype": "Currency"})
			esc = frappe.utils.escape_html
			frappe.sendmail(
				recipients=[settings.approval_sla_email],
				subject=f"[CTL Alert] PO {po_data.name} stuck at {po_data.ts_approval_status} for {hours_stuck}h",
				message=f"""
				<p>Purchase Order <strong>{esc(po_data.name)}</strong> ({esc(amount_str)}) has been stuck
				at <strong>{esc(po_data.ts_approval_status)}</strong> for <strong>{hours_stuck} hours</strong>,
				exceeding the {sla_hours}-hour CTL (Committed Time Limit).</p>
				<p><a href="{frappe.utils.get_url()}/app/purchase-order/{esc(po_data.name)}">View PO</a></p>
				""",
			)

		if settings.approval_escalation_enabled:
			_auto_escalate(po_data)

	# Also check stuck Material Requests
	stuck_mrs = frappe.get_all("Material Request",
		filters={
			"ts_mr_status": ["like", "Pending%"],
			"modified": ["<", threshold],
			"docstatus": 0,
		},
		fields=["name", "ts_mr_status", "modified", "ts_mr_last_sla_alert"])

	for mr_data in stuck_mrs:
		frappe.db.sql("SELECT name FROM `tabMaterial Request` WHERE name = %s FOR UPDATE", mr_data.name)

		if mr_data.ts_mr_last_sla_alert:
			last_alert_hours = time_diff_in_hours(now_datetime(), mr_data.ts_mr_last_sla_alert)
			if last_alert_hours < sla_hours:
				continue

		hours_stuck = round(time_diff_in_hours(now_datetime(), mr_data.modified), 1)

		frappe.db.set_value("Material Request", mr_data.name,
			"ts_mr_last_sla_alert", now_datetime(), update_modified=False)

		if settings.approval_sla_email:
			esc = frappe.utils.escape_html
			frappe.sendmail(
				recipients=[settings.approval_sla_email],
				subject=f"[CTL Alert] MR {mr_data.name} stuck at {mr_data.ts_mr_status} for {hours_stuck}h",
				message=f"""
				<p>Material Request <strong>{esc(mr_data.name)}</strong> has been stuck
				at <strong>{esc(mr_data.ts_mr_status)}</strong> for <strong>{hours_stuck} hours</strong>,
				exceeding the {sla_hours}-hour CTL (Committed Time Limit).</p>
				<p><a href="{frappe.utils.get_url()}/app/material-request/{esc(mr_data.name)}">View MR</a></p>
				""",
			)

	frappe.db.commit()


def _auto_escalate(po_data):
	"""Auto-forward a stuck PO to the next approval step."""
	if not po_data.ts_approval_rule:
		return

	doc = frappe.get_doc("Purchase Order", po_data.name, for_update=True)
	rule = frappe.get_doc("TS PO Approval Rule", po_data.ts_approval_rule)
	steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
	current_step_order = cint(po_data.ts_current_step)

	next_step = _get_next_step(steps, current_step_order)
	if not next_step or next_step.is_manual_trigger:
		return  # Don't auto-escalate to manual-trigger steps (MD)

	next_label = next_step.role_label or next_step.role
	current_state = doc.ts_approval_status
	next_state = f"Pending {next_label}"

	_log_approval_action(doc, "Forwarded", current_state, next_state,
		comment=f"Auto-escalated due to CTL breach",
		po_amount=flt(doc.grand_total),
		step_order=next_step.step_order, purchase_category=doc.ts_purchase_category)

	doc.db_set({
		"ts_approval_status": next_state,
		"ts_current_step": next_step.step_order,
		"ts_last_action": f"Auto-escalated to {next_label} (CTL breach) on {now_datetime().strftime('%d %b %Y %H:%M')}",
	}, update_modified=True)

	_send_approval_notification(doc, "pending_approval",
		_get_role_users(next_step.role),
		extra={"next_role": next_label, "escalated": True})


# ═══════════════════════════════════════════════════════════════════════
#  v2.10.0 — Budget override resume helper
# ═══════════════════════════════════════════════════════════════════════


def _assign_route_and_first_step(doc):
	"""Route selection + step-1 status assignment WITHOUT breach detection.

	Called by ts_budget_override._resume_normal_route after CEO approves the override.
	Caller MUST set frappe.flags.in_budget_override_approval = True so the gate-field
	tamper guard allows the status mutation and the breach detector inside
	_submit_*_for_approval is bypassed (defensive — we don't call _submit_* here).
	"""
	originator = (
		(doc.get("ts_mr_submitted_by") if doc.doctype == "Material Request" else doc.get("ts_submitted_by"))
		or doc.owner
	)

	if doc.doctype == "Purchase Order":
		route = _route_po(doc)
		category, rule_name = route["category"], route["rule"]
		rule = frappe.get_doc("TS PO Approval Rule", rule_name)
		steps = sorted(rule.approval_steps, key=lambda s: s.step_order)
		target = _get_target_step_with_skip(steps, originator)
		next_state = f"Pending {target.role_label or target.role}"
		self_skip_impossible = (
			target == steps[0]
			and target.role in frappe.get_roles(originator)
			and len(steps) == 1
		)
		doc.db_set({
			"ts_approval_status": next_state,
			"ts_purchase_category": category,
			"ts_approval_rule": rule_name,
			"ts_current_step": target.step_order,
			"ts_total_steps": len(steps),
			"ts_can_send_to_md": 0,
			"ts_self_skip_impossible": 1 if self_skip_impossible else 0,
			"ts_amount_at_submission": flt(doc.grand_total),
			"ts_route_basis": route["basis"],
			"ts_md_line_used": route["line"],
			"ts_last_action": f"Resumed after budget override on {now_datetime().strftime('%d %b %Y %H:%M')}",
		}, update_modified=True)
		_log_approval_action(
			doc,
			"Resumed after Budget Override",  # v2.10.0.2 — TS Approval Log.action Select now includes this value
			"Pending Budget Override",
			next_state,
			po_amount=flt(doc.grand_total),
			step_order=target.step_order,
			purchase_category=category,
		)
		_send_approval_notification(
			doc,
			"pending_approval",
			_get_role_users(target.role),
			extra={"next_role": target.role_label or target.role, "resumed_from_budget_override": True},
		)
		return next_state

	if doc.doctype == "Material Request":
		cost_center = _get_mr_cost_center(doc)
		route_name = _find_mr_route(cost_center, doc.material_request_type)
		if not route_name:
			frappe.throw(
				_("No MR approval route configured for Cost Center: {0}").format(cost_center)
			)
		route_doc = frappe.get_doc("TS MR Approval Route", route_name)
		steps = sorted(route_doc.approval_steps, key=lambda s: s.step_order)
		target = _get_target_step_for_mr(steps, originator, cost_center, route=route_doc)
		next_state = f"Pending {target.role_label or target.role}"
		self_skip_impossible = (
			target == steps[0]
			and target.role in frappe.get_roles(originator)
			and len(steps) == 1
		)
		doc.db_set({
			"ts_mr_status": next_state,
			"ts_mr_route": route_name,
			"ts_mr_approval_route": route_name,
			"ts_mr_current_step": target.step_order,
			"ts_mr_total_steps": len(steps),
			"ts_mr_self_skip_impossible": 1 if self_skip_impossible else 0,
		}, update_modified=True)
		_log_mr_action(
			doc,
			"Resumed after Budget Override",  # v2.10.0.2 — TS Approval Log.action Select now includes this value
			"Pending Budget Override",
			next_state,
			step_order=target.step_order,
			purchase_category=route_name,
		)
		cc_config = get_cc_config(cost_center)
		recipients = []
		if cc_config:
			recipients = get_cc_users_for_step(cc_config, target.step_order, route=route_doc)
		if not recipients:
			recipients = _get_role_users(target.role)
		_send_approval_notification(
			doc,
			"mr_pending",
			recipients,
			extra={"next_role": target.role_label or target.role, "resumed_from_budget_override": True},
		)
		return next_state

	frappe.throw(
		_("Cannot resume route for {0} — only Material Request and Purchase Order are supported.").format(
			doc.doctype
		)
	)
