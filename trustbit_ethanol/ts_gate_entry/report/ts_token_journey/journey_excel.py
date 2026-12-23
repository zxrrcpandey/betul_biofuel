"""TS Token Journey -> one Excel workbook (Summary, Threads, Tree, Journey), every sheet locked.

Built as the current session user from the same loaders as the report, so the file never
holds more than that user's report shows. The sheet lock stops editing; it is not secrecy.
"""

import io
import re
import secrets
from copy import copy
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import (add_days, cint, flt, format_datetime, get_url, get_url_to_form, getdate, now_datetime,
	nowdate)
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.workbook.protection import WorkbookProtection

from trustbit_ethanol.ts_gate_entry.report.ts_token_journey import ts_token_journey as tj

REPORT = "TS Token Journey"
BUSY_KEY = "ts_token_journey_xlsx_busy"


def _fill(c):
	return PatternFill("solid", fgColor=c)


DARK, GRAY, BAND = _fill("1F2937"), _fill("F3F4F6"), _fill("F9FAFB")
OK, WAIT, BAD, NONE = _fill("DCFCE7"), _fill("FEF3C7"), _fill("FEE2E2"), _fill("E5E7EB")
OKD, WAITD = _fill("16A34A"), _fill("D97706")
WHITE_B = Font(color="FFFFFF", bold=True)
BOLD = Font(bold=True)
MUTED = Font(color="6B7280", size=9)
LINK = Font(color="2563EB", underline="single")
STRIKE = Font(color="9CA3AF", strike=True)
_thin = Side(style="thin", color="E5E7EB")
BOX = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)
HEAD_ALIGN = Alignment(vertical="center", wrap_text=True)
CENTER = Alignment(horizontal="center")
INDENT = [Alignment(indent=i * 2) for i in range(7)]
STEP_FILL = {"done": OKD, "now": WAITD, "pending": NONE, "na": NONE, "notpressed": NONE}
STEP_MARK = {"done": "OK ", "now": "NOW ", "na": "n/a ", "notpressed": "", "pending": ""}


def _inert(v):
	return "'" + v if isinstance(v, str) and v.startswith("=") else v


def _put(ws, r, c, v, font=None, fill=None, fmt=None, link=None, box=False, align=None):
	"""Write one cell. Each style combination is built once per workbook and then copied,
	because openpyxl re-indexes every style object on each assignment (slow on 5,000 tokens)."""
	cell = ws.cell(r, c, _inert(v))
	if link:
		cell.hyperlink = link
		font = font or LINK
	key = (font, fill, fmt, box, align)
	if key == (None, None, None, False, None):
		return cell
	cache = ws.parent._ts_styles
	if key in cache:
		cell._style = copy(cache[key])
		return cell
	if font:
		cell.font = font
	if fill:
		cell.fill = fill
	if fmt:
		cell.number_format = fmt
	if box:
		cell.border = BOX
	if align:
		cell.alignment = align
	cache[key] = copy(cell._style)
	return cell


def _url(doctype, name):
	# outside a web request get_url adds the default https port; drop it for a clean link
	if not (doctype and name):
		return None
	if doctype == "TS Token":  # a token opens its Journey page
		return get_url(f"/app/token-journey/{quote(name)}").replace(":443/", "/", 1)
	return get_url_to_form(doctype, name).replace(":443/", "/", 1)


def _header(ws, row, labels):
	for i, h in enumerate(labels, 1):
		_put(ws, row, i, h, WHITE_B, DARK, align=HEAD_ALIGN)
	ws.row_dimensions[row].height = 30


def _widths(ws, widths):
	for i, w in enumerate(widths, 1):
		ws.column_dimensions[get_column_letter(i)].width = w


