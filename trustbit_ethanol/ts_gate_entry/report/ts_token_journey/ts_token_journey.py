"""TS Token Journey — where each material token stands, and every document behind it.

Threads view: one row per token x PO x GRN (invoices, returns and payments on the row).
Tree view: token -> gate documents -> PO -> GRN -> return / invoice -> payment.

Every read goes through report_utils (`ru`): parent documents pass `ru.visible_docs`
(read + confidentiality + user permissions) before any child row, amount or name
from them is used, and a hop the user cannot read renders blank.
"""

import json

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, format_datetime, get_datetime, getdate, today

from trustbit_ethanol.ts_gate_entry.report import report_utils as ru

VIEWS = ("Threads", "Tree")
ROW_CAP = 20000
TOKEN_CAP = 6000  # most tokens one screen run or one Excel file may cover
EXITED = ("Plant Exited", "Campus Exited", "Exited")
SETTLED_GRN = ("Closed", "Return Issued")
MI_FINAL = ("Approved", "Partially Approved", "Rejected", "Auto-Proceeded")
STEPS = ("Token", "G2 + PO", "Gross", "Quality", "Unload", "Tare", "GRN", "G2 exit", "G1 exit")
NOT_IN_ERP = "Not recorded in ERP"
NO_ACCESS = "No access"


# ---------------------------------------------------------------- filters

def clean_filters(filters):
	if isinstance(filters, str):
		try:
			filters = json.loads(filters)
		except ValueError:
			frappe.throw(_("Invalid filters"))
	if filters is None:
		filters = {}
	if not isinstance(filters, dict):
		frappe.throw(_("Filters must be a dict"))
	f = frappe._dict()
	f.view = filters.get("view") or "Threads"
	if f.view not in VIEWS:
		frappe.throw(_("Invalid view"))
	try:
		f.to_date = getdate(filters.get("to_date") or today())
		f.from_date = getdate(filters.get("from_date") or add_days(f.to_date, -6))
	except Exception:
		frappe.throw(_("Invalid date"))
	if f.from_date > f.to_date:
		frappe.throw(_("From date is after To date"))
	for k in ("older_open", "hide_closed"):
		v = filters.get(k) or 0
		if v not in (0, 1, "0", "1", True, False):
			frappe.throw(_("Invalid value for {0}").format(k))
		f[k] = cint(v)
	tok = filters.get("token") or None
	if tok is not None and not isinstance(tok, str):
		frappe.throw(_("Invalid token"))
	f.token = tok
	return f


def filters_text(f):
	parts = [_("From {0}").format(frappe.format(f.from_date, "Date")),
		_("To {0}").format(frappe.format(f.to_date, "Date")),
		_("Older open tokens: {0}").format(_("Yes") if f.older_open else _("No")),
		_("Hide closed threads: {0}").format(_("Yes") if f.hide_closed else _("No"))]
	if f.token:
		parts.append(_("Token: {0}").format(f.token))
	if f.get("left_out"):
		parts.append(_("Oldest {0} open tokens left out (file limit {1})").format(f.left_out, TOKEN_CAP))
	return " | ".join(parts)


# ---------------------------------------------------------------- loading

def _sql_by(sql, names, extra=None):
	"""Run `sql` (with %(names)s) over chunked `names`; [] when empty."""
	out = []
	for chunk in ru.chunked(set(names)):
		out += frappe.db.sql(sql, dict(extra or {}, names=chunk), as_dict=True)
	return out


def _candidate_tokens(f):
	"""Phase A: names + status + date of in-scope tokens the user can read."""
	if not ru.hop_readable("TS Token"):
		return []
	conds = ["t.entry_type = 'Material'", "IFNULL(t.stock_direction, '') != 'Stock OUT'"]
	vals = {"from": f.from_date, "to": f.to_date}
	if f.token:
		conds.append("t.name = %(tok)s")
		vals["tok"] = f.token
	elif f.older_open:
		conds.append("t.entry_date <= %(to)s")
	else:
		conds.append("t.entry_date BETWEEN %(from)s AND %(to)s")
	conds += ru.conf_match_clauses("TS Token", "t")
	return frappe.db.sql(
		"SELECT t.name, t.status, t.entry_date FROM `tabTS Token` t WHERE " + " AND ".join(conds),
		vals, as_dict=True)


def _grn_cols():
	return (", p.ts_token, p.docstatus, p.is_return, p.return_against, p.posting_date, p.posting_time,"
		" p.status, p.per_billed, p.base_net_total, p.supplier_name")


def token_open(status, live_grns):
	"""The one definition of an open token (user rule, 4 Dec 2026): open until it has
	left the plant AND every live GRN is fully invoiced (or closed / returned); a token
	that left with no live GRN is open (GRN pending after exit)."""
	if status not in EXITED:
		return True
	if not live_grns:
		return True
	return any(flt(g.per_billed) < 100 and g.status not in SETTLED_GRN for g in live_grns)


def _live(grns):
	return [g for g in grns if g.docstatus == 1 and not g.is_return]


