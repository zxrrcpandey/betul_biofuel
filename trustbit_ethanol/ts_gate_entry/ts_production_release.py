# Copyright (c) 2026, Trustbit Technologies and contributors
# For license information, please see license.txt
#
# TS Production — Store-Manager raw-material RELEASE gate (Production Logging).
#
# The SINGLE approval gate in the flow (decision 3 — no CEO gate). Copies the
# proven ts_mr_transfer.py "draft SE + role gate + creator != approver + revert-on-
# cancel" pattern (Pattern C). Orchestrates the Work-Order/Job-Card automation engine
# in ts_production_wo.py.
#
# State machine (ts_variance_status; is_submittable=0):
#   Draft -> Pending Stores Release   submit_for_release()  (PM; creates WO + draft SE)
#   Pending Stores Release -> Released  approve_release()    (Store Mgr; submits SE)
#   Released -> Completed                approve_release()    (same call: Job Cards +
#                                                              Manufacture SE + close WO)
#   Released -> Completed                complete_released_production()  (idempotent re-run)
#   Pending Stores Release -> Rejected   reject_release()     (Store Mgr; cancels WO + SE)
#
# Automatic release (18 Dec 2026, TS Settings.ts_production_auto_release, Single flow only):
# submit_for_release() releases every department's portion and the Stores portion itself,
# as the submitter, through the same checks as approve_release(). Nothing is saved if the
# release cannot be posted, so the run stays Draft.
#
# 'Released' is recoverable: the chain spans multiple submits; on any failure AFTER the
# release SE submits we leave the entry at 'Released' (RM is in WIP, WO In Process) and
# the operator re-runs complete_released_production() — never half-completing a WO.
#
# Discipline:
#   - All mutations @frappe.whitelist(methods=["POST"])             (Lesson 175)
#   - Role gate up front + frappe.has_permission(..., throw=True)   (Lesson 224)
#   - ignore_permissions SE inserts paired with explicit has_permission (Lesson 175/224)
#   - Pre-flight ALL hard checks BEFORE any submit; status flips LAST (Lesson 288)
#   - Control-plane fields via db_set (skip save hooks); tamper-guarded (Lesson 162)
#   - Notifications best-effort, each in its own try/except         (Lesson 238/276)

import frappe
from frappe import _
from frappe.utils import (flt, cint, now_datetime, escape_html, strip_html, getdate, nowdate,
                          date_diff, formatdate)

from trustbit_ethanol.ts_gate_entry import ts_production_api as api
from trustbit_ethanol.ts_gate_entry import ts_production_wo as wo_engine

DOCTYPE = "TS Production Entry"


# ─────────────────────────────────────────────────────────────────────────
#  ROLE HELPERS
# ─────────────────────────────────────────────────────────────────────────

def _is_admin(user=None):
	user = user or frappe.session.user
	return (user == "Administrator") or ("System Manager" in frappe.get_roles(user))


def _is_store_manager(user=None):
	user = user or frappe.session.user
	return "Stores Manager" in frappe.get_roles(user)


def _is_production_manager(user=None):
	"""Production Manager creator role. ERPNext-native Manufacturing roles are reused."""
	user = user or frappe.session.user
	roles = frappe.get_roles(user)
	return ("Manufacturing Manager" in roles) or ("Manufacturing User" in roles)


def _releaser_configured(cfg):
	return bool((cfg or {}).get("releaser_user") or (cfg or {}).get("releaser_role"))


def _can_release_cfg(cfg, user=None):
	"""Identity gate for ONE run's Stores release (v2.41.1).

	Recipient-row semantics (v2.21 UAT ⑤): a configured USER matches ONLY that
	user; the ROLE fans out ONLY when no user is set. A configured releaser
	REPLACES the Stores Manager for that BOM (strict — user decision 19 Aug 2026);
	_is_admin stays the recovery hatch. No releaser configured => today's
	Stores-Manager gate, byte-identical."""
	user = user or frappe.session.user
	if _is_admin(user):
		return True
	ru = (cfg or {}).get("releaser_user")
	rr = (cfg or {}).get("releaser_role")
	if ru:
		return user == ru
	if rr:
		return rr in frappe.get_roles(user)
	return _is_store_manager(user)