def _summary(ws, f, cards, ctx):
	_put(ws, 1, 1, _("Token Journey"), Font(bold=True, size=16))
	_put(ws, 2, 1, _("Built {0} for {1}").format(format_datetime(now_datetime(), "dd-MM-yyyy HH:mm"),
		frappe.utils.get_fullname(frappe.session.user)), MUTED)
	_put(ws, 3, 1, _("Filters used: {0}").format(tj.filters_text(f)), MUTED)
	for i, card in enumerate(cards):
		col = 1 + i * 2
		_put(ws, 5, col, card["value"], Font(bold=True, size=16), GRAY)
		_put(ws, 6, col, card["label"], MUTED, GRAY)
		ws.cell(5, col + 1).fill = GRAY
		ws.cell(6, col + 1).fill = GRAY
	_put(ws, 8, 1, _("Needs attention (open tokens, oldest first)"), Font(bold=True, size=12))
	_header(ws, 9, [_("Token"), _("Date"), _("Vehicle"), _("Supplier"), _("Where now"), _("What is happening")])
	r = 10
	for tk, c in sorted(ctx.items(), key=lambda kv: (str(kv[1].tok.entry_date), kv[0])):
		short, sentence, is_open = tj.where_now(c)
		if not is_open:
			continue
		_put(ws, r, 1, tk, link=_url("TS Token", tk), box=True)
		_put(ws, r, 2, c.tok.entry_date, fmt="DD-MM-YYYY", box=True)
		_put(ws, r, 3, c.tok.vehicle_number, box=True)
		_put(ws, r, 4, tj._supplier(c), box=True)
		_put(ws, r, 5, short, fill=WAIT, box=True)
		_put(ws, r, 6, sentence, box=True)
		r += 1
	_put(ws, r + 1, 1, _("Grey and struck through = cancelled. 'Not recorded in ERP' = no payment entry against "
		"the invoice in the ERP (payments are kept outside the ERP). Sheets are locked; only Threads can be filtered."),
		MUTED)
	_widths(ws, [16, 12, 14, 26, 22, 90, 10, 10, 10, 10, 10, 10])