def select_tokens(f, limit=None, trim=False):
	"""Token names in scope: the date range, plus older ones still open when asked.
	trim (weekly file): over the limit, keep the newest older open tokens and set f.left_out."""
	cands = _candidate_tokens(f)
	older = [c for c in cands if not f.token and getdate(c.entry_date) < f.from_date]
	keep = [c.name for c in cands if f.token or getdate(c.entry_date) >= f.from_date]
	if older:
		grns = {}
		for g in ru.visible_docs("Purchase Receipt", "p", [c.name for c in older], _grn_cols(),
				docstatus=(1,), key="ts_token"):
			grns.setdefault(g.ts_token, []).append(g)
		older = [c for c in older if token_open(c.status, _live(grns.get(c.name, [])))]
		room = (limit or 0) - len(keep)
		if trim and limit and room >= 0 and len(older) > room:
			older.sort(key=lambda c: (getdate(c.entry_date), c.name), reverse=True)
			f.left_out = len(older) - room
			older = older[:room]
		keep += [c.name for c in older]
	if limit and len(keep) > limit:
		frappe.throw(_("{0} tokens match (limit {1}). Please narrow the dates or untick older open tokens.")
			.format(len(keep), limit))
	return keep


def load(names):
	"""Phase B: the whole chain for `names`, in bulk. Returns {token: ctx} in date order."""
	if not names:
		return {}
	toks = ru.visible_docs("TS Token", "t", names,
		", t.status, t.entry_date, t.entry_time, t.vehicle_number, t.purpose, t.g1_entry_time,"
		" t.g2_link_time, t.g2_mat_entry_time, t.wb_gross_time, t.quality_time, t.unload_start_time,"
		" t.unload_end_time, t.wb_tare_time, t.grn_time, t.g2_mat_exit_time, t.g1_exit_time",
		docstatus=None)
	ctx = {t.name: frappe._dict(tok=t, ge=[], wb=[], qi=[], ds=[], mi=[], grn=[], ret=[], pi=[],
		pos=[], pr_items={}, pi_lines=[]) for t in toks}
	names = list(ctx)
	if not names:
		return {}
	nd = (0, 1, 2)
	for g in ru.visible_docs("TS Gate Entry", "g", names, ", g.token_number, g.docstatus,"
			" g.material_flow, g.requires_weighing, g.ts_material_type, g.purchase_order", nd, "token_number"):
		ctx[g.token_number].ge.append(g)
	ge_po = {}
	ge_live = {g.name: tk for tk, c in ctx.items() for g in c.ge if g.docstatus < 2}
	for r in _sql_by("SELECT parent, purchase_order FROM `tabTS Gate Entry PO` WHERE parent IN %(names)s"
			" AND IFNULL(purchase_order, '') != ''", ge_live):
		ge_po.setdefault(ge_live[r.parent], []).append(r.purchase_order)
	for tk, c in ctx.items():
		ge_po.setdefault(tk, []).extend(g.purchase_order for g in c.ge if g.docstatus < 2 and g.purchase_order)
	for dt, alias, attr, cols in (
			("TS Weighbridge Log", "w", "wb", ", w.status, w.gross_weight, w.tare_weight, w.net_weight,"
				" w.gross_weight_time, w.tare_weight_time, w.rst_number"),
			("TS Quality Inspection", "q", "qi", ", q.docstatus, q.grade, q.decision, q.inspection_date"),
			("TS Deduction Sheet", "d", "ds", ", d.docstatus, d.decision, d.total_deduction, d.quality_inspection"),
			("TS Material Inspection", "m", "mi", ", m.status, m.inspection_time")):
		for r in ru.visible_docs(dt, alias, names, f", {alias}.token_number" + cols, None, "token_number"):
			ctx[r.token_number][attr].append(r)

	prs = {g.name: g for g in ru.visible_docs("Purchase Receipt", "p", names, _grn_cols(), nd, "ts_token")}
	base = [p for p in prs if not prs[p].is_return]
	for g in ru.visible_docs("Purchase Receipt", "p", base, _grn_cols(), nd, "return_against"):
		prs.setdefault(g.name, g)
	tok_of_pr = {}
	for g in list(prs.values()):
		tk = g.ts_token if g.ts_token in ctx else (prs.get(g.return_against) or {}).get("ts_token")
		if tk not in ctx:
			prs.pop(g.name)
			continue
		tok_of_pr[g.name] = tk
		(ctx[tk].ret if g.is_return else ctx[tk].grn).append(g)
	items = _sql_by("SELECT parent, purchase_order, base_net_amount FROM `tabPurchase Receipt Item`"
		" WHERE parent IN %(names)s", prs)
	for it in items:
		ctx[tok_of_pr[it.parent]].pr_items.setdefault(it.parent, []).append(it)

	pi_names = {r.parent for r in _sql_by("SELECT DISTINCT parent FROM `tabPurchase Invoice Item`"
		" WHERE purchase_receipt IN %(names)s", prs)}
	pis = {}
	pi_cols = (", i.ts_token, i.docstatus, i.is_return, i.posting_date, i.base_grand_total,"
		" i.outstanding_amount, i.status, i.bill_no")
	for r in ru.visible_docs("Purchase Invoice", "i", names, pi_cols, nd, "ts_token"):
		pis[r.name] = r
	for r in ru.visible_docs("Purchase Invoice", "i", pi_names - set(pis), pi_cols, nd):
		pis[r.name] = r
	lines = _sql_by("SELECT pii.parent, pii.purchase_receipt, pii.base_net_amount,"
		" COALESCE(NULLIF(pii.purchase_order, ''), pri.purchase_order) AS purchase_order"
		" FROM `tabPurchase Invoice Item` pii LEFT JOIN `tabPurchase Receipt Item` pri ON pri.name = pii.pr_detail"
		" WHERE pii.parent IN %(names)s", pis)
	toks_of_pi = {}  # one invoice can cover the GRNs of several tokens
	for ln in lines:
		tk = tok_of_pr.get(ln.purchase_receipt) or (pis[ln.parent].ts_token if pis[ln.parent].ts_token in ctx else None)
		if tk:
			if tk not in toks_of_pi.setdefault(ln.parent, []):
				toks_of_pi[ln.parent].append(tk)
			ctx[tk].pi_lines.append(ln)
	for name, r in pis.items():
		for tk in toks_of_pi.get(name) or ([r.ts_token] if r.ts_token in ctx else []):
			ctx[tk].pi.append(r)

	po_names = set()
	for tk, c in ctx.items():
		po_names.update(ge_po.get(tk, []))
		po_names.update(it.purchase_order for lst in c.pr_items.values() for it in lst if it.purchase_order)
		po_names.update(ln.purchase_order for ln in c.pi_lines if ln.purchase_order)
	pos = {r.name: r for r in ru.visible_docs("Purchase Order", "o", po_names,
		", o.docstatus, o.transaction_date, o.status, o.base_grand_total, o.supplier_name", nd)}
	for tk, c in ctx.items():
		seen = []
		for p in ge_po.get(tk, []) + [it.purchase_order for lst in c.pr_items.values() for it in lst] + \
				[ln.purchase_order for ln in c.pi_lines]:
			if p in pos and p not in seen:
				seen.append(p)
		c.pos = [pos[p] for p in seen]

	pay = _payments(set(pis) | set(pos))
	for c in ctx.values():
		c.pay = pay
	return dict(sorted(ctx.items(), key=lambda kv: (str(kv[1].tok.entry_date), kv[0]), reverse=True))