# ─────────────────────────────────────────────────────────────────────────
#  1) SUBMIT FOR RELEASE  (Production Manager)
# ─────────────────────────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def submit_for_release(name):
	"""Production Manager submits a Draft for the Store-Manager release gate.

	Creates + submits a Work Order (Job Cards auto-create for ops BOMs), builds the
	DRAFT Material-Transfer-for-Manufacture Stock Entry, and flips the entry to
	'Pending Stores Release'. Variance is computed for information only (NO CEO gate).

	State: Draft -> Pending Stores Release.
	"""
	api._require_enabled()
	# Row lock: a double click must never submit (and release) the same run twice.
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	frappe.has_permission(DOCTYPE, "write", doc=doc, throw=True)
	auto = api.auto_release_on()

	user = frappe.session.user
	if not (user == doc.owner or _is_production_manager(user) or _is_admin(user)):
		frappe.throw(
			_("Only the creator or a Production Manager can submit this run for release."),
			exc=frappe.PermissionError,
		)

	if doc.ts_variance_status != "Draft":
		frappe.throw(_("Only a Draft entry can be submitted for release (current status: {0}).").format(
			doc.ts_variance_status))
	if doc.flow_type == "Multiple":
		# v6 security — a REST insert can preset flow_type; a Multiple run here would skip G0/G10
		frappe.throw(_("{0} is a Multiple-flow entry. Submit it from the Multiple flow.").format(name))

	# Fresh variance + sanity (variance is informational in this flow)
	api.compute_and_set_variance(doc)
	api.validate_entry(doc)
	if flt(doc.actual_produced_qty) <= 0:
		frappe.throw(_("Enter the Actual Produced Qty before submitting for release."))
	if not doc.materials:
		frappe.throw(_("Pull the standard from the BOM and enter the raw materials before submitting."))

	settings = api._get_settings()

	# Pre-flight valuation hard-block BEFORE creating any backing doc (Lesson 288).
	api._block_if_missing_valuation(doc, settings)
	# Pre-flight (14 Jul audit): a department-claimed material MUST be in the BOM,
	# else it would be released into WIP and stranded (Manufacture consumes BOM only).
	from trustbit_ethanol.ts_gate_entry import ts_production_dept_release as dept_rel
	dept_rel.preflight_bom_membership(doc)
	# v6 G0 — refuse while a Material Issue already covers this Production Date (the
	# material would be counted twice). Real user, BEFORE any Work Order / Stock Entry.
	covered_windows = api._assert_no_issue_covers_date(doc, stage="submit")
	back_dated = bool(doc.posting_date and getdate(doc.posting_date) < getdate(nowdate()))

	# Capture BOM branch attributes for the release/automation steps.
	attrs = wo_engine.read_bom_attrs(doc.bom)

	# Create + submit the Work Order (ops BOM -> Job Cards auto-create) + build the
	# DRAFT release Stock Entry. Elevated: WO submit triggers NESTED Job Card creation
	# and the SE insert needs perms the creator/PM may not hold (the run is authorized
	# at this gate; the permission branch above admits a non-Manufacturing owner). The
	# control/audit db_set writes below run OUTSIDE this block, as the real user.
	release_se = None
	se_error = None
	with wo_engine.system_session():
		wo_name = wo_engine.create_and_submit_work_order(doc, settings)
		# DRAFT release Stock Entry (docstatus 0 — Store Manager is the gate).
		try:
			release_se = wo_engine.build_draft_release_se(wo_name, settings, doc)
		except frappe.ValidationError:
			raise
		except Exception as e:
			se_error = str(e)
			try:
				frappe.log_error(title="TS Production release SE draft failed", message=f"{name}: {e}")
			except Exception:
				pass

	if not release_se:
		# Roll back the WO so we never leave an orphan submitted WO without a release SE.
		try:
			from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
			with wo_engine.system_session():
				close_work_order(wo_name, "Closed")
		except Exception:
			frappe.clear_messages()
		frappe.db.rollback()
		frappe.throw(
			_("The raw-material release Stock Entry could not be prepared, so the run was NOT "
			  "submitted:") + "<br><br>" + escape_html(se_error or "unknown"),
			title=_("Release Could Not Be Prepared"),
		)

	# Snapshot + control-field writes (db_set — skip save hooks; tamper-guarded).
	doc.db_set("actual_produced_qty_at_submission", flt(doc.actual_produced_qty), update_modified=False)
	doc.db_set("submitted_by", user, update_modified=False)
	doc.db_set("work_order", wo_name, update_modified=False)
	doc.db_set("release_stock_entry", release_se, update_modified=False)
	doc.db_set("bom_with_operations", cint(attrs["with_operations"]), update_modified=False)
	doc.db_set("bom_transfer_material_against", attrs["transfer_material_against"], update_modified=False)
	doc.db_set("material_variance_pct", flt(doc.material_variance_pct), update_modified=False)
	doc.db_set("produced_variance_pct", flt(doc.produced_variance_pct), update_modified=False)
	doc.db_set("variance_breach", cint(doc.variance_breach), update_modified=False)
	doc.db_set("ts_variance_status", "Pending Stores Release", update_modified=False)
	doc.add_comment(
		"Comment",
		_("Submitted for release by {0}. Work Order {1} + draft Release SE {2} created.").format(
			user, wo_name, release_se),
	)
	if back_dated:
		_days = date_diff(nowdate(), doc.posting_date)
		doc.add_comment("Comment", api._bi(
			_("Submitted by {0} with Production Date {1}, back-dated by {2} day(s).").format(
				escape_html(user), formatdate(doc.posting_date), _days),
			"{0} ने Production Date {1} के साथ Submit किया। यह तारीख {2} दिन पीछे की है।".format(
				escape_html(user), formatdate(doc.posting_date), _days)))
	# v2.21 (client request 13 Jul) — split the release: any run item sourced from a
	# department-claimed warehouse becomes that department's release slot (they enter
	# the ACTUAL qty). No-op when no category claims a warehouse (today's behavior).
	dept_categories = []
	try:
		from trustbit_ethanol.ts_gate_entry import ts_production_dept_release as dept_rel
		created = dept_rel.build_release_slots(doc, release_se, auto_release=auto) or []
		dept_categories = [frappe.db.get_value("TS Production Release Slot", c, "category")
		                   for c in created]
	except Exception:
		if auto:
			raise  # nobody reviews an automatic release: undo the whole submit
		frappe.log_error(title="TS dept release slot build failed",
		                 message=f"{name}: {frappe.get_traceback()}")
		frappe.clear_messages()
	# v6 G5 at PM submit (back-dated runs only): the stock must have existed on the
	# Production Date. Runs AFTER the department slots re-pointed their rows and BEFORE
	# anything is committed — a shortage rolls the whole request back (no WO/SE left).
	if back_dated or doc.get("run_time") or auto:
		shortages = wo_engine.check_stock_available(
			release_se, base_date=api._release_base_date(doc) if auto else None,
			run_time=doc.get("run_time"))
		if shortages:
			frappe.db.rollback()
			api.throw_stock_shortage(shortages, shortages[0].get("as_of") or doc.posting_date,
			                         run=doc.name, stage="submit", run_time=doc.get("run_time"))
	partial_note = None
	try:
		partial_note = api._partial_period_note(doc, covered_windows)
	except Exception:
		frappe.log_error(title="TS production partial-period note failed",
		                 message=f"{name}: {frappe.get_traceback()}")
		frappe.clear_messages()  # an advisory note never blocks the submit (L238/276)
	if auto:
		out = _release_and_complete(doc, settings, auto=True)
		out.update({"auto_released": True, "work_order": wo_name,
		            "posting_date": str(doc.posting_date or ""), "back_dated": back_dated,
		            "partial_period_note": partial_note})
		return out
	try:
		api._notify_stores_managers_release(doc)
	except Exception:
		frappe.clear_messages()
	frappe.db.commit()
	return {
		"ok": True,
		"ts_variance_status": "Pending Stores Release",
		"work_order": wo_name,
		"release_stock_entry": release_se,
		"department_categories": [c for c in dept_categories if c],
		"posting_date": str(doc.posting_date or ""),
		"back_dated": back_dated,
		"partial_period_note": partial_note,
		"message": _("Submitted to the Stores Manager for raw-material release."),
	}


