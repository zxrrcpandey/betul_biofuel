"""TS Token Journey report + Excel: open rule, filters, access, document visibility, locked workbook.
Demo only; nothing is written (every check is read-only, then rolled back); prints PASS / FAIL lines.
Usage: cd sites && env FRAPPE_SITE=<site> ../env/bin/python <this file>. Exit 0 = all passed."""

import io
import os
import sys

import frappe

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
RESULTS = []


def check(name, ok):
	RESULTS.append(bool(ok))
	print(("PASS " if ok else "FAIL ") + name)


def raises(fn, exc=Exception):
	try:
		fn()
	except exc:
		frappe.clear_messages()
		return True
	except Exception:
		frappe.clear_messages()
		return False
	return False


def holder(role, narrow=True):
	users = frappe.db.sql("""SELECT hr.parent FROM `tabHas Role` hr JOIN tabUser u ON u.name = hr.parent
		WHERE hr.role = %s AND hr.parenttype = 'User' AND u.enabled = 1
		AND u.name NOT IN ('Administrator', 'Guest')""", role, pluck=True)
	if narrow:
		users = [u for u in users if "System Manager" not in frappe.get_roles(u)] or users
	return users[0] if users else None


def main():
	from frappe.desk.query_report import run
	from openpyxl import load_workbook

	from trustbit_ethanol.ts_gate_entry.report import report_utils as ru
	from trustbit_ethanol.ts_gate_entry.report.ts_token_journey import journey_excel as je
	from trustbit_ethanol.ts_gate_entry.report.ts_token_journey import ts_token_journey as tj

	D = frappe._dict
	# --- A. open rule (pure)
	g = lambda per, st="To Bill": D(per_billed=per, status=st, docstatus=1, is_return=0)
	check("open: still inside", tj.token_open("Tare Weighed", [g(100)]))
	check("open: left, no GRN", tj.token_open("Plant Exited", []))
	check("open: left, GRN 0% billed", tj.token_open("Campus Exited", [g(0)]))
	check("open: left, GRN part billed", tj.token_open("Plant Exited", [g(40)]))
	check("closed: left, GRN fully billed", not tj.token_open("Plant Exited", [g(100)]))
	check("closed: left, GRN closed", not tj.token_open("Plant Exited", [g(0, "Closed")]))
	check("closed: left, GRN return issued", not tj.token_open("Campus Exited", [g(10, "Return Issued")]))
	check("open: Token Generated", tj.token_open("Token Generated", []))

	# --- B. filters
	check("filters: bad view refused", raises(lambda: tj.clean_filters({"view": "x"})))
	check("filters: from after to refused", raises(lambda: tj.clean_filters({"from_date": "2026-12-05", "to_date": "2026-12-01"})))
	check("filters: list refused", raises(lambda: tj.clean_filters([1])))
	check("filters: token as dict refused", raises(lambda: tj.clean_filters({"token": {"name": "x"}})))
	check("filters: bad check value refused", raises(lambda: tj.clean_filters({"older_open": "yes"})))
	check("filters: JSON text accepted", tj.clean_filters('{"view": "Tree"}').view == "Tree")
	check("visible_docs: unknown key refused", raises(lambda: ru.visible_docs("Purchase Order", "o", ["x"], key="name or 1")))
	pos = frappe.get_all("Purchase Order", filters={"docstatus": 1}, pluck="name", limit=20)
	check("visible_docs: default key unchanged", sorted(r.name for r in ru.visible_docs("Purchase Order", "o", pos)) == sorted(pos))

	# --- C. download is POST only
	check("download: POST only", frappe.allowed_http_methods_for_whitelisted_func.get(je.download) == ["POST"])

	# --- D. access + visibility through the real report runner
	F = {"view": "Tree", "from_date": "2026-01-01", "to_date": str(frappe.utils.today()), "older_open": 1}
	md, stores, g1 = holder("MD"), holder("Stores User"), holder("G1 Security")
	for user, label in ((md, "MD"), (stores, "Stores User")):
		if not user:
			check(f"{label}: a holder exists on this site", False)
			continue
		frappe.set_user(user)
		rows = run("TS Token Journey", filters=F)["result"]
		hidden = [r for r in rows if r.get("doc_type") in ("Purchase Order", "Purchase Receipt", "Purchase Invoice")
			and not frappe.has_permission(r["doc_type"], "read", doc=r["document"])]
		check(f"{label}: report runs", len(rows) > 0)
		check(f"{label}: no PO/GRN/invoice shown that the user cannot open", not hidden)
		thr = run("TS Token Journey", filters=dict(F, view="Threads"))["result"]
		check(f"{label}: Threads and Tree cover the same tokens",
			{r["token"] for r in thr} == {r["document"] for r in rows if r["indent"] == 0})
		if not ru.hop_readable("Purchase Invoice"):
			cards = {c["label"]: c["value"] for c in run("TS Token Journey", filters=F)["report_summary"]}
			check(f"{label}: invoice cards say No access", cards.get("Invoiced") == tj.NO_ACCESS)
		frappe.set_user("Administrator")
	rep_roles = set(frappe.get_all("Has Role", {"parent": "TS Token Journey", "parenttype": "Report"}, pluck="role"))
	g1 = next((u for u in frappe.get_all("Has Role", {"role": "G1 Security", "parenttype": "User"}, pluck="parent")
		if u not in ("Administrator", "Guest") and frappe.db.get_value("User", u, "enabled")
		and not rep_roles & set(frappe.get_roles(u))), None)
	check("a G1 user without any report role exists on this site", bool(g1))
	if g1:
		frappe.set_user(g1)
		check("G1 Security: report refused", raises(lambda: run("TS Token Journey", filters=F), frappe.PermissionError))
		check("G1 Security: Excel refused", raises(je.check_access, frappe.PermissionError))
		frappe.set_user("Administrator")

	# --- E. workbook read back (as MD), with a planted formula-looking supplier
	frappe.set_user(md)
	orig = tj._supplier
	tj._supplier = lambda c: '=HYPERLINK("http://x","y")'
	try:
		content, name = je.build_workbook(dict(F, from_date=str(frappe.utils.add_days(frappe.utils.today(), -60))))
	finally:
		tj._supplier = orig
	frappe.set_user("Administrator")
	wb = load_workbook(io.BytesIO(content))
	check("xlsx: four sheets in order", wb.sheetnames == ["Summary", "Threads", "Tree", "Journey"])
	check("xlsx: structure locked", bool(wb.security and wb.security.lockStructure))
	check("xlsx: every sheet locked", all(ws.protection.sheet for ws in wb))
	check("xlsx: Threads filter allowed", wb["Threads"].protection.autoFilter is False and bool(wb["Threads"].auto_filter.ref))
	check("xlsx: no formula cells", not any(c.data_type == "f" for ws in wb for row in ws.iter_rows() for c in row))
	check("xlsx: planted formula kept as text",
		any(str(c.value).startswith("'=HYPERLINK") for row in wb["Threads"].iter_rows() for c in row))
	check("xlsx: filters on Summary row 3", str(wb["Summary"]["A3"].value).startswith("Filters used:"))
	check("xlsx: no hidden or grouped rows", not any(d.hidden or d.outlineLevel for ws in wb for d in ws.row_dimensions.values()))
	links = [c.hyperlink.target for ws in wb for row in ws.iter_rows() for c in row if c.hyperlink]
	check("xlsx: links are full site addresses", links and all(x.startswith("http") and "/app/" in x for x in links))
	content2, _n = je.build_workbook(dict(F, from_date=str(frappe.utils.add_days(frappe.utils.today(), -7))))
	wb2 = load_workbook(io.BytesIO(content2))
	check("xlsx: each file has its own password", wb["Threads"].protection.password != wb2["Threads"].protection.password)

	# --- F. Journey page method
	tok = frappe.db.get_value("TS Token", {"entry_type": "Material", "status": ["in", ["Plant Exited", "Campus Exited"]]},
		"name", order_by="entry_date desc")
	check("page: bad token refused", raises(lambda: tj.get_journey({"name": tok})))
	check("page: missing token refused", raises(lambda: tj.get_journey("NO-SUCH-TOKEN")))
	bad = "<img src=x onerror=alert(1)>"
	try:
		tj.get_journey(bad)
		echoed = None
	except Exception as e:
		echoed = bad in str(e) or any(bad in str(m) for m in (frappe.local.message_log or []))
		frappe.clear_messages()
	check("page: not-found message does not repeat the input", echoed is False)
	rep = frappe.get_doc("Report", "TS Token Journey")
	rep.disabled = 1  # in memory only; check_access reads the report through get_doc
	orig_get_doc = frappe.get_doc
	frappe.get_doc = lambda *a, **k: rep if a[:2] == ("Report", "TS Token Journey") else orig_get_doc(*a, **k)
	try:
		check("Excel: disabled report refused", raises(je.check_access))
	finally:
		frappe.get_doc = orig_get_doc
	if tok:
		check("page: token typed in lower case opens", tj.get_journey(tok.lower()).get("token") == tok)
	only_ge = D(pos=[], grn=[], ge=[D(docstatus=1, supplier_name="FROM GATE ENTRY")])
	check("supplier never read from the Gate Entry copy", tj._supplier(only_ge) == "")
	check("screen and Excel share one token cap", tj.TOKEN_CAP == 6000 and not hasattr(je, "MAX_TOKENS"))
	for user, label in ((md, "MD"), (stores, "Stores User")):
		if not (user and tok):
			continue
		frappe.set_user(user)
		d = tj.get_journey(tok)
		check(f"page {label}: 9 steps", len(d["steps"]) == 9)
		check(f"page {label}: sentence and state", bool(d["sentence"]) and d["state"] in ("closed", "inside", "left"))
		docs = [x for lane in d["lanes"] for x in lane["docs"]
			if x["doctype"] in ("Purchase Order", "Purchase Receipt", "Purchase Invoice")]
		check(f"page {label}: only documents the user can open",
			all(frappe.has_permission(x["doctype"], "read", doc=x["name"]) for x in docs))
		check(f"page {label}: same sentence as the report",
			d["sentence"] == tj.where_now(tj.load([tok])[tok])[1])
		frappe.set_user("Administrator")
	nolook = frappe.db.sql("""SELECT u.name FROM tabUser u WHERE u.enabled = 1 AND u.user_type = 'System User'
		AND u.name NOT IN ('Administrator', 'Guest') LIMIT 200""", pluck=True)
	nolook = next((u for u in nolook if not frappe.has_permission("TS Token", "read", user=u)), None)
	if nolook and tok:
		frappe.set_user(nolook)
		check("page: user without token read refused", raises(lambda: tj.get_journey(tok), frappe.PermissionError))
		frappe.set_user("Administrator")
	# --- Accounts access seeder (upsert, read + report only)
	before = frappe.db.count("Custom DocPerm", {"parent": "TS Token"})
	tj.seed_report_access()
	tj.seed_report_access()
	check("access seeder is idempotent", frappe.db.count("Custom DocPerm", {"parent": "TS Token"}) <= before + 2)
	for role in tj.REPORT_READERS:
		if not frappe.db.exists("Role", role):
			continue
		p = frappe.db.get_value("Custom DocPerm", {"parent": "TS Token", "role": role, "permlevel": 0, "if_owner": 0},
			["read", "report", "write", "create", "delete", "submit", "cancel"], as_dict=True) or {}
		check(f"{role}: read + report on TS Token",
			p.get("read") == 1 and p.get("report") == 1)
		u = holder(role)
		if u and set(frappe.get_roles(u)) & {role}:
			frappe.set_user(u)
			check(f"{role}: report runs", bool(run("TS Token Journey", filters=dict(F, view="Threads"))["result"] is not None))
			frappe.set_user("Administrator")

	# --- F2. rules over every material token on this site
	allc = tj.load(frappe.get_all("TS Token", filters={"entry_type": "Material"}, pluck="name"))
	opened = {tk for tk, c in allc.items() if tj.where_now(c)[2]}
	check("hide closed keeps every open token (Threads)", {r["token"] for r in tj.thread_rows(allc, True)} == opened)
	check("never 'Invoiced in full' while a GRN is under 100% invoiced",
		not [tk for tk, c in allc.items() if "Invoiced in full" in tj.where_now(c)[1]
			and any(frappe.utils.flt(g.per_billed) < 100 for g in tj._live(c.grn))])
	check("every invoice line shown on a token has its invoice on that token",
		all(ln.parent in {p.name for p in c.pi} for c in allc.values() for ln in c.pi_lines))
	page_roles = set(frappe.get_all("Has Role", {"parent": "token-journey", "parenttype": "Page"}, pluck="role"))
	gate = next((u for r in ("G1 Security", "Weighbridge Operator", "G2 Gate Operator") for u in
		frappe.get_all("Has Role", {"role": r, "parenttype": "User"}, pluck="parent")
		if u not in ("Administrator", "Guest") and frappe.db.get_value("User", u, "enabled")
		and not page_roles & set(frappe.get_roles(u)) and frappe.has_permission("TS Token", "read", user=u)), None)
	check("a token reader without the page exists on this site", bool(gate))
	if gate and tok:
		frappe.set_user(gate)
		check("page method refused to a role without the page", raises(lambda: tj.get_journey(tok), frappe.PermissionError))
		frappe.set_user("Administrator")

	# --- G. Saturday job (writes are kept inside this run: commit is held, files removed, then rollback)
	from trustbit_ethanol.ts_gate_entry import ts_notification_routing as nr
	check("week: Saturday run = last Sat..yesterday", tuple(map(str, je.last_week("2026-12-05"))) == ("2026-11-28", "2026-12-04"))
	check("week: Friday run = the week before", tuple(map(str, je.last_week("2026-12-04"))) == ("2026-11-21", "2026-11-27"))
	check("week: Monday run = last full week", tuple(map(str, je.last_week("2026-12-07"))) == ("2026-11-28", "2026-12-04"))
	check("weekly name: the job's own names match",
		all(je.WEEKLY_NAME.fullmatch(n) for n in ("Token_Journey_Weekly_2026-11-27.xlsx",
			"Token_Journey_Weekly_2026-11-27_0123456789.xlsx", "Token_Journey_Weekly_2026-11-27_0123456789abcdef.xlsx")))
	check("weekly name: look-alike files never match",
		not any(je.WEEKLY_NAME.fullmatch(n) for n in ("Token Journey Weekly notes.pdf",
			"Token_Journey_Weekly_2026-11-27 (1).xlsx", "Token_Journey_Weekly_x.xlsx")))
	who = nr.audience(je.WEEKLY_EVENT)
	check("recipients: MD holders by default", who and all("MD" in frappe.get_roles(u) for u in who))
	queued = []
	orig_enqueue, orig_conf = frappe.enqueue, frappe.conf.get("ts_token_journey_weekly")
	frappe.enqueue = lambda *a, **k: queued.append(k)
	try:
		frappe.conf.ts_token_journey_weekly = 0
		je.saturday_files()
		check("job: switch off = nothing queued", not queued)
		frappe.conf.ts_token_journey_weekly = 1
		je.saturday_files()
		check("job: one long job per recipient", len(queued) == len(who) and all(k["queue"] == "long" for k in queued))
	finally:
		frappe.enqueue = orig_enqueue
		frappe.conf.ts_token_journey_weekly = orig_conf
	orig_commit = frappe.db.commit
	frappe.db.commit = lambda *a, **k: None
	made = []
	try:
		orig_build = je.build_workbook
		je.build_workbook = lambda f, trim=False: 1 / 0
		try:
			je.build_for_recipient(stores or md, "2020-01-04", "2020-01-10")
		finally:
			je.build_workbook = orig_build
		check("job: a failed build restores Administrator and logs it", frappe.session.user == "Administrator"
			and frappe.db.exists("Error Log", {"method": ["like", "Token Journey weekly:%"]}))
		wf, wt = je.last_week("2025-01-11")  # a past week no real run uses; only it is cleaned up below
		je.build_for_recipient(md, str(wf), str(wt))
		fname = f"{je.WEEKLY_PREFIX}{wt}.xlsx"
		like = {"file_name": ["like", f"{je.WEEKLY_PREFIX}{wt}%"], "owner": md}
		made = frappe.get_all("File", filters=like, fields=["name", "is_private", "file_name"])
		fname = made[0].file_name if made else fname
		check("job: file made, owned by the recipient, private", len(made) == 1 and made[0].is_private == 1)
		check("job: back to Administrator after the build", frappe.session.user == "Administrator")
		check("job: bell for the recipient", bool(made) and frappe.db.exists("Notification Log",
			{"for_user": md, "document_type": "File", "document_name": made[0].name}))
		check("job: email switch off = our mail not sent",
			not frappe.db.exists("Email Queue", {"message": ["like", f"%{fname}%"]}))
		je.build_for_recipient(md, str(wf), str(wt))
		check("job: second run makes no second file", frappe.db.count("File", like) == 1)
		other = stores if stores and stores != md else None
		if made and other:
			frappe.set_user(other)
			check("job: another user cannot open the file", not frappe.has_permission("File", "read", doc=made[0].name))
			frappe.set_user("Administrator")
		sm = next((u for u in frappe.get_all("Has Role", {"role": "System Manager", "parenttype": "User"}, pluck="parent")
			if u not in ("Administrator", md) and frappe.db.get_value("User", u, "enabled")), None)
		if made and sm:
			frappe.set_user(sm)
			check("job: a System Manager cannot open the file", not frappe.has_permission("File", "read", doc=made[0].name))
			frappe.set_user("Administrator")
		check("job: a disabled user gets nothing", je.build_for_recipient("no-such-user@example.invalid", str(wf), str(wt)) is None)
		check("job: the test week was new for this user", made and str(wt) == "2025-01-10")
	finally:
		frappe.set_user("Administrator")
		for f in frappe.get_all("File", filters={"file_name": ["like", je.WEEKLY_PREFIX + "2025-01-10%"],
				"owner": ["in", [md, stores]]}, pluck="name"):
			frappe.delete_doc("File", f, ignore_permissions=True)  # removes the file from disk too
		for e in frappe.get_all("Error Log", filters={"method": ["like", "Token Journey weekly:%"],
				"error": ["like", "%ZeroDivisionError%"]}, pluck="name"):
			frappe.delete_doc("Error Log", e, ignore_permissions=True)  # the planted failure above
		frappe.db.commit = orig_commit

	hooks = frappe.get_hooks("doctype_js").get("TS Token") or []
	check("form button script registered", "public/js/ts_token_journey.js" in hooks)
	check("Saturday job registered, inert by default",
		bool(frappe.db.exists("Scheduled Job Type", {"cron_format": "0 9 * * 6",
			"method": "trustbit_ethanol.ts_gate_entry.report.ts_token_journey.journey_excel.saturday_files"})))


if __name__ == "__main__":
	if SITE == "erpbbpl.com":
		sys.exit("demo only")
	frappe.init(site=SITE, sites_path=os.getcwd())
	frappe.connect()
	try:
		main()
	finally:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.destroy()
	print(f"{sum(RESULTS)}/{len(RESULTS)} passed")
	sys.exit(0 if all(RESULTS) else 1)
