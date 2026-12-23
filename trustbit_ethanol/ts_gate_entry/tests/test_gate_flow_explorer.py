"""Gate Flow Explorer (v2.51.0) — shipped test suite. DEMO ONLY.

Run:  cd <bench>/sites && FRAPPE_SITE=<site> ../env/bin/python \
      ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_gate_flow_explorer.py

Covers the 13 planned suites (S1-S12 here; S13 = test_regression.py runs
separately, 22/22 before AND after). Exit 0 only on all-pass.
"""

import os
import re
import sys

import frappe

APP_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PKG_DIR = os.path.join(APP_DIR, "trustbit_ethanol")

PASS = 0
FAIL = 0
FAILURES = []


def check(name, cond, detail=""):
	global PASS, FAIL
	if cond:
		PASS += 1
	else:
		FAIL += 1
		FAILURES.append(f"{name} {detail}")
		print(f"  ✗ {name} {detail}")


def section(title):
	print(f"\n[{title}]")


def main():
	site = os.environ.get("FRAPPE_SITE", "betulbiofuel.mkasystem.com")
	frappe.init(site=site)
	frappe.connect()
	frappe.set_user("Administrator")

	from trustbit_ethanol.ts_gate_entry import flow_map, gate_flow_explorer_api as api

	# ── S1: flow_map structure + src citations ────────────────────────────
	section("S1 flow_map structure")
	src_re = re.compile(r"^[\w/]+\.(py|js)(:\d+(-\d+)?(,\d+(-\d+)?)*)$")
	check("7 flags", len(flow_map.FLAGS) == 7)
	check("v28 read-only", flow_map.FLAGS["ts_flow_v28_enabled"]["can_toggle"] is False)
	check("6 toggleable", sum(1 for m in flow_map.FLAGS.values() if m["can_toggle"]) == 6)
	for f, m in flow_map.FLAGS.items():
		for key in ("label", "desc", "impact_on", "impact_off", "warning", "can_toggle", "inflight_statuses"):
			check(f"flag {f}.{key}", key in m)
		check(f"flag {f} inflight non-empty", isinstance(m["inflight_statuses"], list) and m["inflight_statuses"])
	for lane in flow_map.LANES:
		statuses = {n["status"] for n in lane["nodes"]}
		for n in lane["nodes"]:
			check(f"node kind {n['status']}", n["kind"] in ("live", "flag", "terminal"))
		for e in lane["edges"]:
			check(f"edge cls {e['frm']}→{e['to']}", e["cls"] in ("physics", "finance", "policy", "flag"))
			check(f"edge endpoints {e['frm']}→{e['to']}", e["frm"] in statuses and e["to"] in statuses)
			check(f"edge src format {e['frm']}→{e['to']}", bool(src_re.match(e["src"])), e["src"])
			cited = os.path.join(PKG_DIR, e["src"].split(":")[0])
			check(f"edge src exists {e['src']}", os.path.exists(cited), cited)
			if e["cls"] == "flag":
				check(f"edge flag known {e['frm']}→{e['to']}", e.get("flag") in flow_map.FLAGS)
	# Impact-copy pinning (predictor 30 Aug: the grain impact_off shipped INVERTED once —
	# these assertions pin the corrected safety copy to the code's actual behavior).
	gd = flow_map.FLAGS["ts_grain_defer_enabled"]
	check("grain impact_off says holds release", "RELEASED IMMEDIATELY" in gd["impact_off"])
	check("grain impact_off inversion gone", "keep their hold" not in gd["impact_off"])
	check("grain warning present", bool(gd["warning"]))
	check("two_pass impact_off warns stranding", "strand" in flow_map.FLAGS["ts_two_pass_gates_enabled"]["impact_off"])
	for pi_flag in ("ts_qc_gate_enabled", "ts_qc_v29_enabled"):
		check(f"{pi_flag} counts draft PIs", flow_map.FLAGS[pi_flag].get("inflight_kind") == "draft_pi")
		check(f"{pi_flag} has honest label", "Purchase Invoice" in flow_map.FLAGS[pi_flag].get("inflight_label", ""))
	check("grain counts REAL holds", gd.get("inflight_kind") == "grain_hold")
	check("grain label says HELD", "HELD" in gd.get("inflight_label", ""))
	# PI-count confidentiality coupling (security INFO 30 Aug): the bare draft-PI
	# integer is safe ONLY while every page role may already read every PI.
	from trustbit_ethanol.ts_gate_entry import ts_confidential_po as cpo
	from trustbit_ethanol.ts_gate_entry import gate_flow_explorer_api as _api
	pi_allow = set(cpo._ADMIN_ROLES) | set(cpo._ALLOW_ROLES.get("Purchase Invoice", set()))
	check("PAGE_ROLES within PI confidentiality allow-list",
		set(_api.PAGE_ROLES) <= pi_allow, str(set(_api.PAGE_ROLES) - pi_allow))
	po_allow = set(cpo._ADMIN_ROLES) | set(cpo._ALLOW_ROLES.get("Purchase Order", set()))
	check("PAGE_ROLES within PO confidentiality allow-list (grain_hold count)",
		set(_api.PAGE_ROLES) <= po_allow, str(set(_api.PAGE_ROLES) - po_allow))
	check("cluster src exists", os.path.exists(os.path.join(PKG_DIR, flow_map.CLUSTER["src"].split(":")[0])))
	for g in flow_map.CLUSTER["gates"]:
		check(f"cluster gate known {g}", g in flow_map.FLAGS)
	check("5 phantoms", len(flow_map.PHANTOM_STATUSES) == 5)

	# ── S2: map ⊆ live meta, fail-soft ────────────────────────────────────
	section("S2 map vs live meta")
	meta_opts = set((frappe.get_meta("TS Token").get_field("status").options or "").split("\n"))
	for lane in flow_map.LANES:
		for n in lane["nodes"]:
			check(f"meta has {n['status']}", n["status"] in meta_opts)
	for f, m in flow_map.FLAGS.items():
		for s in m["inflight_statuses"]:
			check(f"meta has inflight {s}", s in meta_opts)
		check(f"TS Settings has {f}", frappe.get_meta("TS Settings").get_field(f) is not None)
	payload = api.get_flow()
	check("get_flow dropped is list", isinstance(payload["dropped"], list))
	check("get_flow no drops today", not payload["dropped"], str(payload["dropped"]))

	# ── S3: importer firewall ─────────────────────────────────────────────
	section("S3 importer firewall")
	ALLOWED = {"gate_flow_explorer_api.py", "test_gate_flow_explorer.py"}
	importers = []
	for root, _dirs, files in os.walk(PKG_DIR):
		if "__pycache__" in root or "/node_modules" in root:
			continue
		for fn in files:
			if not fn.endswith(".py") or fn == "flow_map.py":
				continue
			path = os.path.join(root, fn)
			with open(path, encoding="utf-8", errors="ignore") as fh:
				body = fh.read()
			if re.search(r"^\s*(from|import).*\bflow_map\b", body, re.M):
				importers.append(fn)
	check("importer set ⊆ allow-list", set(importers) <= ALLOWED, str(importers))
	for neg in ("ts_token.py", "ts_gate_entry.py", "ts_weighbridge_log.py",
			"stores_receiving_api.py", "__init__.py", "ts_grain_defer.py", "ts_quality_inspection.py"):
		check(f"negative: {neg} does not import flow_map", neg not in importers)

	# ── S4: get_flow contract + side-effect-free ──────────────────────────
	section("S4 get_flow contract")
	for key in ("flow_version", "lanes", "cluster", "phantom", "flags", "dropped", "can_toggle"):
		check(f"payload key {key}", key in payload)
	check("flow_version matches", payload["flow_version"] == flow_map.FLOW_VERSION)
	before_comments = frappe.db.count("Comment", {"reference_doctype": "TS Settings"})
	before_flags = {f: frappe.db.get_single_value("TS Settings", f) for f in flow_map.FLAGS}
	for _ in range(20):
		api.get_flow()
	check("20 calls: no comments", frappe.db.count("Comment", {"reference_doctype": "TS Settings"}) == before_comments)
	check("20 calls: flags unchanged",
		{f: frappe.db.get_single_value("TS Settings", f) for f in flow_map.FLAGS} == before_flags)

	# ── S5: counts math ───────────────────────────────────────────────────
	section("S5 counts math")
	today = frappe.utils.today()
	for lane in payload["lanes"]:
		for n in lane["nodes"]:
			mode = n.get("count_mode", "live")
			if mode == "none":
				expect = 0
			elif mode == "today":
				expect = frappe.db.count("TS Token",
					{"status": n["status"], "docstatus": ("<", 2), "modified": (">=", today)})
			else:
				expect = frappe.db.count("TS Token", {"status": n["status"], "docstatus": ("<", 2)})
			check(f"count {lane['key']}/{n['status']}", n["count"] == expect, f"{n['count']} vs {expect}")
	for f, fl in payload["flags"].items():
		kind = flow_map.FLAGS[f].get("inflight_kind", "tokens")
		if kind == "draft_pi":
			expect = frappe.db.count("Purchase Invoice", {"docstatus": 0})
		elif kind == "grain_hold":
			expect = frappe.db.sql(
				"""SELECT COUNT(*) FROM `tabTS Gate Entry` ge
				   JOIN `tabTS Token` t ON t.name = ge.token_number
				   WHERE ge.ts_po_deferred = 1 AND ge.docstatus = 1 AND t.docstatus < 2
				     AND (t.purchase_receipt IS NULL OR t.purchase_receipt = '')""")[0][0]
		else:
			expect = sum(frappe.db.count("TS Token", {"status": s, "docstatus": ("<", 2)})
				for s in flow_map.FLAGS[f]["inflight_statuses"])
		check(f"in_flight {f}", fl["in_flight"] == expect, f"{fl['in_flight']} vs {expect}")
	# Count-semantics honesty (ui-audit H1/H2): terminal nodes report today only;
	# the shared Token Generated origin is numbered in ONE lane.
	for lane in flow_map.LANES:
		for n in lane["nodes"]:
			if n["kind"] == "terminal":
				check(f"terminal {n['status']} counts today", n.get("count_mode") == "today")
	out_tok = [n for lane in flow_map.LANES if lane["key"] == "stock_out"
		for n in lane["nodes"] if n["status"] == "Token Generated"]
	check("stock_out origin not double-counted", out_tok and out_tok[0].get("count_mode") == "none")

	# ── S6: role × endpoint denial matrix ─────────────────────────────────
	section("S6 role matrix")
	users = {}

	def mkuser(email, roles):
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=1, ignore_permissions=True)
		u = frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0],
			"send_welcome_email": 0, "roles": [{"role": r} for r in roles]})
		u.insert(ignore_permissions=True)
		users[email] = u
		return email

	sm = mkuser("gfe_test_sm@example.com", ["System Manager"])
	ith = mkuser("gfe_test_ith@example.com", ["IT Head"])
	ceo = mkuser("gfe_test_ceo@example.com", ["CEO"])
	nobody = mkuser("gfe_test_none@example.com", ["Stock User"])
	try:
		for email, can_read, can_toggle in ((sm, True, True), (ith, True, False), (ceo, True, False), (nobody, False, False)):
			frappe.set_user(email)
			if can_read:
				p = api.get_flow()
				check(f"read ok {email}", "flags" in p)
				check(f"can_toggle {email}", p["can_toggle"] == can_toggle)
				if not can_toggle:
					r = api.set_flag("ts_rst_enforcement_enabled", 1, 0)
					check(f"toggle refused {email}", r == {"ok": 0, "reason": "not_permitted"})
			else:
				denied = False
				try:
					api.get_flow()
				except frappe.PermissionError:
					denied = True
				check(f"read denied {email}", denied)
				denied = False
				try:
					api.set_flag("ts_rst_enforcement_enabled", 1, 0)
				except frappe.PermissionError:
					denied = True
				check(f"toggle denied {email}", denied)
		frappe.set_user("Administrator")

		# ── S7: endpoint hardening ────────────────────────────────────────
		section("S7 hardening")
		check("set_flag whitelisted", getattr(api.set_flag, "__func__", api.set_flag) in frappe.whitelisted
			or api.set_flag in frappe.whitelisted)
		allowed = frappe.allowed_http_methods_for_whitelisted_func.get(api.set_flag) or []
		check("set_flag POST-only (L175)", allowed == ["POST"], str(allowed))
		g_allowed = frappe.allowed_http_methods_for_whitelisted_func.get(api.get_flow) or []
		check("get_flow GET-safe", "GET" in g_allowed or not g_allowed)
		frappe.set_user(sm)
		hostile = ["ts_whatsapp_enabled", "ts_flow_v28_enabled", "naming_series", "suspend_email_queue",
			"ts_rst_enforcement_enabled; DROP TABLE x", "TS_RST_ENFORCEMENT_ENABLED",
			" ts_rst_enforcement_enabled", "../ts_settings", "", "x" * 4096, "ts_rst_enforcement_enabledU0000", "💥"]
		for h in hostile:
			threw = False
			try:
				api.set_flag(h, 1, 0)
			except Exception:
				threw = True
			check(f"hostile fieldname rejected: {h[:30]!r}", threw)
		frappe.set_user("Administrator")

		# ── S8 + S9 + S10: race close, round-trip, L350, audit ────────────
		section("S8-S10 toggle discipline")
		TARGET = "ts_rst_enforcement_enabled"  # OFF-by-default, harmless to round-trip on demo
		frappe.set_user(sm)
		snap = {f: frappe.db.get_single_value("TS Settings", f) for f in flow_map.FLAGS}
		live = api._in_flight(TARGET)
		c0 = frappe.db.count("Comment", {"reference_doctype": "TS Settings"})

		r = api.set_flag(TARGET, 1, live + 1)  # wrong count
		check("race: refused", r.get("reason") == "count_changed" and r.get("ok") == 0)
		check("race: reports live", r.get("in_flight_total") == live)
		check("race: no write", frappe.db.get_single_value("TS Settings", TARGET) == snap[TARGET])
		check("race: no audit row", frappe.db.count("Comment", {"reference_doctype": "TS Settings"}) == c0)

		import frappe.model.document as _doc
		orig_save = _doc.Document.save
		saves = []

		def spy_save(self, *a, **kw):
			if self.doctype == "TS Settings":
				raise AssertionError("full TS Settings save attempted (L350)")
			saves.append(self.doctype)
			return orig_save(self, *a, **kw)

		_doc.Document.save = spy_save
		try:
			r = api.set_flag(TARGET, 1, live)
			check("toggle on ok", r.get("ok") == 1 and r.get("value") == 1)
		finally:
			_doc.Document.save = orig_save
		check("value flipped", frappe.db.get_single_value("TS Settings", TARGET) == 1)
		after = {f: frappe.db.get_single_value("TS Settings", f) for f in flow_map.FLAGS}
		check("only target changed (L350 snapshot)",
			all(after[f] == snap[f] for f in flow_map.FLAGS if f != TARGET))
		c1 = frappe.db.count("Comment", {"reference_doctype": "TS Settings"})
		check("audit row written", c1 == c0 + 1)
		last = frappe.get_all("Comment", filters={"reference_doctype": "TS Settings"},
			fields=["content"], order_by="creation desc", limit=1)
		check("audit content [GFE]", last and "[GFE]" in last[0].content and TARGET in last[0].content)
		check("audit escaped", last and "<" not in last[0].content.replace("&lt;", ""))
		r = api.set_flag(TARGET, 1, api._in_flight(TARGET))
		check("unchanged no-op", r.get("reason") == "unchanged")
		check("no-op adds no audit", frappe.db.count("Comment", {"reference_doctype": "TS Settings"}) == c1)
		live2 = api._in_flight(TARGET)
		r = api.set_flag(TARGET, 0, live2)
		check("toggle back off", r.get("ok") == 1 and frappe.db.get_single_value("TS Settings", TARGET) == snap[TARGET])
		frappe.set_user("Administrator")

		# v28 must be refused even for SM with the right count
		frappe.set_user(sm)
		threw = False
		try:
			api.set_flag("ts_flow_v28_enabled", 0, api._in_flight("ts_flow_v28_enabled"))
		except Exception:
			threw = True
		check("v28 toggle refused (Q3)", threw)
		frappe.set_user("Administrator")

	finally:
		frappe.set_user("Administrator")
		for email in users:
			frappe.delete_doc("User", email, force=1, ignore_permissions=True)

	# ── S11: static page checks ───────────────────────────────────────────
	section("S11 page statics")
	page_dir = os.path.join(PKG_DIR, "ts_gate_entry", "page", "gate_flow_explorer")
	js = open(os.path.join(page_dir, "gate_flow_explorer.js"), encoding="utf-8").read()
	check("no moment() (L311)", "moment(" not in js)
	check("no format_number (L311)", "frappe.utils.format_number" not in js)
	check("no near-white tokens", not re.search(r"var\(--\w+-(50|100|200)\b", js))
	check("switches carry aria-label", 'aria-label="' in js and 'role="switch"' in js)
	check("JS version == flow_map", f'GFE_VERSION = "{flow_map.FLOW_VERSION}"' in js)
	check("no hardcoded status names in JS",
		not any(s in js for s in ("Tare Weighed", "Gross Weighed", "PO Linked", "GRN Created")))
	import json as _json
	pj = _json.load(open(os.path.join(page_dir, "gate_flow_explorer.json"), encoding="utf-8"))
	check("page json modified key (L368)", bool(pj.get("modified")))
	check("page json standard Yes", pj.get("standard") == "Yes")
	from trustbit_ethanol.ts_gate_entry.setup_gate_flow_explorer import PAGE_ROLES as SEED_ROLES
	check("json roles == seeder roles", sorted(r["role"] for r in pj["roles"]) == sorted(SEED_ROLES))
	from trustbit_ethanol.ts_gate_entry import gate_flow_explorer_api as _api2
	check("api roles == seeder roles", set(_api2.PAGE_ROLES) == set(SEED_ROLES))

	# ── S12: page dir shape + seeder idempotence ──────────────────────────
	section("S12 deploy shape")
	files = sorted(os.listdir(page_dir))
	check("L163: exactly 3 files", files == ["gate_flow_explorer.html", "gate_flow_explorer.js", "gate_flow_explorer.json"], str(files))
	from trustbit_ethanol.ts_gate_entry.setup_gate_flow_explorer import seed_gate_flow_explorer
	if frappe.db.exists("Page", "gate-flow-explorer"):
		for _ in range(3):
			seed_gate_flow_explorer()
		roles = {r.role for r in frappe.get_doc("Page", "gate-flow-explorer").roles}
		want = {r for r in SEED_ROLES if frappe.db.exists("Role", r)}
		check("seeder idempotent roles", roles == want, f"{roles} vs {want}")
	else:
		check("Page doc exists (run after migrate)", False, "gate-flow-explorer not imported yet")

	frappe.db.rollback()  # leave zero test artifacts: undoes test users, audit comments, seeder saves; flags were already restored in-flow

	print("\n" + "=" * 60)
	print(f"GATE FLOW EXPLORER SUITE  Total: {PASS + FAIL} | Passed: {PASS} | Failed: {FAIL}")
	if FAILURES:
		print("Failures:")
		for f in FAILURES:
			print("  -", f)
	sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
	main()