# ─────────────────────────────────────────────────────────────────────────
#  2) APPROVE RELEASE  (Store Manager)  — fires the whole automation chain
# ─────────────────────────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def approve_release(name):
	"""Store Manager approves the raw-material release and runs the automation chain.

	Pre-flights ALL hard checks BEFORE any submit; then submits the release SE,
	auto-completes Job Cards (ops BOMs), submits the Manufacture SE, closes the WO,
	auto-returns surplus WIP, and flips the entry to 'Completed' LAST (Lesson 288).

	State: Pending Stores Release -> Released -> Completed (single call).
	Separation of duties: the submitter may not approve their own release.
	"""
	api._require_enabled()
	doc = frappe.get_doc(DOCTYPE, name)

	# v2.41.1 — a BOM with a configured releaser is released by THAT identity
	# (user-wins over role), not the Stores Manager; admin stays the recovery hatch.
	cfg = wo_engine.bom_config(doc.bom, getattr(doc, "flow_type", None) or "Single")
	if not _can_release_cfg(cfg):
		who = cfg.get("releaser_user") or cfg.get("releaser_role")
		if who:
			frappe.throw(
				_("Only {0} may release raw material for BOM {1} (TS Settings → "
				  "BOM-wise Production Config).").format(
					escape_html(who), escape_html(doc.bom or "")),
				exc=frappe.PermissionError)
		frappe.throw(_("Only a Stores Manager can approve the raw-material release."),
					 exc=frappe.PermissionError)
	# Named message instead of has_permission's empty PermissionError — a configured
	# releaser without a Manufacturing/Stores role hits exactly this (live-data F-1).
	if not frappe.has_permission(DOCTYPE, "write", doc=doc):
		frappe.throw(
			_("You are allowed to release this BOM, but your account has no write "
			  "access to Production Entries — ask IT to add a Manufacturing or "
			  "Stores role."),
			exc=frappe.PermissionError)

	if doc.ts_variance_status != "Pending Stores Release":
		frappe.throw(_("Only a 'Pending Stores Release' entry can be approved (current status: {0}).").format(
			doc.ts_variance_status))

	# Separation of duties (creator != approver; admin bypass for recovery).
	# v2.41.1 (user decision 19 Aug 2026): a CONFIGURED releaser is exempt — a
	# one-person department may release its own submission; SoD stays in force
	# for the default Stores-Manager gate.
	if (doc.submitted_by == frappe.session.user and not _is_admin()
			and not _releaser_configured(cfg)):
		frappe.throw(
			_("You submitted this run, so you cannot approve its release (separation of duties)."),
			exc=frappe.PermissionError,
		)
	elif doc.submitted_by == frappe.session.user and _releaser_configured(cfg):
		# Audit trail: record that SoD was WAIVED by the per-BOM releaser config —
		# a later reviewer otherwise sees submitted_by == releaser unexplained.
		try:
			doc.add_comment("Comment",
				_("Separation of duties waived: {0} is the configured releaser for "
				  "BOM {1} (TS Settings → BOM-wise Production Config) and released "
				  "their own run.").format(
					escape_html(frappe.session.user), escape_html(doc.bom or "")))
		except Exception:
			frappe.clear_messages()  # best-effort, never blocks the release (L238)

	# v2.21 (client request 13 Jul) — the Store Manager is the FINAL gate: every
	# department must release its own material first. No-op when no slots exist.
	from trustbit_ethanol.ts_gate_entry import ts_production_dept_release as dept_rel
	dept_rel.assert_all_slots_released(doc.name)
	# 17 Jul — the SE must still MATCH the departments' released actuals (blocks
	# any post-release edit of the draft SE, whoever made it).
	dept_rel.assert_se_matches_slots(doc.name, doc.release_stock_entry)

	if not doc.release_stock_entry or not doc.work_order:
		frappe.throw(_("This entry has no Work Order / release Stock Entry — re-submit it for release."))

	return _release_and_complete(doc, api._get_settings())