def _payments(refs):
	"""{reference name: [rows]} of submitted Payment Entry / Journal Entry rows the user may read.
	`readable` False means the user cannot read Payment Entry (show 'No access')."""
	out = frappe._dict(readable=ru.hop_readable("Payment Entry"), by_ref={})
	if not refs:
		return out
	if out.readable:
		rows = _sql_by("SELECT r.parent, r.reference_name, r.reference_doctype, r.allocated_amount AS amount"
			" FROM `tabPayment Entry Reference` r JOIN `tabPayment Entry` p ON p.name = r.parent"
			" WHERE p.docstatus = 1 AND r.reference_name IN %(names)s", refs)
		ok = {r.name: r for r in ru.visible_docs("Payment Entry", "p", {r.parent for r in rows}, ", p.posting_date")}
		for r in rows:
			if r.parent in ok:
				out.by_ref.setdefault(r.reference_name, []).append(
					frappe._dict(name=r.parent, amount=flt(r.amount), date=ok[r.parent].posting_date, doctype="Payment Entry"))
	if ru.hop_readable("Journal Entry"):
		rows = _sql_by("SELECT a.parent, a.reference_name, a.debit - a.credit AS amount"
			" FROM `tabJournal Entry Account` a JOIN `tabJournal Entry` j ON j.name = a.parent"
			" WHERE j.docstatus = 1 AND a.reference_type IN ('Purchase Invoice', 'Purchase Order')"
			" AND a.reference_name IN %(names)s", refs)
		ok = {r.name: r for r in ru.visible_docs("Journal Entry", "j", {r.parent for r in rows}, ", j.posting_date")}
		for r in rows:
			if r.parent in ok:
				out.by_ref.setdefault(r.reference_name, []).append(
					frappe._dict(name=r.parent, amount=flt(r.amount), date=ok[r.parent].posting_date, doctype="Journal Entry"))
	return out


# ---------------------------------------------------------------- steps + sentence

def _t(v):
	return format_datetime(v, "dd-MM HH:mm") if v else ""


def _rm(c):
	return c.tok.purpose == "Raw Material" or any(g.material_flow == "Raw Material" for g in c.ge if g.docstatus < 2)


def steps(c):
	"""9 gate steps: [{label, state, time}], state in done / now / pending / na / notpressed."""
	if c.get("_steps") is None:
		c._steps = _steps(c)
	return c._steps