def _threads(ws, rows):
	cols = tj.thread_columns()
	_header(ws, 1, [c["label"] for c in cols])
	links = {"token": "TS Token", "purchase_order": "Purchase Order", "grn": "Purchase Receipt"}
	band, prev = False, None
	for r, row in enumerate(rows, 2):
		if prev is not None and row["token"] != prev:
			band = not band
		prev = row["token"]
		for i, c in enumerate(cols, 1):
			fn, v = c["fieldname"], row.get(c["fieldname"])
			fmt = "#,##,##0.00" if c["fieldtype"] == "Currency" else ("DD-MM-YYYY" if c["fieldtype"] == "Date" else None)
			font, fill = None, BAND if band else None
			if fn == "grn" and row.get("_cancelled"):
				font = STRIKE
			if fn == "open":
				fill = WAIT if row["open"] == _("Yes") else OK
			if fn == "payments" and v in (tj.NOT_IN_ERP, tj.NO_ACCESS):
				font = MUTED
			_put(ws, r, i, v, font=font, fill=fill, fmt=fmt, box=True,
				link=_url(links.get(fn), v) if (fn in links and not row.get("_cancelled")) else None)
	ws.freeze_panes = "B2"
	if rows:
		ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows) + 1}"
	_widths(ws, [max(10, c["width"] // 7) for c in cols])


def _tree(ws, rows):
	cols = tj.tree_columns()
	_header(ws, 1, [c["label"] for c in cols])
	for r, row in enumerate(rows, 2):
		top = row["indent"] == 0
		for i, c in enumerate(cols, 1):
			fn, v = c["fieldname"], row.get(c["fieldname"])
			fmt = "#,##,##0.00" if c["fieldtype"] == "Currency" else ("DD-MM-YYYY" if c["fieldtype"] == "Date" else None)
			font, align = (WHITE_B if top else None), None
			if fn == "document" and not top:
				align = INDENT[min(row["indent"], 6)]
				font = STRIKE if row.get("_cancelled") else (MUTED if not row["doc_type"] else None)
			_put(ws, r, i, v, font=font, fill=DARK if top else None, fmt=fmt, box=True, align=align,
				link=_url(row["doc_type"], v) if (fn == "document" and not row.get("_cancelled")) else None)
	ws.freeze_panes = "A2"
	_widths(ws, [40, 20, 12, 20, 14, 70, 8])


def _journey(ws, ctx):
	_put(ws, 1, 1, _("Token Journey: one block per open token (oldest first)"), Font(bold=True, size=14))
	_widths(ws, [16, 22, 16, 22, 16, 22, 16, 22, 14])
	r = 3
	for tk, c in sorted(ctx.items(), key=lambda kv: (str(kv[1].tok.entry_date), kv[0])):
		st = tj.steps(c)
		short, sentence, is_open = tj.where_now(c, st)
		if not is_open:
			continue
		head = "   ".join(x for x in (tk, c.tok.vehicle_number or "", tj._supplier(c), tj._material(c),
			c.tok.status or "") if x)
		_put(ws, r, 1, head, WHITE_B, DARK, link=_url("TS Token", tk))
		for col in range(2, 10):
			ws.cell(r, col).fill = DARK
		_put(ws, r + 1, 1, _("Where is it now? {0}").format(sentence), fill=WAIT)
		for col in range(2, 10):
			ws.cell(r + 1, col).fill = WAIT
		for i, s in enumerate(st, 1):
			_put(ws, r + 2, i, STEP_MARK[s["state"]] + s["label"], fill=STEP_FILL[s["state"]], box=True,
				font=WHITE_B if s["state"] in ("done", "now") else MUTED, align=CENTER)
			_put(ws, r + 3, i, s["time"] or ("-" if s["state"] != "notpressed" else _("not pressed")),
				box=True, align=CENTER)
		lanes = [(_("Orders"), [("Purchase Order", p.name, p.docstatus, tj._inr(p.base_grand_total)) for p in c.pos]),
			(_("GRNs"), [("Purchase Receipt", g.name, g.docstatus, tj._inr(g.base_net_total)) for g in c.grn]
				+ [("Purchase Receipt", g.name, g.docstatus, _("Return")) for g in c.ret]),
			(_("Invoices"), [("Purchase Invoice", p.name, p.docstatus, tj._inr(p.base_grand_total)) for p in c.pi]),
			(_("Payments"), [(x.doctype, x.name, 1, tj._inr(x.amount)) for ref in [p.name for p in c.pi] + [p.name for p in c.pos]
				for x in c.pay.by_ref.get(ref, [])])]
		for j, (title, docs) in enumerate(lanes):
			col = 1 + j * 2
			_put(ws, r + 4, col, f"{title} ({len([d for d in docs if d[2] == 1])})", BOLD, GRAY)
			ws.cell(r + 4, col + 1).fill = GRAY
			if not docs and j == 3 and c.pi:
				docs = [(None, tj.NOT_IN_ERP if c.pay.readable else tj.NO_ACCESS, 9, "")]
			for k, (dt, name, ds, amt) in enumerate(docs, 1):
				font = STRIKE if ds == 2 else (MUTED if ds == 9 else None)
				_put(ws, r + 4 + k, col, name, font=font, link=_url(dt, name) if ds != 2 else None, box=True)
				label = amt if ds == 1 else (_("Cancelled") if ds == 2 else _("Draft") if ds == 0 else "")
				_put(ws, r + 4 + k, col + 1, label, fill=OK if ds == 1 else NONE, box=True)
		r += 5 + max([len(d) for _t, d in lanes] + [1]) + 1


def _lock(wb):
	pw = secrets.token_urlsafe(18)
	for ws in wb.worksheets:
		ws.protection.sheet = True
		ws.protection.password = pw
		ws.protection.autoFilter = False  # False = allowed: the filter buttons keep working
		ws.protection.sort = True
	wb.security = WorkbookProtection(workbookPassword=pw, lockStructure=True)


def build_workbook(filters, trim=False):
	"""(xlsx bytes, file name) for the current session user."""
	f = tj.clean_filters(filters)
	ctx = tj.load(tj.select_tokens(f, limit=tj.TOKEN_CAP, trim=trim))
	wb = Workbook()
	wb._ts_styles = {}
	_summary(wb.active, f, tj.summary(ctx, f.hide_closed), ctx)
	wb.active.title = "Summary"
	_threads(wb.create_sheet("Threads"), tj.thread_rows(ctx, f.hide_closed))
	_tree(wb.create_sheet("Tree"), tj.tree_rows(ctx, f.hide_closed))
	_journey(wb.create_sheet("Journey"), ctx)
	for ws in wb.worksheets:
		for row in ws.iter_rows():
			for c in row:
				if c.data_type == "f":
					c.value = "'" + str(c.value)
	_lock(wb)
	out = io.BytesIO()
	wb.save(out)
	return out.getvalue(), f"Token_Journey_{f.from_date}_to_{f.to_date}.xlsx"


def check_access():
	"""The same checks frappe.desk.query_report.run makes."""
	report = frappe.get_doc("Report", REPORT)
	if report.disabled:
		frappe.throw(_("Report {0} is disabled").format(REPORT))
	if not report.is_permitted():
		frappe.throw(_("You don't have access to Report: {0}").format(REPORT), frappe.PermissionError)
	frappe.has_permission(report.ref_doctype, "report", throw=True)


@frappe.whitelist(methods=["POST"])
def download(filters=None):
	check_access()
	cache = frappe.cache()
	key = cache.make_key(BUSY_KEY)
	if not cache.set(key, 1, nx=True, ex=300):
		frappe.throw(_("Another Token Journey Excel is being built. Please try again in a minute."))
	try:
		content, name = build_workbook(filters)
	finally:
		cache.delete(key)
	frappe.local.response.filename = name
	frappe.local.response.filecontent = content
	frappe.local.response.type = "download"


WEEKLY_EVENT = "token_journey_weekly"
WEEKLY_PREFIX = "Token_Journey_Weekly_"
KEEP_DAYS = 28
WEEKLY_NAME = re.compile(r"Token_Journey_Weekly_(\d{4}-\d{2}-\d{2})(_[0-9a-f]{10})?([0-9a-f]{6})?\.xlsx")


def _weekly_files(recipient, **more):
	"""This user's own weekly files: private, unattached, and named exactly as this job names them."""
	rows = frappe.get_all("File", filters=dict({"owner": recipient, "is_private": 1,
		"attached_to_doctype": ["is", "not set"], "file_name": ["like", WEEKLY_PREFIX + "%"]}, **more),
		fields=["name", "file_name"])
	return [(r.name, m.group(1)) for r in rows for m in [WEEKLY_NAME.fullmatch(r.file_name or "")] if m]


def last_week(today=None):
	"""(Saturday, Friday) of the last finished Saturday-to-Friday week."""
	today = getdate(today or nowdate())
	to = add_days(today, -((today.weekday() - 4) % 7 or 7))
	return add_days(to, -6), to


def saturday_files():
	"""Saturday 09:00 cron (hooks.py). Does nothing unless site_config ts_token_journey_weekly = 1.
	Queues one long job per recipient, so each file is built in its own job as that recipient."""
	if not cint(frappe.conf.get("ts_token_journey_weekly")):
		return
	from trustbit_ethanol.ts_gate_entry.ts_notification_routing import audience

	week_from, week_to = last_week()
	for user in audience(WEEKLY_EVENT):
		frappe.enqueue(
			"trustbit_ethanol.ts_gate_entry.report.ts_token_journey.journey_excel.build_for_recipient",
			queue="long", timeout=1800, job_id=f"ts_token_journey::{user}::{week_to}", deduplicate=True,
			recipient=user, week_from=str(week_from), week_to=str(week_to))


def build_for_recipient(recipient, week_from, week_to):
	"""Build one weekly file as `recipient`; the private File belongs to them alone."""
	if not frappe.db.get_value("User", {"name": recipient, "enabled": 1}, "name"):
		return
	fname = f"{WEEKLY_PREFIX}{week_to}_{frappe.generate_hash(length=10)}.xlsx"
	if any(week == str(week_to) for _n, week in _weekly_files(recipient)):
		return
	try:
		frappe.set_user(recipient)
		check_access()
		content, _name = build_workbook({"from_date": week_from, "to_date": week_to,
			"older_open": 1, "hide_closed": 0}, trim=True)
		f = frappe.get_doc({"doctype": "File", "file_name": fname, "is_private": 1, "content": content})
		f.insert(ignore_permissions=True)
	except Exception:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.log_error(title=f"Token Journey weekly: {recipient}", message=frappe.get_traceback()[:4000])
		frappe.clear_messages()
		return
	finally:
		frappe.set_user("Administrator")
	frappe.db.commit()
	for old, _week in _weekly_files(recipient, creation=["<", add_days(now_datetime(), -KEEP_DAYS)]):
		try:
			frappe.delete_doc("File", old, ignore_permissions=True)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Token Journey weekly cleanup: {recipient}", message=frappe.get_traceback()[:2000])
			frappe.clear_messages()
	subject = _("Token Journey Excel for {0} to {1} is ready").format(week_from, week_to)
	try:
		frappe.get_doc({"doctype": "Notification Log", "for_user": recipient, "type": "Alert",
			"document_type": "File", "document_name": f.name, "subject": subject}).insert(ignore_permissions=True)
		if cint(frappe.conf.get("ts_token_journey_email")):
			email = frappe.db.get_value("User", recipient, "email")
			if email:
				link = get_url_to_form("File", f.name)
				frappe.sendmail(recipients=[email], subject=subject,
					message=_("Open the file in the ERP (login needed): {0}").format(
						f'<a href="{link}">{frappe.utils.escape_html(fname)}</a>'))
	except Exception:
		frappe.log_error(title=f"Token Journey weekly notice: {recipient}", message=frappe.get_traceback()[:4000])
		frappe.clear_messages()
	frappe.db.commit()