def _release_and_complete(doc, settings, auto=False):
	"""Pre-flight, submit the release Stock Entry, then run the completion chain. The
	caller has already authorized the user (approve_release, or submit_for_release when
	automatic release is on). Nothing is committed before the release entry is posted."""
	# ── PRE-FLIGHT (BEFORE any submit) ───────────────────────────────────
	# 1) Valuation hard-block (re-check; the form may have changed).
	api._block_if_missing_valuation(doc, settings)
	# 1b) v6 G0 re-check — a covering Material Issue submitted since the PM submit
	# (the run stays 'Pending Stores Release'; nothing is submitted before this throw).
	api._assert_no_issue_covers_date(doc, stage="approve")
	# 2) Overproduction guard: produced <= WO planned qty.
	wo_qty = flt(frappe.db.get_value("Work Order", doc.work_order, "qty"))
	if flt(doc.actual_produced_qty) > wo_qty + 1e-9:
		frappe.throw(
			_("Produced qty ({0}) exceeds the Work Order planned qty ({1}). "
			  "Reject and re-submit with the correct qty.").format(
				flt(doc.actual_produced_qty), wo_qty),
			title=_("Over-Production"),
		)
	# 3) Stock availability for the release SE rows (avoid NegativeStockError mid-chain).
	# v6 — the run's locked Production Date governs the release (None = pre-change draft)
	rel_base = api._release_base_date(doc)
	rel_time = doc.get("run_time") if rel_base else None
	shortages = wo_engine.check_stock_available(doc.release_stock_entry, base_date=rel_base,
	                                            run_time=rel_time)
	if shortages:
		# v6 M13 — English block then Hindi block; stock as of the date the entry posts
		api.throw_stock_shortage(shortages, shortages[0].get("as_of") or nowdate(),
		                         run=doc.name, stage="approve")

	# ── SUBMIT release SE -> entry becomes recoverable 'Released' ─────────
	# Elevated: authorized at this gate, but the SE submit drives nested docs
	# (Project cost roll-up) whose own perms the Stores Manager doesn't hold.
	with wo_engine.system_session():
		wo_engine.submit_release_se(doc.release_stock_entry, base_date=rel_base, run_time=rel_time)
	released_val = wo_engine.released_value(doc.release_stock_entry)
	doc.db_set("released_by", frappe.session.user, update_modified=False)
	doc.db_set("released_at", now_datetime(), update_modified=False)
	doc.db_set("wip_released_qty", flt(released_val), update_modified=False)
	doc.db_set("ts_variance_status", "Released", update_modified=False)
	doc.add_comment(
		"Comment",
		_("Released by {0}. Release SE {1} submitted (material moved Stores → WIP).").format(
			frappe.session.user, doc.release_stock_entry)
		+ (" " + _("Automatic release on Submit (TS Settings): no separate Stores or department "
		           "approval.") if auto else ""),
	)
	frappe.db.commit()  # checkpoint — RM is in WIP; the rest is recoverable.

	# ── Run the rest of the chain (idempotent) ───────────────────────────
	actor = frappe.session.user
	try:
		with wo_engine.system_session():
			return _run_completion_chain(doc.name, settings, actor=actor)
	except frappe.ValidationError:
		# The release is saved and the chain undid its own attempt. On an automatic
		# release report that state (the chain's message still reaches the user) instead
		# of failing the Submit, which would read as "not submitted".
		if not auto:
			raise
		return {"ok": False, "ts_variance_status": "Released",
		        "release_stock_entry": doc.release_stock_entry,
		        "message": _("Raw material released, but production is not completed yet. Open the run "
		                     "and click 'Complete Production'.")}


# ─────────────────────────────────────────────────────────────────────────
#  3) REJECT RELEASE  (Store Manager)
# ─────────────────────────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def reject_release(name, reason):
	"""Reject the release: cancels the draft release SE + the WO (and its
	auto-created Job Cards). State: Pending Stores Release -> Rejected.

	Business rule (client, 3 Jul): a Store Manager may ONLY Release — never reject.
	Reject is retained as an ADMIN-ONLY recovery escape-hatch (Lesson 142: enforce
	the role restriction server-side, not just by hiding the button)."""
	api._require_enabled()
	reason = (reason or "").strip()
	if len(reason) < 10:
		frappe.throw(_("Rejection reason must be at least 10 characters."))

	doc = frappe.get_doc(DOCTYPE, name)
	if not _is_admin():
		frappe.throw(_("The raw-material release cannot be rejected by a Store Manager. "
					   "Store Managers release only."),
					 exc=frappe.PermissionError)
	frappe.has_permission(DOCTYPE, "write", doc=doc, throw=True)

	if doc.ts_variance_status != "Pending Stores Release":
		frappe.throw(_("Only a 'Pending Stores Release' entry can be rejected (current status: {0}).").format(
			doc.ts_variance_status))

	# Tear down the draft release SE (never submitted yet) + the WO + its Job Cards.
	# Detach the link FIRST so se.delete() doesn't hit LinkExistsError (the PE still
	# pointed at the SE, so the delete was silently failing and orphaning the draft).
	rel_se = doc.release_stock_entry
	doc.db_set("release_stock_entry", None, update_modified=False)
	# 17 Jul — void the run's release slots (stale Pending slots would block resubmit)
	try:
		from trustbit_ethanol.ts_gate_entry import ts_production_dept_release as dept_rel
		dept_rel.cancel_run_slots(doc.name)
	except Exception:
		frappe.clear_messages()
	# Elevated: cancelling the WO + its Job Cards (and any nested on_cancel side-effects)
	# needs perms the Stores Manager doesn't hold; authorized at this gate. Audit writes
	# (rejected_by / comment) happen OUTSIDE the block, as the real user.
	with wo_engine.system_session():
		if rel_se:
			try:
				se = frappe.get_doc("Stock Entry", rel_se)
				if se.docstatus == 0:
					se.flags.ignore_permissions = True
					se.delete()
			except Exception:
				frappe.clear_messages()
		if doc.work_order:
			_cancel_work_order_and_job_cards(doc.work_order)

	doc.db_set("ts_variance_status", "Rejected", update_modified=False)
	doc.db_set("rejected_by", frappe.session.user, update_modified=False)
	doc.db_set("rejection_reason", reason, update_modified=False)
	doc.add_comment(
		"Comment",
		_("Release rejected by {0}. Reason: {1}").format(frappe.session.user, escape_html(reason)),
	)
	try:
		api._notify_creator(doc, "rejected")
	except Exception:
		frappe.clear_messages()
	frappe.db.commit()
	return {"ok": True, "ts_variance_status": "Rejected"}