def _steps(c):
	t, ge = c.tok, [g for g in c.ge if g.docstatus < 2]
	ge_sub = any(g.docstatus == 1 for g in ge)
	weigh = (not ge) or _rm(c) or any(cint(g.requires_weighing) for g in ge)
	wb = c.wb[0] if c.wb else frappe._dict()
	live = _live(c.grn)
	qi = [q for q in c.qi if q.docstatus == 1]
	mi = [m for m in c.mi if m.status in MI_FINAL]
	gross = t.wb_gross_time or wb.get("gross_weight_time")
	tare = t.wb_tare_time or wb.get("tare_weight_time")
	unload = t.unload_end_time or t.unload_start_time
	exited = t.status in EXITED or t.g2_mat_exit_time
	grn_time = t.grn_time or (get_datetime(f"{live[0].posting_date} {live[0].posting_time}") if live else None)
	rows = [
		("done", t.g1_entry_time or (get_datetime(f"{t.entry_date} {t.entry_time or '00:00:00'}") if t.entry_date else None)),
		("done" if (t.g2_link_time or t.g2_mat_entry_time or ge_sub) else "pending", t.g2_link_time or t.g2_mat_entry_time),
		("na" if not weigh else ("done" if gross else "pending"), gross),
		("done" if (qi or mi) else ("na" if (ge and not _rm(c)) else "pending"),
			t.quality_time or (mi[0].inspection_time if mi else None) or (qi[0].inspection_date if qi else None)),
		("na" if not weigh else ("done" if (unload or tare) else "pending"), unload),
		("na" if not weigh else ("done" if tare else "pending"), tare),
		("done" if live else "pending", grn_time),
		("done" if exited else "pending", t.g2_mat_exit_time),
		("done" if t.g1_exit_time else ("notpressed" if exited else "pending"), t.g1_exit_time),
	]
	out, now_set = [], False
	for label, (state, when) in zip(STEPS, rows):
		if state == "pending" and not now_set:
			state, now_set = "now", True
		out.append({"label": label, "state": state,
			"time": _t(when) if when else ("not recorded" if state == "done" else "")})
	return out


def _inr(v):
	return frappe.format(flt(v), {"fieldtype": "Currency", "options": "INR"})


def where_now(c, st=None):
	"""(short label, one plain sentence, open flag) — feeds report, page and Excel."""
	if c.get("_wn") is None:
		c._wn = _where_now(c, st)
	return c._wn


def _where_now(c, st=None):
	t = c.tok
	st = st or steps(c)
	live = _live(c.grn)
	is_open = token_open(t.status, live)
	nxt = next((s["label"] for s in st if s["state"] == "now"), None)
	exited = t.status in EXITED or t.g2_mat_exit_time
	if not exited:
		ge = [g for g in c.ge if g.docstatus < 2]
		if not ge:
			days = (getdate(today()) - getdate(t.entry_date)).days
			return (_("At gate"), _("At the gate since {0} ({1} days), no Gate Entry yet.").format(
				frappe.format(t.entry_date, "Date"), days), True)
		if not any(g.docstatus == 1 for g in ge):
			return (_("At gate"), _("Gate Entry {0} is still a draft.").format(ge[0].name), True)
		gate = _("Inside the plant; next: {0}.").format(nxt) if nxt else _("Inside the plant.")
		short = _("Inside: {0}").format(nxt) if nxt else _("Inside")
	else:
		when = _t(t.g1_exit_time or t.g2_mat_exit_time)
		gate = _("Left the campus") if t.g1_exit_time else _("Left the plant")
		gate = f"{gate} {when}." if when else f"{gate}."
		short = None
	if not live:
		money, mshort = (_("Left without a GRN."), _("Left: GRN pending")) if exited else (_("No GRN yet."), None)
	else:
		open_g = [g for g in live if flt(g.per_billed) < 100 and g.status not in SETTLED_GRN]
		zero = [g for g in open_g if flt(g.per_billed) <= 0]
		sub_pi = [p for p in c.pi if p.docstatus == 1 and not p.is_return]
		if zero:
			g = zero[0]
			money = _("GRN {0} not yet invoiced ({1}).").format(g.name, _inr(g.base_net_total))
			mshort = _("Left: invoice pending")
		elif open_g:
			g = open_g[0]
			money = _("GRN {0} {1}% invoiced.").format(g.name, round(flt(g.per_billed)))
			mshort = _("Left: invoice pending")
		elif any(flt(g.per_billed) < 100 for g in live):
			g = next(g for g in live if flt(g.per_billed) < 100)  # settled by status, not by invoice
			money = _("GRN {0} is {1} ({2}% invoiced).").format(g.name, _(g.status), round(flt(g.per_billed)))
			mshort = _("Closed: GRN {0}").format(_(g.status))
		elif sub_pi and all(flt(p.outstanding_amount) <= 0 for p in sub_pi):
			money, mshort = _("Invoiced in full and paid."), _("Closed: paid")
		elif not c.pay.readable:
			money, mshort = _("Invoiced in full."), _("Closed: invoiced")
		elif any(c.pay.by_ref.get(p.name) for p in sub_pi):
			money = _("Invoiced in full; part paid, {0} outstanding.").format(
				_inr(sum(flt(p.outstanding_amount) for p in sub_pi)))
			mshort = _("Closed: invoiced")
		else:
			money, mshort = _("Invoiced in full; payment not recorded in ERP."), _("Closed: invoiced")
	return (short or mshort or _("Left"), f"{gate} {money}".strip(), is_open)


# ---------------------------------------------------------------- rows

def _supplier(c):
	for src in ([p.supplier_name for p in c.pos], [g.supplier_name for g in c.grn]):
		for s in src:
			if s:
				return s
	return ""