# ─────────────────────────────────────────────────────────────────────────
#  3b) BY-PRODUCT POST DISTRIBUTION  (Single flow, 23 Jul — PM splits by-products)
# ─────────────────────────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def complete_single_distribution(name, distribution):
	"""PM posts the OUTPUT warehouse split for a Single-flow run paused at
	'Awaiting Distribution'. The finished good IS splittable (23 Jul; a missing FG
	row is synthesized at the default FG warehouse — v2.41.2 relies on this for
	no-by-product BOMs); each item's split must total EXACTLY its actual qty. One
	Manufacture SE posts the split, then the chain tail (close WO, surplus, recon)
	completes.

	Validation is the LOCKED Multiple-flow `_validate_distribution` (flow-agnostic:
	item membership, qty>0, per-item exact totals, warehouse exists + same company)
	— imported, never edited; the FG row is synthesized server-side."""
	import json as _json
	api._require_enabled()
	doc = frappe.get_doc(DOCTYPE, name)
	frappe.has_permission(DOCTYPE, "write", doc=doc, throw=True)
	user = frappe.session.user
	if not (user == doc.owner or _is_production_manager(user) or _is_admin(user)):
		frappe.throw(_("Only the run's creator or a Manufacturing Manager can post "
		               "the by-product distribution."), frappe.PermissionError)
	if doc.flow_type == "Multiple":
		frappe.throw(_("{0} is a Multiple-flow run — use its own distribution flow.").format(name))
	if doc.ts_variance_status != "Awaiting Distribution":
		frappe.throw(_("By-product distribution is only possible from 'Awaiting "
		               "Distribution' (current: {0}).").format(doc.ts_variance_status))

	if isinstance(distribution, str):
		distribution = _json.loads(distribution or "[]")
	settings = api._get_settings()
	rows_in = [{"item_code": (d.get("item_code") or "").strip(),
	            "warehouse": (d.get("warehouse") or "").strip(),
	            "qty": flt(d.get("qty")), "uom": d.get("uom")}
	           for d in (distribution or [])]
	# The PM may now choose the FINISHED GOOD's warehouse(s) too (23 Jul). If the
	# payload carries no FG row, fall back to synthesizing it unsplit at the TS
	# Settings default — keeps older clients and by-products-only splits working.
	if not any(r["item_code"] == doc.production_item for r in rows_in):
		fg_wh = settings.get("fg_warehouse")
		if not fg_wh:
			frappe.throw(_("Configure the Finished-Goods Warehouse in TS Settings first."))
		rows_in.insert(0, {"item_code": doc.production_item, "warehouse": fg_wh,
		                   "qty": flt(doc.actual_produced_qty), "uom": doc.production_uom})
	# The imported validator enforces per-item exact totals over FG + every by-product,
	# so a client-supplied FG split can never under/over-produce.
	from trustbit_ethanol.ts_gate_entry.ts_production_multi import _validate_distribution
	rows = _validate_distribution(doc, rows_in)

	bp_split, fg_split = {}, {}
	for r in rows:
		target = fg_split if r["line_type"] == "Finished" else bp_split
		target.setdefault(r["item_code"], []).append((flt(r["qty"]), r["warehouse"]))
	if not bp_split and not fg_split:
		frappe.throw(_("No distribution rows given."))

	# RESUME path (6 Aug, PROD-2026-00824 forensics): if a prior attempt already
	# SUBMITTED the Manufacture SE and then failed on a LATER step, the SE carries
	# the FIRST split — do NOT overwrite the fg_distribution audit with the retry's
	# rows (audit must match the posted SE) and do NOT pass a new split; just finish
	# the remaining chain steps idempotently.
	_existing_mfg = frappe.get_all("Stock Entry", filters={
		"work_order": doc.work_order, "purpose": "Manufacture", "docstatus": 1},
		pluck="name", limit=1)
	if _existing_mfg:
		doc.add_comment("Comment", _(
			"Resuming completion by {0} — the split was already posted via {1}; "
			"finishing the remaining steps.").format(user, _existing_mfg[0]))
		with wo_engine.system_session():
			return _run_completion_chain(doc.name, settings, actor=user)

	# Persist the split for audit (existing child table; children not tamper-guarded).
	with wo_engine.system_session():
		doc.set("fg_distribution", [])
		for r in rows:
			doc.append("fg_distribution", r)
		doc.flags.ignore_permissions = True
		doc.save()
	doc.add_comment("Comment", _(
		"Distribution posted by {0} — finished good across {1} warehouse(s), "
		"by-products across {2} row(s).").format(
		user, sum(len(v) for v in fg_split.values()), sum(len(v) for v in bp_split.values())))
	# The WHOLE chain runs elevated — same as approve_release / complete_released_
	# production / the Multiple flow's complete_distribution. The Manufacture/surplus
	# Stock Entry submits drive a NESTED Project cost roll-up whose permission check
	# honours neither ignore_permissions nor the caller's role (system_session
	# docstring); running it as the PM threw "does not have doctype access ... for
	# document Project" on the FIRST attempt (6 Aug UAT). Authorization already
	# happened above (role gate + has_permission); audit fields carry the real actor.
	with wo_engine.system_session():
		return _run_completion_chain(doc.name, settings, actor=user,
		                             bp_split=bp_split, fg_split=fg_split)