def _material(c):
	ge = [g for g in c.ge if g.docstatus < 2]
	return (ge[0].ts_material_type or ge[0].material_flow) if ge else (c.tok.purpose or "")


def _pay_cell(c, pi_names, po_adv=None):
	"""(payments text, paid amount) for these invoices (+ PO advances when given)."""
	refs = [n for n in pi_names] + ([po_adv] if po_adv else [])
	rows = [r for n in refs for r in c.pay.by_ref.get(n, [])]
	if rows:
		txt = ", ".join(sorted({r.name + (" (Advance)" if po_adv and r in c.pay.by_ref.get(po_adv, []) else "")
			for r in rows}))
		return txt, sum(r.amount for r in rows)
	if not pi_names:
		return "", None
	return (NOT_IN_ERP if c.pay.readable else NO_ACCESS), None


def threads(c):
	"""Thread dicts for one token: key (po, grn)."""
	pos = {p.name for p in c.pos}
	th = {}

	def get(po, grn):
		k = (po if po in pos else "", grn)
		if k not in th:
			th[k] = frappe._dict(po=k[0], grn=grn, grn_amt=None, ret=[], ret_amt=0, pi={}, pi_amt=0)
		return th[k]

	for g in sorted(c.grn, key=lambda g: (g.docstatus == 2, g.name)):
		its = c.pr_items.get(g.name, [])
		by_po = {}
		for it in its:
			key = it.purchase_order if it.purchase_order in pos else ""
			by_po[key] = by_po.get(key, 0) + flt(it.base_net_amount)
		for po, amt in (by_po or {"": flt(g.base_net_total)}).items():
			get(po, g.name).grn_amt = amt
	for r in c.ret:
		for it in c.pr_items.get(r.name, []) or [frappe._dict(purchase_order="", base_net_amount=r.base_net_total)]:
			t = get(it.purchase_order or "", r.return_against)
			if r.name not in t.ret:
				t.ret.append(r.name)
			t.ret_amt += flt(it.base_net_amount)
	pi_by = {p.name: p for p in c.pi}
	grn_names = {g.name for g in c.grn}
	for ln in c.pi_lines:
		p = pi_by.get(ln.parent)
		if not p:
			continue
		t = get(ln.purchase_order or "", ln.purchase_receipt if ln.purchase_receipt in grn_names else "")
		t.pi[p.name] = p
		if p.docstatus == 1 and not p.is_return:
			t.pi_amt += flt(ln.base_net_amount)
	for p in c.pi:
		if not any(p.name in t.pi for t in th.values()):
			get("", "").pi[p.name] = p
			if p.docstatus == 1 and not p.is_return:
				get("", "").pi_amt += flt(p.base_grand_total)
	for p in c.pos:
		if not any(k[0] == p.name for k in th):
			get(p.name, "")
	if not th:
		get("", "")
	# a bare (po, "") row is dropped when that PO already has a GRN row
	for k in [k for k in th if not k[1] and k[0] and not th[k].pi and any(x[0] == k[0] and x[1] for x in th)]:
		th.pop(k)
	return [th[k] for k in sorted(th, key=lambda k: (k[0] == "", k[0], k[1]))]


def thread_rows(ctx, hide_closed=False):
	rows = []
	pi_ok = ru.hop_readable("Purchase Invoice")
	for tk, c in ctx.items():
		st = steps(c)
		short, sentence, tok_open = where_now(c, st)
		grn_by = {g.name: g for g in c.grn}
		po_by = {p.name: p for p in c.pos}
		adv_done = set()
		for t in threads(c):
			g = grn_by.get(t.grn)
			po = po_by.get(t.po)
			cancelled = bool(g and g.docstatus == 2)
			live_pis = [p for p in t.pi.values() if p.docstatus == 1]
			adv = t.po if (t.po and t.po not in adv_done) else None
			adv_done.add(t.po)
			pay_txt, paid = _pay_cell(c, [p.name for p in live_pis], adv)
			if cancelled:
				th_open = tok_open and not _live(c.grn)  # keeps an open token whose only GRNs were cancelled
			elif c.tok.status not in EXITED:
				th_open = True
			elif not g:
				th_open = not _live(c.grn)
			else:
				th_open = g.docstatus != 1 or (flt(g.per_billed) < 100 and g.status not in SETTLED_GRN)
			if hide_closed and not th_open:
				continue
			grn_amt = flt(t.grn_amt) if (g and g.docstatus == 1) else None
			rows.append({
				"token": tk, "token_date": c.tok.entry_date, "vehicle": c.tok.vehicle_number,
				"supplier": _supplier(c), "material": _material(c), "token_status": c.tok.status,
				"where_now": short, "sentence": sentence, "open": _("Yes") if th_open else _("No"),
				"purchase_order": t.po or None, "po_date": po.transaction_date if po else None,
				"grn": t.grn or None, "grn_date": g.posting_date if g else None,
				"grn_amount": grn_amt, "billed_pct": flt(g.per_billed) if g and g.docstatus == 1 else None,
				"returns": ", ".join(t.ret), "return_amount": flt(t.ret_amt) or None,
				"invoices": ", ".join(p.name + (" (cancelled)" if p.docstatus == 2 else " (draft)" if p.docstatus == 0
					else " (return)" if p.is_return else "") for p in t.pi.values()),
				"invoice_amount": flt(t.pi_amt) if live_pis else None,
				"not_invoiced": max(0, flt(grn_amt) - flt(t.pi_amt)) if (grn_amt is not None and pi_ok) else None,
				"payments": pay_txt, "paid": paid,
				"_cancelled": cancelled, "_draft": bool(g and g.docstatus == 0), "_tok_open": tok_open,
			})
	return rows


def tree_rows(ctx, hide_closed=False):
	rows = []

	def add(indent, doctype, name, date=None, status="", amount=None, detail="", is_open="", **kw):
		rows.append(dict({"indent": indent, "doc_type": doctype, "document": name, "date": date,
			"status": status, "amount": amount, "detail": detail, "open": is_open}, **kw))

	for tk, c in ctx.items():
		short, sentence, tok_open = where_now(c)
		if hide_closed and not tok_open:
			continue
		add(0, "TS Token", tk, c.tok.entry_date, short, None,
			" | ".join(x for x in (c.tok.vehicle_number, _supplier(c), sentence) if x),
			_("Yes") if tok_open else _("No"), token=tk)
		ds_by_qi = {}
		for d in c.ds:
			ds_by_qi.setdefault(d.quality_inspection, []).append(d)
		for g in c.ge:
			add(1, "TS Gate Entry", g.name, None, _dstat(g.docstatus), None, g.material_flow or "", "", token=tk,
				_cancelled=g.docstatus == 2)
		for w in c.wb:
			add(1, "TS Weighbridge Log", w.name, None, w.status, None,
				_("Gross {0} kg, Tare {1} kg, Net {2} kg").format(flt(w.gross_weight), flt(w.tare_weight),
				flt(w.net_weight)), "", token=tk)
		for q in c.qi:
			add(1, "TS Quality Inspection", q.name, q.inspection_date, q.decision or _dstat(q.docstatus), None,
				_("Grade {0}").format(q.grade) if q.grade else "", "", token=tk, _cancelled=q.docstatus == 2)
			for d in ds_by_qi.pop(q.name, []):
				add(2, "TS Deduction Sheet", d.name, None, d.decision or _dstat(d.docstatus), d.total_deduction, "", "",
					token=tk, _cancelled=d.docstatus == 2)
		for d in [d for lst in ds_by_qi.values() for d in lst]:
			add(1, "TS Deduction Sheet", d.name, None, d.decision or _dstat(d.docstatus), d.total_deduction, "", "",
				token=tk, _cancelled=d.docstatus == 2)
		for m in c.mi:
			add(1, "TS Material Inspection", m.name, None, m.status, None, "", "", token=tk)
		grn_by = {g.name: g for g in c.grn}
		ret_by = {r.name: r for r in c.ret}
		po_by = {p.name: p for p in c.pos}
		last_po = None
		for t in threads(c):
			base = 1
			if t.po:
				base = 2
				if t.po != last_po:
					p = po_by[t.po]
					add(1, "Purchase Order", p.name, p.transaction_date, p.status, p.base_grand_total, "", "", token=tk,
						_cancelled=p.docstatus == 2)
					for r in c.pay.by_ref.get(p.name, []):
						add(2, r.doctype, r.name, r.date, _("Advance"), r.amount, "", "", token=tk)
				last_po = t.po
			g = grn_by.get(t.grn)
			if g:
				add(base, "Purchase Receipt", g.name, g.posting_date, g.status if g.docstatus == 1 else _dstat(g.docstatus),
					t.grn_amt if g.docstatus == 1 else None, _("{0}% invoiced").format(round(flt(g.per_billed))) if g.docstatus == 1 else "",
					"", token=tk, _cancelled=g.docstatus == 2)
			sub = base + (1 if g else 0)
			for rn in t.ret:
				r = ret_by.get(rn)
				add(sub, "Purchase Receipt", rn, r.posting_date if r else None, _("Return"), t.ret_amt, "", "",
					token=tk, _cancelled=bool(r and r.docstatus == 2))
			for p in t.pi.values():
				add(sub, "Purchase Invoice", p.name, p.posting_date, p.status if p.docstatus == 1 else _dstat(p.docstatus),
					p.base_grand_total if p.docstatus == 1 else None, _("Bill {0}").format(p.bill_no) if p.bill_no else "",
					"", token=tk, _cancelled=p.docstatus == 2)
				if p.docstatus != 1 or p.is_return:
					continue
				pays = c.pay.by_ref.get(p.name, [])
				for r in pays:
					add(sub + 1, r.doctype, r.name, r.date, _("Paid"), r.amount, "", "", token=tk)
				if not pays:
					add(sub + 1, "", NOT_IN_ERP if c.pay.readable else NO_ACCESS, None, "", None,
						_("Outstanding {0}").format(_inr(p.outstanding_amount)) if c.pay.readable else "", "", token=tk)
	return rows


def _dstat(ds):
	return {0: _("Draft"), 1: _("Submitted"), 2: _("Cancelled")}.get(cint(ds), "")