@frappe.whitelist()
def get_awaiting_distributions():
	"""Single-flow runs paused at 'Awaiting Distribution', for the PM card on the
	Production Logging page. Fail-soft; PM/admin see all, others only runs they created
	(the same people complete_single_distribution lets post).
	Multiple-flow runs are EXCLUDED — they have their own distribution card."""
	filters = {"ts_variance_status": "Awaiting Distribution", "flow_type": ["!=", "Multiple"]}
	if not (_is_admin() or _is_production_manager()):
		filters["owner"] = frappe.session.user
	runs = frappe.get_all(DOCTYPE, filters=filters,
		fields=["name", "bom", "company", "work_order", "production_item", "production_item_name",
		        "actual_produced_qty", "production_uom", "owner", "modified"],
		order_by="modified desc", limit=20)
	# v2.41.2 — the dialog pre-selects the default FG warehouse (JS cannot read
	# TS Settings itself, L168); one read serves all rows
	_fg_default = api._get_settings().get("fg_warehouse")
	for r in runs:
		r["fg_warehouse"] = _last_output_warehouse(r.production_item, r.company) or _usable_warehouse(_fg_default, r.company)
		# F-1 — a submitted Manufacture SE means the split is already FINAL: the
		# dialog must warn instead of pretending a new split can apply
		r["posted_se"] = frappe.db.get_value("Stock Entry",
			{"work_order": r.work_order, "purpose": "Manufacture", "docstatus": 1},
			"name")
		r["byproducts"] = frappe.get_all("TS Production By-Product",
			filters={"parent": r.name, "parenttype": DOCTYPE},
			fields=["item_code", "item_name", "actual_qty", "uom", "target_warehouse"],
			order_by="idx", limit=0)
		r["byproducts"] = [b for b in r["byproducts"] if flt(b.actual_qty) > 0]
		for b in r["byproducts"]:
			b["target_warehouse"] = (_last_output_warehouse(b.item_code, r.company)
			                         or _usable_warehouse(b.target_warehouse, r.company))
		r["modified"] = str(r["modified"])
	return runs


def _usable_warehouse(warehouse, company):
	"""The warehouse itself if output can go into it, else None."""
	return warehouse and frappe.db.get_value(
		"Warehouse", {"name": warehouse, "company": company, "is_group": 0, "disabled": 0}, "name")


def _last_output_warehouse(item_code, company):
	"""Where this item's output went in the latest completed run that chose a warehouse."""
	row = frappe.db.sql("""
		SELECT d.warehouse FROM `tabTS Production FG Distribution` d
		JOIN `tabTS Production Entry` p ON p.name = d.parent AND d.parenttype = %(dt)s
		JOIN `tabWarehouse` w ON w.name = d.warehouse AND w.is_group = 0 AND w.disabled = 0 AND w.company = p.company
		WHERE d.item_code = %(item)s AND p.company = %(company)s AND p.ts_variance_status = 'Completed'
		ORDER BY p.posting_date DESC, p.creation DESC, d.idx LIMIT 1""",
		{"dt": DOCTYPE, "item": item_code, "company": company})
	return row[0][0] if row else None


@frappe.whitelist()
def get_similar_runs(bom, posting_date=None, exclude=None):
	"""Runs of the same BOM on the same Production Date that are already submitted: the page and
	the form show them before a new Submit, so the same production is not entered twice. Warning only."""
	frappe.has_permission(DOCTYPE, "read", throw=True)
	runs = frappe.get_list(DOCTYPE, filters={
		"bom": str(bom), "posting_date": getdate(posting_date or nowdate()), "name": ["!=", str(exclude or "")],
		"ts_variance_status": ["not in", ["Draft", "Rejected", "Cancelled"]]},
		fields=["name", "actual_produced_qty", "production_uom", "ts_variance_status", "owner"],
		order_by="creation desc", limit=5)
	for r in runs:
		r["by"] = frappe.utils.get_fullname(r.pop("owner"))
	return runs


# ─────────────────────────────────────────────────────────────────────────
#  4) COMPLETE RELEASED PRODUCTION  (idempotent recovery from 'Released')
# ─────────────────────────────────────────────────────────────────────────

@frappe.whitelist(methods=["POST"])
def complete_released_production(name):
	"""Re-run the post-release chain (Job Cards -> Manufacture SE -> close WO ->
	surplus return) from a recoverable 'Released' state. Idempotent: skips already-
	Completed Job Cards and an already-submitted Manufacture SE. State: Released ->
	Completed."""
	api._require_enabled()
	doc = frappe.get_doc(DOCTYPE, name)
	# v2.41.1 (user decision 19 Aug 2026): the configured releaser may ALSO retry a
	# stuck run; the Stores Manager keeps recovery authority on every BOM.
	_cfg = wo_engine.bom_config(doc.bom, getattr(doc, "flow_type", None) or "Single")
	# With automatic release on, the submitter released it, so the submitter may also retry.
	if not (_is_store_manager() or _can_release_cfg(_cfg)
	        or (api.auto_release_on() and doc.released_by == frappe.session.user)):
		frappe.throw(_("Only a Stores Manager can complete a released production run."),
					 exc=frappe.PermissionError)
	if not frappe.has_permission(DOCTYPE, "write", doc=doc):
		frappe.throw(
			_("You are allowed to release this BOM, but your account has no write "
			  "access to Production Entries — ask IT to add a Manufacturing or "
			  "Stores role."),
			exc=frappe.PermissionError)

	if doc.ts_variance_status != "Released":
		frappe.throw(_("Only a 'Released' entry can be completed (current status: {0}).").format(
			doc.ts_variance_status))

	settings = api._get_settings()
	actor = frappe.session.user
	with wo_engine.system_session():
		return _run_completion_chain(doc.name, settings, actor=actor)