# ---------------------------------------------------------------- cards

def _lakh(v):
	return "₹ {0:,.2f} L".format(flt(v) / 100000.0)


def summary(ctx, hide_closed=False):
	toks = open_n = 0
	grn = inv = paid = 0.0
	seen_pay = set()
	for c in ctx.values():
		_s, _x, is_open = where_now(c)
		if hide_closed and not is_open:
			continue
		toks += 1
		open_n += 1 if is_open else 0
		for t in threads(c):
			g = next((g for g in c.grn if g.name == t.grn), None)
			if g and g.docstatus == 1:
				grn += flt(t.grn_amt)
			inv += flt(t.pi_amt)
		for ref in [p.name for p in c.pi if p.docstatus == 1] + [p.name for p in c.pos]:
			for r in c.pay.by_ref.get(ref, []):
				if (r.name, ref) not in seen_pay:
					seen_pay.add((r.name, ref))
					paid += r.amount
	pi_ok, pay_ok = ru.hop_readable("Purchase Invoice"), ru.hop_readable("Payment Entry")
	return [
		{"label": _("Tokens"), "value": toks, "datatype": "Int", "indicator": "Blue"},
		{"label": _("Still open"), "value": open_n, "datatype": "Int", "indicator": "Red"},
		{"label": _("GRN value"), "value": _lakh(grn), "datatype": "Data", "indicator": "Blue"},
		{"label": _("Invoiced"), "value": _lakh(inv) if pi_ok else NO_ACCESS, "datatype": "Data", "indicator": "Green"},
		{"label": _("Not yet invoiced"), "value": _lakh(max(0, grn - inv)) if pi_ok else NO_ACCESS,
			"datatype": "Data", "indicator": "Red"},
		{"label": _("Paid in ERP"), "value": _lakh(paid) if pay_ok else NO_ACCESS, "datatype": "Data", "indicator": "Blue"},
	]


# ---------------------------------------------------------------- report

def thread_columns():
	return [
		{"fieldname": "token", "label": _("Token"), "fieldtype": "Link", "options": "TS Token", "width": 205},
		{"fieldname": "token_date", "label": _("Date"), "fieldtype": "Date", "width": 112},
		{"fieldname": "vehicle", "label": _("Vehicle"), "fieldtype": "Data", "width": 115},
		{"fieldname": "supplier", "label": _("Supplier"), "fieldtype": "Data", "width": 170},
		{"fieldname": "material", "label": _("Material"), "fieldtype": "Data", "width": 110},
		{"fieldname": "token_status", "label": _("Token Status"), "fieldtype": "Data", "width": 120},
		{"fieldname": "where_now", "label": _("Where Now"), "fieldtype": "Data", "width": 170},
		{"fieldname": "open", "label": _("Open"), "fieldtype": "Data", "width": 75},
		{"fieldname": "purchase_order", "label": _("PO"), "fieldtype": "Link", "options": "Purchase Order", "width": 150},
		{"fieldname": "po_date", "label": _("PO Date"), "fieldtype": "Date", "width": 112},
		{"fieldname": "grn", "label": _("GRN"), "fieldtype": "Link", "options": "Purchase Receipt", "width": 150},
		{"fieldname": "grn_date", "label": _("GRN Date"), "fieldtype": "Date", "width": 112},
		{"fieldname": "grn_amount", "label": _("GRN Amount"), "fieldtype": "Currency", "options": "INR", "width": 120},
		{"fieldname": "billed_pct", "label": _("Billed %"), "fieldtype": "Percent", "width": 80},
		{"fieldname": "returns", "label": _("Return(s)"), "fieldtype": "Data", "width": 140},
		{"fieldname": "return_amount", "label": _("Return Amount"), "fieldtype": "Currency", "options": "INR", "width": 110},
		{"fieldname": "invoices", "label": _("Invoice(s)"), "fieldtype": "Data", "width": 190},
		{"fieldname": "invoice_amount", "label": _("Invoice Amount"), "fieldtype": "Currency", "options": "INR", "width": 120},
		{"fieldname": "not_invoiced", "label": _("Not Invoiced"), "fieldtype": "Currency", "options": "INR", "width": 120},
		{"fieldname": "payments", "label": _("Payment(s)"), "fieldtype": "Data", "width": 170},
		{"fieldname": "paid", "label": _("Paid"), "fieldtype": "Currency", "options": "INR", "width": 110},
	]


def tree_columns():
	return [
		{"fieldname": "document", "label": _("Document"), "fieldtype": "Dynamic Link", "options": "doc_type", "width": 260},
		{"fieldname": "doc_type", "label": _("Type"), "fieldtype": "Data", "width": 150},
		{"fieldname": "date", "label": _("Date"), "fieldtype": "Date", "width": 112},
		{"fieldname": "status", "label": _("Status"), "fieldtype": "Data", "width": 160},
		{"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "options": "INR", "width": 120},
		{"fieldname": "detail", "label": _("Detail"), "fieldtype": "Data", "width": 420},
		{"fieldname": "open", "label": _("Open"), "fieldtype": "Data", "width": 75},
	]


def execute(filters=None):
	f = clean_filters(filters)
	ctx = load(select_tokens(f, limit=TOKEN_CAP))
	if f.view == "Tree":
		cols, rows = tree_columns(), tree_rows(ctx, f.hide_closed)
	else:
		cols, rows = thread_columns(), thread_rows(ctx, f.hide_closed)
	if len(rows) > ROW_CAP:
		frappe.throw(_("{0} rows (screen limit {1}). Please narrow the dates, use the Threads view, "
			"or use Download MD Excel.").format(len(rows), ROW_CAP))
	return cols, rows, None, None, summary(ctx, f.hide_closed)


# ---------------------------------------------------------------- page

@frappe.whitelist()
def get_journey(token=None):
	"""One token for the Token Journey page (read-only). Same loader and rules as the report."""
	if not token or not isinstance(token, str) or len(token) > 140:
		frappe.throw(_("Pick a token"))
	frappe.has_permission("TS Token", "read", throw=True)
	if not frappe.get_doc("Page", "token-journey").is_permitted():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	token = frappe.db.exists("TS Token", {"name": token})  # the stored name, whatever case was typed
	if not token:
		frappe.throw(_("This token was not found."))
	frappe.has_permission("TS Token", "read", doc=token, throw=True)
	if frappe.db.get_value("TS Token", token, "entry_type") != "Material":
		return {"token": token, "message": _("This journey covers material tokens only.")}
	c = load([token]).get(token)
	if not c:
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	st = steps(c)
	short, sentence, is_open = where_now(c, st)
	t = c.tok
	exited = t.status in EXITED
	state = "closed" if not is_open else ("left" if exited else "inside")
	ge = [g for g in c.ge if g.docstatus < 2]
	wb = c.wb[0] if c.wb else None
	qi = next((q for q in c.qi if q.docstatus == 1), None)

	def doc(doctype, d, amount=None, detail=""):
		return {"doctype": doctype, "name": d.name, "docstatus": cint(d.get("docstatus", 1)),
			"status": d.get("status") or _dstat(d.get("docstatus", 1)), "amount": amount, "detail": detail}

	pays = []
	for ref in [p.name for p in c.pi] + [p.name for p in c.pos]:
		for r in c.pay.by_ref.get(ref, []):
			pays.append({"doctype": r.doctype, "name": r.name, "docstatus": 1, "status": _("Paid"),
				"amount": r.amount, "detail": _("for {0}").format(ref)})
	live_pi = [p for p in c.pi if p.docstatus == 1 and not p.is_return]
	return {
		"token": token, "short": short, "sentence": sentence, "state": state, "steps": st,
		"info": [
			[_("Vehicle"), t.vehicle_number or ""],
			[_("Supplier"), _supplier(c)],
			[_("Material"), _material(c)],
			[_("Token status"), t.status or ""],
			[_("Gate Entry"), ", ".join(g.name for g in ge)],
			[_("Weight"), _("Net {0} kg ({1})").format(flt(wb.net_weight), wb.name) if wb and wb.net_weight else ""],
			[_("Quality"), " ".join(x for x in (qi.name, _("Grade {0}").format(qi.grade) if qi.grade else "",
				qi.decision or "") if x) if qi else ""],
			[_("Deduction"), ", ".join(f"{d.name} {_inr(d.total_deduction)}" for d in c.ds if d.docstatus == 1)],
		],
		"lanes": [
			{"title": _("Orders"), "docs": [doc("Purchase Order", p, p.base_grand_total) for p in c.pos]},
			{"title": _("GRNs"), "docs": [doc("Purchase Receipt", g, g.base_net_total,
				_("{0}% invoiced").format(round(flt(g.per_billed))) if g.docstatus == 1 else "") for g in c.grn]
				+ [doc("Purchase Receipt", r, r.base_net_total, _("Return")) for r in c.ret]},
			{"title": _("Invoices"), "docs": [doc("Purchase Invoice", p, p.base_grand_total,
				_("Bill {0}").format(p.bill_no) if p.bill_no else "") for p in c.pi]},
			{"title": _("Payments"), "docs": pays,
				"empty": (NOT_IN_ERP if c.pay.readable else NO_ACCESS) if live_pi and not pays else ""},
		],
	}


# ---------------------------------------------------------------- access (after_migrate)

REPORT_READERS = ("Accounts Manager", "Accounts User")


def seed_report_access():
	"""Accounts roles may run this report, which needs read + report on TS Token.
	Upsert, only ever adds read / report: never write, never removes a row (L292)."""
	from frappe.permissions import add_permission, update_permission_property

	for role in REPORT_READERS:
		if not frappe.db.exists("Role", role):
			continue
		row = {"parent": "TS Token", "role": role, "permlevel": 0, "if_owner": 0}
		if not frappe.db.exists("Custom DocPerm", row):
			# a new row carries Custom DocPerm's default export=1, which these roles do not get
			if add_permission("TS Token", role, 0):
				update_permission_property("TS Token", role, 0, "export", 0)
		for ptype in ("read", "report"):
			if not cint(frappe.db.get_value("Custom DocPerm", row, ptype)):
				update_permission_property("TS Token", role, 0, ptype, 1)