# ─────────────────────────────────────────────────────────────────────────
#  COMPLETION CHAIN  (steps 7-10) — idempotent, never half-completes a WO
# ─────────────────────────────────────────────────────────────────────────

def _run_completion_chain(name, settings, actor=None, bp_split=None, fg_split=None):
	"""Steps 7-10: auto-complete Job Cards -> Manufacture SE -> close WO ->
	auto-return surplus -> WIP reconciliation -> flip to Completed.

	On ANY exception the entry stays 'Released' (RM in WIP, WO In Process) and the
	operator retries via complete_released_production() — RM is never re-transferred,
	Job Cards are never double-completed, the Manufacture SE is never duplicated.

	Post Distribution (23 Jul; every BOM since v2.41.2): a run flagged
	ts_byproduct_distribution pauses HERE at 'Awaiting Distribution' (recoverable,
	like 'Released') instead of posting the Manufacture SE — the PM then supplies
	the per-warehouse output split (finished good always; by-products when present)
	via complete_single_distribution(), which re-enters with bp_split/fg_split."""
	# 13 Nov — one completion at a time per run. The run is read THROUGH a row lock: a
	# second click / second user waits here, then sees the status the first one
	# COMMITTED (a plain read would still show the old snapshot) and is refused —
	# never a second Manufacture entry.
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.ts_variance_status not in ("Released", "Awaiting Distribution"):
		frappe.throw(
			_("Production {0} is now '{1}' — it was already processed. Refresh the page.").format(
				escape_html(name), escape_html(doc.ts_variance_status or "")),
			title=_("Already Processed"))
	wo_name = doc.work_order
	company = frappe.db.get_value("Work Order", wo_name, "company")

	try:
		# 7a — auto-complete Job Cards (no-op for no-ops BOMs).
		if cint(doc.bom_with_operations):
			wo_engine.auto_complete_job_cards(wo_name, free_slot=True)  # 13 Nov — never collide

		# 7b — opt-in OUTPUT distribution pause (v2.41.2: EVERY BOM — the finished
		# good is always placeable; by-products join when present). Only when no
		# split was supplied yet, the run actually HAS output to place, and no
		# Manufacture SE exists (an existing SE means a prior post crashed AFTER
		# posting — the chain must finish, never pause behind an already-posted SE).
		# The output guard is load-bearing: a 0-qty run must never pause — the
		# distribution validator requires per-row qty > 0 summing to the total,
		# which is unsatisfiable at 0 (the run would strand at Awaiting Distribution).
		_has_output = (flt(doc.actual_produced_qty) > 0
		               or any(flt(b.actual_qty) > 0 for b in (doc.byproducts or [])))
		if (bp_split is None and fg_split is None
				and cint(doc.get("ts_byproduct_distribution")) and _has_output
				and not frappe.db.exists("Stock Entry", {
					"work_order": wo_name, "purpose": "Manufacture", "docstatus": 1})):
			doc.db_set("ts_variance_status", "Awaiting Distribution", update_modified=False)
			doc.add_comment("Comment", _(
				"Paused for output distribution — the Production Manager chooses the "
				"finished good's warehouse(s) (and splits by-products, if any), then "
				"production completes."))
			try:
				if doc.owner and doc.owner not in ("Administrator", "Guest"):
					frappe.get_doc({
						"doctype": "Notification Log", "for_user": doc.owner,
						"type": "Alert", "document_type": DOCTYPE, "document_name": doc.name,
						"subject": _("Distribute output — {0} awaits your warehouse split").format(doc.name),
					}).insert(ignore_permissions=True)
			except Exception:
				frappe.clear_messages()  # notification never blocks the flow (L238/276)
			frappe.db.commit()
			return {
				"ok": True, "awaiting_distribution": True,
				"ts_variance_status": "Awaiting Distribution",
				"release_stock_entry": doc.release_stock_entry,
				"message": _("Released. Run paused at 'Awaiting Distribution' — the "
				             "Production Manager now posts the output distribution."),
			}

		# 8 — Manufacture SE (consumes WIP per BOM-scaled qty). Idempotent.
		manufacture_se = wo_engine.submit_manufacture_se(wo_name, company=company,
		                                                 bp_split=bp_split, fg_split=fg_split,
		                                                 after_se=doc.release_stock_entry,
		                                                 follow=bool(wo_engine.norm_time(doc.get("run_time"))))
		if not manufacture_se:
			manufacture_se = frappe.db.get_value(
				"Stock Entry",
				{"work_order": wo_name, "purpose": "Manufacture", "docstatus": 1},
				"name",
			)

		# 9 — close the Work Order if it didn't auto-Complete.
		wo_engine.close_work_order_if_needed(wo_name)

		# 10a — auto-return surplus WIP -> Stores (decision 4), if enabled.
		return_se = None
		if settings.get("auto_return_surplus"):
			return_se, _surplus = wo_engine.auto_return_surplus(wo_name, settings,
			                                                    after_se=manufacture_se,
			                                                    follow=bool(wo_engine.norm_time(doc.get("run_time"))))

	except Exception as e:
		# 13 Nov — undo EVERYTHING this attempt wrote before anything is saved. The
		# commit below used to save a Stock Entry that had failed halfway through
		# posting as "submitted" with only its outgoing ledger rows (material gone from
		# WIP, finished good never received), and the retry then took it for done. The
		# Stores release was committed by approve_release, so the run stays 'Released'.
		frappe.db.rollback()
		frappe.clear_messages()
		# Stay recoverable at 'Released'; surface a clear, retryable error.
		try:
			frappe.log_error(title="TS Production completion chain failed",
			                 message=f"{name} (by {actor or frappe.session.user}): {e}")
		except Exception:
			pass
		# F-1 (20 Aug audit, both testers): if the Manufacture SE SUBMITTED before
		# the failure, the checkpoint commit below makes that posting PERMANENT —
		# the run must never disown it. Record the pointer + tell the operator the
		# split is FINAL (the retry resumes with it; a new split cannot apply).
		try:
			_se = frappe.db.get_value("Stock Entry",
				{"work_order": wo_name, "purpose": "Manufacture", "docstatus": 1}, "name")
			_rows = wo_engine.se_ledger_rows(_se) if _se else (0, 0)
			if (_se and _rows[0] >= _rows[1]  # never vouch for a half-posted entry
					and not frappe.db.get_value(DOCTYPE, name, "linked_stock_entry")):
				frappe.db.set_value(DOCTYPE, name, "linked_stock_entry", _se,
				                    update_modified=False)
				doc.add_comment("Comment", _(
					"Completion failed AFTER Manufacture Stock Entry {0} was posted — "
					"its output split is FINAL; retrying completes the run with that "
					"split (a different one cannot be applied).").format(_se))
		except Exception:
			frappe.clear_messages()  # forensics never block the checkpoint (L238)
		frappe.db.commit()  # saves only the Error Log row + the note above (attempt rolled back)
		_st = frappe.db.get_value(DOCTYPE, name, "ts_variance_status") or "Released"
		frappe.throw(
			_("The production could not be completed. The raw material is already in WIP, so the "
			  "run is kept at '{0}' — fix the issue and retry ({1}). "
			  "Details:").format(_st,
			  _("re-post the output distribution") if _st == "Awaiting Distribution"
			  else _("click 'Complete Production'"))
			+ "<br><br>" + escape_html(strip_html(str(e))),  # ERPNext's <strong> tags showed as text
			title=_("Completion Failed — Retry"),
		)

	# WIP reconciliation (released vs BOM-consumed).
	consumed_val = wo_engine.manufacture_consumed_value(manufacture_se)
	released_val = flt(doc.wip_released_qty)
	recon_pct = ((released_val - consumed_val) / consumed_val * 100.0) if consumed_val else 0.0
	note = _build_recon_note(released_val, consumed_val, recon_pct, return_se, settings)

	# Control-field writes — status flips LAST (Lesson 288).
	doc.db_set("linked_stock_entry", manufacture_se, update_modified=False)
	doc.db_set("wip_consumed_qty", flt(consumed_val), update_modified=False)
	doc.db_set("wip_reconcile_variance_pct", flt(recon_pct), update_modified=False)
	if return_se:
		doc.db_set("wip_returned_stock_entry", return_se, update_modified=False)
	doc.db_set("wip_reconcile_note", note, update_modified=False)
	doc.db_set("posted_by", actor or frappe.session.user, update_modified=False)
	doc.db_set("ts_variance_status", "Completed", update_modified=False)
	doc.add_comment(
		"Comment",
		_("Completed by {0}. Manufacture SE {1}. {2}").format(
			actor or frappe.session.user, manufacture_se, note),
	)
	frappe.db.commit()
	return {
		"ok": True,
		"ts_variance_status": "Completed",
		"stock_entry": manufacture_se,
		"release_stock_entry": doc.release_stock_entry,
		"wip_returned_stock_entry": return_se,
		"message": _("Production completed. Manufacture Stock Entry {0} created.").format(manufacture_se),
	}


def _build_recon_note(released_val, consumed_val, recon_pct, return_se, settings):
	delta = flt(released_val) - flt(consumed_val)
	tol = settings.get("wip_recon_tolerance_pct")
	flag = ""
	if tol is not None and abs(flt(recon_pct)) > flt(tol):
		flag = " (exceeds the {0}% reconciliation tolerance)".format(flt(tol))
	if abs(delta) <= 1e-6:
		return _("Released material equals BOM-consumed — no WIP leftover.")
	if delta > 0:
		base = _("Over-released by {0} (released {1} / consumed {2}){3}.").format(
			flt(delta), flt(released_val), flt(consumed_val), flag)
		if return_se:
			base += " " + _("Surplus auto-returned WIP → Stores via {0}.").format(return_se)
		else:
			base += " " + _("Surplus left in WIP (auto-return off or no distinct Stores warehouse).")
		return base
	return _("Under-released by {0} (released {1} / consumed {2}){3}.").format(
		abs(flt(delta)), flt(released_val), flt(consumed_val), flag)


def _cancel_work_order_and_job_cards(wo_name):
	"""Cancel a Work Order + its auto-created Job Cards (used on reject). The WO has
	no submitted SE at this point, so it is cancellable; Job Cards cancel first."""
	try:
		for jc in frappe.get_all("Job Card", filters={"work_order": wo_name}, pluck="name"):
			try:
				jc_doc = frappe.get_doc("Job Card", jc)
				if jc_doc.docstatus == 1:
					jc_doc.flags.ignore_permissions = True
					jc_doc.cancel()
				if jc_doc.docstatus in (0, 2):
					jc_doc.flags.ignore_permissions = True
					jc_doc.delete()
			except Exception:
				frappe.clear_messages()
		wo = frappe.get_doc("Work Order", wo_name)
		if wo.docstatus == 1:
			wo.flags.ignore_permissions = True
			wo.cancel()
	except Exception:
		# Best-effort teardown — never block the rejection.
		frappe.clear_messages()
