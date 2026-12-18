"""Tally sync, steps 1 and 2: messages, answers, journals, the life of an entry, who may do what. Test sites only; all
in one transaction that is rolled back. Tally is a stand-in (tally_stub.py).

    cd /home/frappe/frappe-bench/sites && sudo -u frappe ../env/bin/python \
        ../apps/trustbit_ethanol/trustbit_ethanol/ts_gate_entry/tests/test_tally_sync.py
Exit code: 0 = all passed, 1 = failures."""

import base64
import os
import random
import sys
from datetime import date, timedelta

import frappe
from frappe.utils import cint, add_days, get_datetime, now_datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tally_stub import FakeTally

SITE = os.environ.get("FRAPPE_SITE") or "betulbiofuel.mkasystem.com"
RESULTS = []
SETTINGS, ENTRY = "TS Tally Sync Settings", "TS Tally Sync Entry"
TALLY, TRICKY = "BBF & Sons TEST", "BBF & Sons <TEST>"
AGENT, MANAGER, ACCOUNTS = "tally-agent@test.invalid", "tally-mgr@test.invalid", "tally-acc@test.invalid"
MACHINE = "NWS87\\sync"
DAY = date(2026, 5, 2)
NASTY = 'A&B </LEDGERNAME><LEDGER ACTION="Delete"> \'x\' हरिओम ₹'


def ok(name, condition, detail=""):
	RESULTS.append(bool(condition))
	if not condition:
		print(f"FAIL  {name}  {detail}")


def refused(name, fn, *args, error=Exception, **kwargs):
	frappe.db.savepoint("refused")
	try:
		fn(*args, **kwargs)
		ok(name, False, "was not refused")
	except error as e:
		ok(name, True)
		frappe.db.rollback(save_point="refused")
		return str(e)
	except Exception as e:
		ok(name, False, f"{type(e).__name__}: {e}")
		frappe.db.rollback(save_point="refused")


# ---------------------------------------------------------------- messages
def test_xml(x):
	voucher = {
		"tally_company": TRICKY, "voucher_type": "Debit Note", "number": "JV-1", "date": DAY, "remote_id": "u-1",
		"narration": "line\x00 one\n\ttwo \x1f" + "n" * 1000,
		"lines": [{"ledger": NASTY, "is_party": True, "debit": 10.5, "credit": 0.0},
			{"ledger": "Round Off", "is_party": False, "debit": 0.0, "credit": 10.5}],
	}
	body = x.voucher_message(voucher)
	from lxml import etree
	tree = etree.fromstring(body)
	ok("xml: well formed, one voucher", len(tree.findall(".//VOUCHER")) == 1)
	ok("xml: a name stays a name", [n.text for n in tree.findall(".//LEDGERNAME")][0] == NASTY)
	ok("xml: no element came in through a name", tree.find(".//LEDGER") is None)
	ok("xml: company escaped", tree.find(".//SVCURRENTCOMPANY").text == TRICKY)
	ok("xml: signs", [n.text for n in tree.findall(".//AMOUNT")] == ["-10.50", "10.50"])
	ok("xml: debit marked", [n.text for n in tree.findall(".//ISDEEMEDPOSITIVE")] == ["Yes", "No"])
	ok("xml: control characters gone", tree.find(".//NARRATION").text.startswith("line one two n"))
	ok("xml: date", tree.find(".//VOUCHER/DATE").text == "20260502")
	ok("xml: party", tree.find(".//PARTYLEDGERNAME").text == NASTY)
	ok("xml: same voucher, same bytes", body == x.voucher_message(voucher))
	ok("xml: companies message parses", etree.fromstring(x.companies_message()).find(".//COLLECTION") is not None)
	find = etree.fromstring(x.find_message(TALLY, "JV-1", "u-1", date(2026, 2, 5)))
	ok("xml: search covers the financial year",
		(find.find(".//SVFROMDATE").text, find.find(".//SVTODATE").text) == ("20250401", "20260331"))
	for bad in ('a" OR 1=1 OR "', "a;b", "", "हिंदी"):
		refused(f"xml: search refuses {bad!r}", x.find_message, TALLY, bad, "u", DAY, error=ValueError)

	a = FakeTally.answer
	r = x.read_import_answer(a(created=1, vch=77))
	ok("answer: created", r["readable"] and r["created"] == 1 and r["voucher_id"] == "77" and not r["errors"])
	r = x.read_import_answer(a(error="Ledger &apos;X&apos; does not exist!\x04"))
	ok("answer: missing ledger", r["readable"] and r["errors"] == 1 and "Ledger 'X' does not exist!" in r["error"])
	ok("answer: ignored", x.read_import_answer(a(ignored=1))["ignored"] == 1)
	ok("answer: altered", x.read_import_answer(a(altered=1))["altered"] == 1)
	r = x.read_import_answer(b"<RESPONSE><LINEERROR>bad</LINEERROR><CREATED>1</CREATED><ERRORS>0</ERRORS></RESPONSE>")
	ok("answer: an error line counts even if ERRORS is 0", r["errors"] == 1)
	ok("answer: utf-16", x.read_import_answer(a(created=1, vch=5).decode().encode("utf-16"))["created"] == 1)
	ok("answer: utf-8 BOM", x.read_import_answer(b"\xef\xbb\xbf" + a(created=1))["readable"])
	ok("answer: forbidden reference", x.read_import_answer(a(error="&#4; Primary"))["error"] == "Primary")
	ok("answer: long error is cut", len(x.read_import_answer(a(error="e" * 5000))["error"]) == 500)
	for label, raw in {
		"empty": b"", "spaces": b"  \n", "html": b"<html><body>502</body></html>", "unknown request": FakeTally([]).post(b"x"),
		"cut off": a(created=1, vch=9)[:60], "cut before the end tag": a(created=1, vch=9)[:-4], "not xml": b"\x00\x01\x02",
	}.items():
		ok(f"answer: {label} is not readable", not x.read_import_answer(raw)["readable"])
		ok(f"companies: {label} is not an answer", x.read_companies(raw)[0] is None)
		ok(f"search: {label} is not a 'no'", x.read_found(raw, "JV-1", "u-1") is None)
	ok("companies: none open", x.read_companies(FakeTally([]).post(x.companies_message())) == ([], False))
	ok("companies: names", x.read_companies(FakeTally([TALLY, "Two"]).post(x.companies_message())) == ([TALLY, "Two"], False))
	ok("companies: educational", x.read_companies(FakeTally([TALLY], educational=True).post(x.companies_message()))[1])
	t = FakeTally([TRICKY])
	look = x.find_message(TRICKY, "JV-1", "u-1", DAY)
	ok("search: clear no", x.read_found(t.post(look), "JV-1", "u-1") == [])
	t.post(body)
	ok("search: found", x.read_found(t.post(look), "JV-1", "u-1") == ["101"])
	ok("search: rows of another voucher do not count", x.read_found(t.post(look), "JV-2", "u-2") == [])
	ok("search: cut off answer is not a 'no'", x.read_found(t.post(look)[:-30], "JV-1", "u-1") is None)
	ok("search: status 0 is not a 'no'", x.read_found(t.post(look).replace(b"<STATUS>1", b"<STATUS>0"), "JV-2", "u-2") is None)
	entity = b'<!DOCTYPE a [<!ENTITY e SYSTEM "file:///etc/passwd">]>' + a(error="&e;")
	ok("answer: external entity not read", "root:" not in x.read_import_answer(entity)["error"])


# ------------------------------------------------------------------- fixtures
def test_real_lists(x):
	"""List replies in the shape a real TallyPrime 7.2 sends (17 Dec)."""
	def reply(tag, rows):
		return ("<ENVELOPE>\n <HEADER>\n  <VERSION>1</VERSION>\n  <STATUS>1</STATUS>\n </HEADER>\n <BODY>\n  <DESC>\n   <CMPINFO>\n"
			"    <GROUP>0</GROUP>\n    <LEDGER>0</LEDGER>\n    <GODOWN>0</GODOWN>\n    <STOCKITEM>0</STOCKITEM>\n    <UNIT>0</UNIT>\n"
			f"   </CMPINFO>\n  </DESC>\n  <DATA>\n   <COLLECTION ISMSTDEPTYPE=\"Yes\" MSTDEPTYPE=\"8\">{rows}   </COLLECTION>\n"
			"  </DATA>\n </BODY>\n</ENVELOPE>\n").encode()
	one = lambda name, parent: (f'<LEDGER NAME="{name}" RESERVEDNAME=""><PARENT TYPE="String">{parent}</PARENT><LANGUAGENAME.LIST>'
		f'<NAME.LIST TYPE="String"><NAME>{name}</NAME></NAME.LIST></LANGUAGENAME.LIST></LEDGER>')
	rows = one("Input Tax CGST", "Duties &amp; Taxes") + one("Profit &amp; Loss A/c", "&#4; Primary")
	got = x.read_list(reply("LEDGER", rows), "Ledger")
	ok("real list: read with Tally's summary block in front", [(r["name"], r["parent"]) for r in got or []]
		== [("Input Tax CGST", "Duties & Taxes"), ("Profit & Loss A/c", "Primary")], got)
	ok("real list: an empty list is an empty list", x.read_list(reply("UNIT", ""), "Unit") == [])
	ok("real list: a damaged row is still refused", x.read_list(reply("LEDGER", rows + "<LEDGER <"), "Ledger") is None)
	ok("real list: a row outside the list is still refused",
		x.read_list(reply("LEDGER", rows).replace(b"</COLLECTION>", b"</COLLECTION><LEDGER NAME='x'/>"), "Ledger") is None)


def v_xml(entry, name):
	from trustbit_ethanol.ts_gate_entry import ts_tally_vouchers as v
	return v.names_.xml.voucher_message(v.build_journal(name, entry.tally_company))


class World:
	"""A company with accounts and parties of its own, so no live record takes part."""

	def __init__(self):
		self.abbr = "T" + frappe.generate_hash(length=4).upper()
		self.company, self.other = self._company("Tally Test"), self._company("Tally Other")
		self.creditors = self._account("Creditors", "Payable", "Liability")
		self.debtors = self._account("Debtors", "Receivable", "Asset")
		self.claim = self._account("Maize Claim & Shortage", "", "Expense")
		self.round = self._account("Round Off", "", "Expense")
		self.bank, self.cash = self._account("HDFC", "Bank", "Asset"), self._account("Cash", "Cash", "Asset")
		self.usd = self._account("USD Bank", "Bank", "Asset", "USD")
		self.supplier = self._plain("Supplier", supplier_name=NASTY)
		self.customer = self._plain("Customer", customer_name="Test Customer")
		self.number = 0

	def _plain(self, doctype, name=None, **values):
		doc = frappe.new_doc(doctype)
		doc.update(values)
		doc.name = name or f"{doctype} {self.abbr}"
		doc.flags.name_set = True
		doc.db_insert()
		return doc.name

	def _company(self, label):
		return self._plain("Company", f"{label} {self.abbr}", company_name=f"{label} {self.abbr}", abbr=label[-2:] + self.abbr, default_currency="INR")

	def _account(self, label, kind, root, currency="INR"):
		return self._plain("Account", f"{label} - {self.abbr}", account_name=label + " ", account_type=kind, root_type=root,
			company=self.company, account_currency=currency)

	def journal(self, lines, day=DAY, kind="Debit Note", docstatus=1, company=None, name=None, **values):
		"""Written straight to the tables: the builder is under test, not ERPNext's own posting."""
		self.number += 1
		name = name or f"TJV-{self.abbr}-{self.number:04d}"
		doc = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": kind, "posting_date": day,
			"company": company or self.company, "user_remark": "rate\ndifference", "is_opening": "No", **values})
		doc.name, doc.docstatus = name, docstatus
		doc.db_insert()
		for idx, (account, debit, credit, *party) in enumerate(lines, 1):
			row = doc.append("accounts", {"account": account, "debit": debit, "credit": credit,
				"account_currency": frappe.db.get_value("Account", account, "account_currency"),
				"party_type": party[0] if party else None, "party": party[1] if party else None})
			row.update({"parent": name, "idx": idx, "docstatus": docstatus, "name": frappe.generate_hash(length=10)})
			row.db_insert()
		return name

	def note(self, amount=100.0, **kw):
		return self.journal([(self.creditors, amount, 0, "Supplier", self.supplier), (self.claim, 0, amount)], **kw)


def test_journals(w, v):
	def build(*args, **kw):
		return v.build_journal(w.journal(*args, **kw), TALLY)

	got = v.build_journal(w.note(), TALLY)
	ok("journal: party line by its name", got["lines"][0] == {"ledger": NASTY, "is_party": True, "debit": 100.0, "credit": 0.0})
	ok("journal: account line without the company code", got["lines"][1]["ledger"] == "Maize Claim & Shortage")
	ok("journal: type, date, narration", (got["voucher_type"], got["date"], got["narration"]) == ("Debit Note", DAY, "rate; difference"))
	party = ("Supplier", w.supplier)
	got = build([(w.claim, 0, 60.1), (w.claim, 0, 39.9), (w.creditors, 100, 0, *party), (w.round, 0, 0)])
	ok("journal: debit first, zero line left out, same account kept twice",
		[(x["debit"], x["credit"]) for x in got["lines"]] == [(100, 0), (0, 60.1), (0, 39.9)])
	got = build([(w.creditors, 100, 0, *party), (w.claim, 0, 60), (w.claim, 0, 30), (w.round, 0, 9.99), (w.bank, 0, 0.01)])
	ok("journal: five lines", len(got["lines"]) == 5 and got["voucher_type"] == "Debit Note")
	got = build([(w.debtors, 0, 5, "Customer", w.customer), (w.claim, 5, 0)], kind="Credit Note")
	ok("journal: credit note starts with the credit", got["lines"][0]["ledger"] == "Test Customer" and got["voucher_type"] == "Credit Note")
	for kind, expected in {"Journal Entry": "Journal", "Contra Entry": "Contra", "Depreciation Entry": "Journal", "Write Off Entry": "Journal"}.items():
		ok(f"journal: {kind}", build([(w.claim, 1, 0), (w.round, 0, 1)], kind=kind)["voucher_type"] == expected)
	bank = {"Payment": [(w.creditors, 9, 0, *party), (w.bank, 0, 9)], "Receipt": [(w.bank, 9, 0), (w.debtors, 0, 9, "Customer", w.customer)],
		"Contra": [(w.cash, 9, 0), (w.bank, 0, 9)], "Journal": [(w.claim, 9, 0), (w.round, 0, 9)]}
	for expected, lines in bank.items():
		for kind in ("Bank Entry", "Cash Entry"):
			ok(f"journal: {kind} as {expected}", build(lines, kind=kind)["voucher_type"] == expected)
	refused("journal: not balanced", build, [(w.claim, 10, 0), (w.round, 0, 9.99)], error=v.Hold)
	refused("journal: no amount", build, [(w.claim, 0, 0)], error=v.Hold)
	refused("journal: foreign currency", build, [(w.usd, 10, 0), (w.round, 0, 10)], error=v.Hold)
	got = build([(w.claim, 0.1, 0), (w.claim, 0.2, 0), (w.round, 0, 0.3)])
	ok("journal: paisa edge balances", len(got["lines"]) == 3)
	got = build([(w.claim, 1, 0), (w.round, 0, 1)], user_remark="", cheque_no="55", cheque_date=DAY, title="T")
	ok("journal: narration from the cheque", got["narration"].startswith("55 dt "))
	ok("journal: id stable, new for another name",
		v.remote_id("Journal Entry", "A") == v.remote_id("Journal Entry", "A") != v.remote_id("Journal Entry", "A-1"))


# ------------------------------------------------------------- life of an entry
class Program:
	"""What the PowerShell program does, with the faults a test asks for."""

	def __init__(self, sync, tally, machine=MACHINE):
		self.sync, self.tally, self.machine, self.lease = sync, tally, machine, None
		self.handed = []

	def poll(self, fault=lambda message: None, version="1.0"):
		frappe.set_user(AGENT)
		try:
			batch = self.sync.next_batch(version, self.machine, self.lease)
			self.lease = batch["lease"] or None
			self.handed = batch["messages"]
			for m in batch["messages"]:
				f = fault(m)
				if f == "crash":
					self.lease = None  # a restarted program knows no lease
					break
				if f in ("not_reached", "unknown", "refused_by_pc"):
					self.report(m["id"], f)
					continue
				reply = self.tally.post(base64.b64decode(m["body_b64"]))
				if f == "reply_lost":
					self.report(m["id"], "unknown")
				elif f == "report_lost":
					continue
				elif isinstance(f, bytes):
					self.report(m["id"], "replied", f)
				else:
					self.report(m["id"], "replied", reply)
			return batch
		finally:
			frappe.set_user("Administrator")

	def report(self, message_id, outcome, reply=b"", lease=None, status=200):
		return self.sync.report_result(lease or self.lease, message_id, outcome, status, base64.b64encode(reply).decode())


def settings(w, **values):
	frappe.db.delete("Singles", {"doctype": SETTINGS})
	frappe.db.delete("TS Tally Sync Company", {"parent": SETTINGS})
	doc = frappe.get_doc(SETTINGS)
	doc.update({"enabled": 1, "send_journal": 1, "journal_from": date(2026, 5, 1), **values})
	doc.append("companies", {"company": w.company, "tally_company": TALLY})
	doc.save()


def row(name):
	return frappe.db.get_value(ENTRY, {"reference_name": name, "action": "Create"}, "*", as_dict=True) or frappe._dict()


def age(minutes):
	"""Let time pass: move every stored stamp back."""
	for field in ("last_contact", "lease_until", "companies_checked_at", "last_discovery"):
		value = (frappe.db.sql("SELECT value FROM `tabSingles` WHERE doctype = %s AND field = %s", (SETTINGS, field)) or [[None]])[0][0]
		if value:
			frappe.db.set_single_value(SETTINGS, field, get_datetime(value) - timedelta(minutes=minutes), update_modified=False)
	frappe.db.sql(f"UPDATE `tab{ENTRY}` SET check_after = check_after - INTERVAL %s MINUTE, handed_out_at = handed_out_at - INTERVAL %s MINUTE", (minutes, minutes))


def fresh(w, sync, **kw):
	frappe.db.delete(ENTRY)
	frappe.db.delete("Journal Entry Account", {"parent": ("like", f"TJV-{w.abbr}-%")})
	frappe.db.delete("Journal Entry", {"name": ("like", f"TJV-{w.abbr}-%")})
	settings(w, **kw)
	tally = FakeTally([TALLY])
	return tally, Program(sync, tally)


def only(prefix, fault):
	return lambda m: fault if m["id"].startswith(prefix) else None


def test_life(w, sync):
	tally, p = fresh(w, sync)
	name = w.note()
	batch = p.poll()
	ok("life: companies are asked first, alone", [m["id"][:2] for m in batch["messages"]] == ["CO"])
	p.poll()
	ok("life: first Tally is asked whether it has it", row(name).status == "Ready" and [m["id"][:2] for m in p.handed] == ["C:"])
	p.poll()
	r = row(name)
	ok("life: in Tally on Tally's word", r.status == "In Tally" and r.tally_voucher_id == "101" and r.attempts == 1, r)
	ok("life: one voucher, its number is the ERP name", [v["number"] for v in tally.vouchers] == [name])
	batch = p.poll()
	ok("life: nothing left", not batch["messages"] and batch["wait_seconds"] == 120)

	for label, reply, status in (
		("ignored", FakeTally.answer(ignored=1), "Checking"), ("altered", FakeTally.answer(altered=1), "Checking"),
		("exceptions", FakeTally.answer(exceptions=1), "Needs attention"), ("html", b"<html></html>", "Checking"), ("empty", b"", "Checking"),
		("refused", FakeTally.answer(error="Ledger 'X' does not exist!"), "Needs attention"),
	):
		tally, p = fresh(w, sync)
		name = w.note()
		p.poll()
		p.poll()
		p.poll(only("V", reply))
		ok(f"life: {label} -> {status}", row(name).status == status, row(name))
	ok("life: Tally's reason is shown", "does not exist" in row(name).reason)
	age(1)
	p.poll()
	ok("life: refused is not sent by itself again", row(name).attempts == 1)
	sync.try_again(name=row(name).name)
	p.poll()
	ok("life: Try again sends it", row(name).status == "In Tally" and row(name).attempts == 2)

	for accepted in (False, True):  # parked in Tally's import exceptions; a person may accept it there meanwhile
		tally, p = fresh(w, sync)
		name = w.note()
		p.poll()
		p.poll()
		p.poll(only("V", FakeTally.answer(exceptions=1)))
		tally.vouchers.clear()  # `only` changes the answer, the stand-in had added it
		ok("exception: the accountant is told where to look", "import exceptions" in row(name).reason and not tally.vouchers, row(name))
		age(15)
		p.poll()
		ok("exception: not sent by itself again", row(name).attempts == 1 and row(name).status == "Needs attention")
		if accepted:
			tally.post(v_xml(row(name), name))
		sync.try_again(name=row(name).name)
		ok("exception: Try again asks Tally first", row(name).status == "Checking")
		for _i in range(4):
			p.poll()
		ok(f"exception: then once in Tally (accepted there: {accepted})", row(name).status == "In Tally" and len(tally.vouchers) == 1
			and row(name).attempts == (1 if accepted else 2), (row(name), len(tally.vouchers)))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "not_reached"))
	ok("life: not reached -> Ready", row(name).status == "Ready")
	p.poll()
	ok("life: closed Tally: no voucher goes out until it answers", not p.handed and row(name).status == "Ready")
	age(2)
	p.poll()
	ok("life: companies asked again after two minutes", p.handed[0]["id"].startswith("CO"))
	p.poll()
	ok("life: then it arrives", row(name).status == "In Tally" and len(tally.vouchers) == 1)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "reply_lost"))
	ok("life: lost answer -> Checking", row(name).status == "Checking")
	p.poll()
	ok("life: no check before ten minutes", not p.handed)
	age(11)
	p.poll()
	p.poll()
	ok("life: the check finds it, no second voucher", row(name).status == "In Tally" and len(tally.vouchers) == 1, row(name))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "unknown"))
	for _i in range(3):
		age(11)
		p.poll()
		p.poll(only("V", "unknown"))
		p.poll(only("V", "unknown"))
	ok("life: not there -> sent again, at most three times", row(name).status == "Needs attention" and row(name).attempts == 3, row(name))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "reply_lost"))
	age(11)
	p.poll()
	p.poll(only("C:", b"<html>"))
	ok("life: an unclear check proves nothing", row(name).status == "Checking")

	tally, p = fresh(w, sync)
	names = [w.note() for _i in range(5)]
	p.poll()
	p.poll()
	count = iter(range(9))
	p.poll(lambda m: "crash" if next(count) == 3 else None)
	ok("life: crash after three", [row(n).status for n in names] == ["In Tally"] * 3 + ["Sending"] * 2)
	ok("life: the next program waits for the lease", p.poll()["note"] == "busy")
	age(11)
	p.poll()
	ok("life: lease over -> Checking", [row(n).status for n in names][3:] == ["Checking"] * 2)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "report_lost"))
	p.poll()
	ok("life: a finished lease with a missing report -> Checking", row(name).status == "Checking")
	frappe.set_user(AGENT)
	r = row(name)
	p.report(f"V:{r.name}:1", "replied", FakeTally.answer(error="late error"), lease="old")
	ok("life: a late error is ignored", row(name).status == "Checking")
	p.report(f"V:{r.name}:1", "replied", FakeTally.answer(created=1, vch=101), lease="old")
	ok("life: a late 'created' is a fact", row(name).status == "In Tally")
	p.report(f"V:{r.name}:1", "replied", FakeTally.answer(created=1, vch=101), lease="old")
	ok("life: the same report twice changes nothing", row(name).status == "In Tally")
	p.report(f"V:{r.name}:1", "replied", FakeTally.answer(created=1, vch=102), lease="old")
	frappe.set_user("Administrator")
	ok("life: created twice -> possible copy", row(name).status == "Needs attention" and "101" in row(name).reason and "102" in row(name).reason)
	refused("life: Try again refused on a possible copy", sync.try_again, r.name)
	sync.mark_already_in_tally(r.name, "deleted 102")
	ok("life: marked after clean-up", row(name).status == "Already in Tally" and row(name).marked_by == "Administrator")
	refused("life: Try again refused on a marked row", sync.try_again, r.name)
	sync.undo_already_in_tally(r.name, "wrong row")
	ok("life: undo goes through a check", row(name).status == "Checking")
	p.poll()
	p.poll()
	ok("life: and the check finds it", row(name).status == "In Tally" and len(tally.vouchers) == 1)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "refused_by_pc"))
	ok("life: refused by the computer", row(name).status == "Needs attention" and TALLY in row(name).reason)

	# two copies already in Tally
	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "reply_lost"))
	tally.vouchers.append({**tally.vouchers[0], "id": 999})
	age(11)
	p.poll()
	p.poll()
	ok("life: the check finds two", row(name).status == "Needs attention" and "999" in row(name).reason)


def test_storm(w, sync):
	"""Random crashes and lost answers, with a Tally that takes every repeat as a new voucher."""
	for seed in range(50):
		dice = random.Random(seed)
		tally, p = fresh(w, sync)
		names = [w.note(amount=10 + i) for i in range(6)]

		def fault(m, dice=dice):
			return dice.choice([None, None, "crash", "reply_lost", "report_lost", "unknown", "not_reached", b"<html>"])

		for turn in range(60):
			p.poll(fault if turn < 25 else lambda m: None)
			age(dice.choice([0, 1, 3, 11]))
			for n in names:
				r = row(n)
				if r.status == "Needs attention" and not r.possible_copy:
					sync.try_again(r.name)
		counts = [sum(v["number"] == n for v in tally.vouchers) for n in names]
		ok(f"storm {seed}: each document exactly once", counts == [1] * 6 and {row(n).status for n in names} == {"In Tally"},
			f"{counts} {[row(n).status for n in names]}")


def test_discovery(w, sync):
	tally, p = fresh(w, sync)
	before, on = w.note(day=date(2026, 4, 30)), w.note(day=date(2026, 5, 1))
	opening, opening2 = w.note(kind="Opening Entry"), w.note(is_opening="Yes")
	draft, other, gone = w.note(docstatus=0), w.note(company=w.other), w.note()
	p.poll()
	frappe.db.set_value("Journal Entry", gone, "docstatus", 2)
	p.poll()
	p.poll()
	ok("find: before the start date", not row(before))
	ok("find: on the start date", row(on).status == "In Tally")
	ok("find: opening entries are not sent", row(opening).status == row(opening2).status == "Not sent")
	ok("find: draft, company not in the list, cancelled", not (row(draft) or row(other) or row(gone)))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "not_reached"))
	frappe.db.set_value("Journal Entry", name, "docstatus", 2)
	age(2)
	p.poll()
	p.poll()
	ok("find: cancelled while waiting is not sent", row(name).status == "Not sent" and not tally.vouchers)

	for label, change in {"type off": {"send_journal": 0}, "no start date": {"send_journal": 0, "journal_from": None}}.items():
		tally, p = fresh(w, sync, **change)
		name = w.note()
		p.poll()
		p.poll()
		p.poll()
		ok(f"find: {label}", not row(name))

	tally, p = fresh(w, sync)
	tally.companies = ["Somebody Else"]
	name = w.note()
	p.poll()
	p.poll()
	p.poll()
	ok("company: not open -> the entry waits", row(name).status == "Checking" and not p.handed)
	ok("company: the form names it", TALLY in frappe.db.get_single_value(SETTINGS, "last_tally_problem", cache=False))
	tally.companies.append(TALLY)
	age(11)
	p.poll()
	p.poll()
	p.poll()
	ok("company: opened -> it goes", row(name).status == "In Tally")
	frappe.db.set_value("TS Tally Sync Company", {"parent": SETTINGS}, "tally_company", "Renamed")
	tally.companies.append("Renamed")
	age(11)
	p.poll()
	p.poll()
	ok("company: renamed -> nothing is sent again", len(tally.vouchers) == 1)

	server_value = frappe.local.conf.get("ts_tally_allow_educational")
	frappe.local.conf["ts_tally_allow_educational"] = 0  # as on production
	tally, p = fresh(w, sync)
	tally.educational = True
	name = w.note()
	p.poll()
	p.poll()
	p.poll()
	ok("company: Educational mode sends nothing", not tally.vouchers and not p.handed)
	ok("company: and says so", "Educational" in frappe.db.get_single_value(SETTINGS, "last_tally_problem", cache=False))
	frappe.local.conf["ts_tally_allow_educational"] = 1
	try:
		age(11)
		for _i in range(3):
			p.poll()
		ok("company: a test server may allow Educational mode", row(name).status == "In Tally" and len(tally.vouchers) == 1, row(name))
	finally:
		frappe.local.conf["ts_tally_allow_educational"] = server_value

	tally, p = fresh(w, sync)
	bad = w.journal([(w.usd, 10, 0), (w.round, 0, 10)])
	good = w.note()
	p.poll()
	p.poll()
	p.poll()
	ok("hold: one bad document does not stop the next", row(bad).status == "Needs attention" and row(good).status == "In Tally")

	tally, p = fresh(w, sync)
	for _i in range(205):
		w.note()
	p.poll()
	p.poll()
	total = frappe.db.count(ENTRY)
	ok("find: 200 at a time", total == 200, total)
	ok("batch: 20 at a time, Tally asked first", len(p.handed) == 20 and all(m["id"].startswith("C:") for m in p.handed) and not tally.vouchers)
	age(1)
	p.poll()
	ok("find: the rest next time", frappe.db.count(ENTRY) == 205)


def test_gate(w, sync):
	tally, p = fresh(w, sync)
	name = w.note()
	for user in ("Guest", ACCOUNTS, MANAGER):
		frappe.set_user(user)
		refused(f"gate: next_batch refused for {user}", sync.next_batch, "1.0", MACHINE, error=frappe.PermissionError)
		refused(f"gate: report_result refused for {user}", sync.report_result, "x", "CO:x", "unknown", error=frappe.PermissionError)
	frappe.set_user(AGENT)
	for method in ("try_again", "mark_already_in_tally", "undo_already_in_tally"):
		refused(f"gate: {method} refused for the program", getattr(sync, method), "x", error=frappe.PermissionError)
	frappe.set_user("Administrator")
	for method in (sync.next_batch, sync.report_result, sync.try_again, sync.mark_already_in_tally, sync.undo_already_in_tally):
		ok(f"gate: {method.__name__} is POST only", frappe.allowed_http_methods_for_whitelisted_func[method] == ["POST"])
		ok(f"gate: {method.__name__} is not open to guests", method not in frappe.guest_methods)

	real = sync._gate  # with the gate taken out the refusal must vanish, or the tests above prove nothing
	sync._gate = lambda: None
	frappe.set_user(ACCOUNTS)
	try:
		ok("gate: control", sync.next_batch("1.0", MACHINE)["messages"])
	finally:
		sync._gate = real
		frappe.set_user("Administrator")

	tally, p = fresh(w, sync)
	for text, address, allowed in (("10.0.0.5", "10.0.0.5", 1), ("10.0.0.0/24, 1.2.3.4", "10.0.0.77", 1), ("10.0.0.5", "10.0.0.6", 0),
		("2001:db8::/32", "2001:db8::1", 1), ("10.0.0.5", "", 0), ("10.0.0.5", "10.0.0.5 evil", 0)):
		frappe.db.set_single_value(SETTINGS, "ip_allowlist", text)
		frappe.local.request_ip = address
		if allowed:
			ok(f"address: {address} in {text}", p.poll() is not None)
		else:
			refused(f"address: {address!r} not in {text}", p.poll, error=frappe.PermissionError)
			frappe.set_user("Administrator")
	frappe.local.request_ip = "127.0.0.1"

	tally, p = fresh(w, sync)
	stamp = lambda: frappe.db.sql("SELECT value FROM `tabSingles` WHERE doctype = %s AND field = 'modified'", SETTINGS)
	modified = stamp()
	for version in ("0.9", "", None, "x", "1", "1.0; drop"):
		ok(f"version {version!r} too old", p.poll(version=version)["note"] == "program too old")
	p.poll()
	ok("contact: computer recorded", frappe.db.get_single_value(SETTINGS, "machine", cache=False) == MACHINE)
	ok("contact: the form's own stamp is untouched", stamp() == modified and modified)
	p.lease = None
	Program(sync, tally, "OTHER\\x").poll()
	ok("contact: second program is named", "OTHER" in frappe.db.get_single_value(SETTINGS, "last_tally_problem", cache=False))
	tally, p = fresh(w, sync, enabled=0)
	batch = p.poll()
	ok("switch: off", batch["note"] == "switched off" and not batch["messages"] and batch["wait_seconds"] == 600)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "report_lost"))
	r = row(name)
	good = base64.b64encode(FakeTally.answer(created=1, vch=5)).decode()
	frappe.set_user(AGENT)
	for label, args in {
		"no lease": (None, f"V:{r.name}:1", "replied", 200, good), "no id": ("x", None, "replied", 200, good),
		"strange id": ("x", "V:' OR 1=1:1", "replied", 200, good), "unknown entry": ("x", "V:TSYNC-99-1:1", "replied", 200, good),
		"attempt of the future": ("x", f"V:{r.name}:7", "replied", 200, good), "no attempt": ("x", f"V:{r.name}", "replied", 200, good),
		"unknown outcome": ("x", f"V:{r.name}:1", "done", 200, good), "not base64": ("x", f"V:{r.name}:1", "replied", 200, "%%%"),
		"a list as reply": ("x", f"V:{r.name}:1", "replied", 200, [1]),
	}.items():
		refused(f"report: {label}", sync.report_result, *args, error=frappe.ValidationError)
	limit, sync.MAX_REPLY = sync.MAX_REPLY, 10
	refused("report: too large", sync.report_result, p.lease, f"V:{r.name}:1", "replied", 200, good, error=frappe.ValidationError)
	sync.MAX_REPLY = limit
	ok("report: nothing above changed the entry", row(name).status == "Sending")
	sync.report_result(p.lease, f"V:{r.name}:1", "replied", 500, good)
	frappe.set_user("Administrator")
	ok("report: a server error is not an answer", row(name).status == "Checking")


def test_desk(w, sync):
	tally, p = fresh(w, sync)
	held = w.journal([(w.usd, 10, 0), (w.round, 0, 10)])
	sending = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "report_lost"))
	entry, busy = row(held).name, row(sending).name
	for user in (ACCOUNTS, "Guest"):
		frappe.set_user(user)
		refused(f"desk: {user} cannot press Try again", sync.try_again, entry, error=frappe.PermissionError)
		refused(f"desk: {user} cannot mark", sync.mark_already_in_tally, entry, "a note", error=frappe.PermissionError)
	frappe.set_user(MANAGER)
	refused("desk: no mark while sending", sync.mark_already_in_tally, busy, "a note")
	refused("desk: no Try again while sending", sync.try_again, busy)
	refused("desk: undo only on a marked row", sync.undo_already_in_tally, entry, "a note")
	refused("desk: note needed", sync.mark_already_in_tally, entry, " ")
	refused("desk: unknown entry", sync.try_again, "nope", error=frappe.DoesNotExistError)
	sync.mark_already_in_tally(entry, "typed by hand")
	r = row(held)
	ok("desk: who, when, why", r.marked_by == MANAGER and r.marked_on and r.mark_note == "typed by hand" and r.status == "Already in Tally")
	doc = frappe.get_doc(ENTRY, entry)
	doc.status = "Ready"
	refused("rows: a manager cannot save one", doc.save, error=frappe.PermissionError)
	refused("rows: nor delete one", frappe.delete_doc, ENTRY, entry)
	frappe.set_user("Administrator")
	doc = frappe.get_doc(ENTRY, entry)
	doc.status = "Ready"
	refused("rows: not even Administrator saves one", doc.save)
	refused("rows: nor deletes one", frappe.delete_doc, ENTRY, entry)
	refused("rows: nor adds one", frappe.get_doc({"doctype": ENTRY, "reference_name": "x"}).insert)
	for user, read, write in ((ACCOUNTS, 1, 0), (MANAGER, 1, 1), (AGENT, 0, 0), ("Guest", 0, 0)):
		ok(f"rights: {user} on Settings", (bool(frappe.has_permission(SETTINGS, "read", user=user)), bool(frappe.has_permission(SETTINGS, "write", user=user))) == (bool(read), bool(write)))
		ok(f"rights: {user} on entries", bool(frappe.has_permission(ENTRY, "read", user=user)) == bool(read))
		for right in ("write", "create", "delete"):
			ok(f"rights: {user} cannot {right} entries", not frappe.has_permission(ENTRY, right, user=user))
	from trustbit_ethanol.ts_gate_entry import ts_confidential_po as conf
	allowed = set(conf._ALLOW_ROLES["Purchase Invoice"]) | set(conf._ADMIN_ROLES)
	for dt in (SETTINGS, ENTRY):
		ok(f"rights: every reader of {dt} may see grain invoices", {x.role for x in frappe.get_meta(dt).permissions} <= allowed)


def test_settings(w, sync):
	tally, p = fresh(w, sync)
	p.poll()
	frappe.set_user(MANAGER)
	doc = frappe.get_doc(SETTINGS)
	doc.update({"open_companies": "Fake", "machine": "fake", "lease": "", "tally_reachable": 0})
	doc.save()
	frappe.set_user("Administrator")
	doc.reload()
	doc.open_companies = "Fake"
	doc.save()
	ok("settings: a save cannot fake the computer's state", frappe.db.get_single_value(SETTINGS, "open_companies", cache=False) == TALLY)
	ok("settings: machine kept", frappe.db.get_single_value(SETTINGS, "machine", cache=False) == MACHINE)

	def change(**values):
		rows = values.pop("rows", None)
		doc = frappe.get_doc(SETTINGS)
		doc.update(values)
		for r in rows or []:
			doc.append("companies", r)
		doc.save()
		return doc

	refused("settings: company twice", change, rows=[{"company": w.company, "tally_company": "Z"}])
	refused("settings: one Tally company for two", change, rows=[{"company": w.other, "tally_company": TALLY.lower()}])
	refused("settings: blank Tally name", change, rows=[{"company": w.other, "tally_company": "  "}])
	refused("settings: bad address", change, ip_allowlist="10.0.0.5\nhello")
	refused("settings: journals without a date", change, journal_from=None)
	refused("settings: on without a company", change, companies=[])
	doc = change(rows=[{"company": w.other, "tally_company": "  Other \n Co "}])
	ok("settings: name trimmed", doc.companies[1].tally_company == "Other Co")
	meta = frappe.get_meta(SETTINGS)
	ok("settings: no field has a default", not [f.fieldname for f in meta.fields if f.default])
	ok("settings: changes are tracked", meta.track_changes)


def test_fixes(w, sync):
	"""Points from the review of 15 Dec."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as x
	tally, p = fresh(w, sync)
	tally.vouchers.append({"id": 77, "company": TALLY, "number": None, "date": "", "type": "Journal", "remote": "", "ledgers": []})
	name = w.note()
	tally.vouchers[0]["number"] = name
	p.poll()
	p.poll()
	ok("first: a journal already in Tally (Excel) is found, not sent", row(name).status == "In Tally" and row(name).tally_voucher_id == "77"
		and len(tally.vouchers) == 1, row(name))
	other = w.note()
	age(1)
	p.poll()
	ok("first: a new journal is asked about first", row(other).status in ("Checking", "Ready") and not tally.vouchers[1:])
	p.poll()
	ok("first: then sent once", row(other).status == "In Tally" and len(tally.vouchers) == 2)

	frappe.set_user(AGENT)
	refused("report: attempt 0 of a voucher is not a report", p.report, f"V:{row(other).name}:0", "replied",
		FakeTally.answer(created=1, vch=5))
	frappe.set_user("Administrator")

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	second = Program(sync, tally, "OTHER\\y")
	batch = second.poll()
	ok("second program: gets no work", not batch["messages"] and batch["note"] == "another program is active")
	ok("second program: the first stays recorded", frappe.db.get_single_value(SETTINGS, "machine", cache=False) == MACHINE)
	p.poll()
	p.poll()
	ok("second program: the first goes on", row(name).status == "In Tally" and len(tally.vouchers) == 1)

	bad = b"<RESPONSE>" + b"<LINEERROR>" * 250 + b"e" * 3_000_000 + b"</LINEERROR>" * 250 + b"<CREATED>0</CREATED></RESPONSE>"
	import time
	start = time.time()
	got = x.read_import_answer(bad)
	ok("reply: deep error lines are read in bounded time", time.time() - start < 5 and len(got["error"]) <= 500, time.time() - start)
	got = x.read_import_answer(FakeTally.answer(created=1, vch=0).replace(b"<LASTVCHID>0", b"<LASTVCHID>&lt;b&gt;9"))
	ok("reply: no angle brackets kept from Tally", "<" not in got["voucher_id"] and ">" not in got["voucher_id"], got["voucher_id"])

	# second review: start date moved, company changed during a check, letter case, late "not reached"
	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	frappe.db.set_single_value(SETTINGS, "journal_from", date(2026, 6, 1))
	p.poll()
	ok("start moved later: an older journal found before is not sent", row(name).status == "Not sent" and not tally.vouchers, row(name))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll(only("C:", "report_lost"))
	ok("company changed: the entry is being checked", row(name).status == "Checking")
	frappe.db.set_value("TS Tally Sync Company", {"parent": SETTINGS}, "tally_company", "Moved")
	tally.companies.append("Moved")
	age(11)
	p.poll()
	p.poll()
	ok("company changed during a check: stops for a person", row(name).status == "Needs attention" and row(name).possible_copy
		and not tally.vouchers, row(name))
	sync.mark_already_in_tally(row(name).name, "looked in the old company")
	sync.undo_already_in_tally(row(name).name, "not there, send to Moved")
	age(11)
	for _i in range(3):
		p.poll()
	ok("company changed: after the person's undo it goes to the new company once",
		row(name).status == "In Tally" and [v["company"] for v in tally.vouchers] == ["Moved"], row(name))

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll(only("C:", "refused_by_pc"))
	ok("first check refused by the computer: says so, keeps waiting", row(name).status == "Checking"
		and "may not read" in row(name).reason and not tally.vouchers, row(name))

	got = x.read_found(FakeTally([TALLY]).post(x.find_message(TALLY, "jv-1", "u", DAY)), "JV-1", "u")
	t = FakeTally([TALLY])
	t.vouchers.append({"id": 5, "company": TALLY, "number": "jv-1", "date": "", "type": "Journal", "remote": "", "ledgers": []})
	ok("search: letter case does not matter", x.read_found(t.post(x.find_message(TALLY, "jv-1", "u", DAY)), "JV-1", "u") == ["5"])

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	p.poll(only("V", "report_lost"))
	p.poll()
	r = row(name)
	frappe.set_user(AGENT)
	p.report(f"V:{r.name}:1", "not_reached", lease="old")
	frappe.set_user("Administrator")
	ok("late 'not reached' does not mark Tally down", cint(frappe.db.get_single_value(SETTINGS, "tally_reachable", cache=False)) == 1)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll(only("C:", "report_lost"))
	sync.mark_already_in_tally(row(name).name, "typed by hand")
	p.poll()
	p.poll()
	ok("Already in Tally can be pressed while checking", row(name).status == "Already in Tally" and not tally.vouchers)

	tally, p = fresh(w, sync)
	name = w.note()
	p.poll()
	p.poll()
	ok("company changed before sending: the entry is Ready", row(name).status == "Ready")
	frappe.db.set_value("TS Tally Sync Company", {"parent": SETTINGS}, "tally_company", "Moved")
	tally.companies.append("Moved")
	age(11)
	p.poll()
	p.poll()
	ok("company changed before sending: stops for a person", row(name).status == "Needs attention" and row(name).possible_copy
		and not tally.vouchers, row(name))

	import time
	start = time.time()
	x.read_import_answer(b" " * 300_000 + b"x")
	x.read_companies(b" " * 300_000 + b"x")
	ok("reply: leading spaces are read in bounded time", time.time() - start < 2, time.time() - start)


# ------------------------------------------------- step 2: names and purchase invoices
MAPS, MASTERS = "TS Tally Name Map", "TS Tally Master"


def shop(w):
	"""Items, a unit, item groups and accounts of the test company, made once."""
	if getattr(w, "maize", None):
		return
	w.top = w._plain("Item Group", f"TGrp {w.abbr}", item_group_name=f"TGrp {w.abbr}", parent_item_group="All Item Groups", is_group=1)
	w.group = w._plain("Item Group", f"TGrp Maize {w.abbr}", item_group_name=f"TGrp Maize {w.abbr}", parent_item_group=w.top)
	w.kg = w._plain("UOM", f"Kg{w.abbr}", uom_name=f"Kg{w.abbr}")
	w.maize = w._plain("Item", f"TIT-{w.abbr}-1", item_code=f"TIT-{w.abbr}-1", item_name=f"Maize Yellow {w.abbr}",
		item_group=w.group, stock_uom=w.kg, is_stock_item=1)
	w.loading = w._plain("Item", f"TIT-{w.abbr}-2", item_code=f"TIT-{w.abbr}-2", item_name=f"Loading {w.abbr}",
		item_group=w.group, stock_uom=w.kg, is_stock_item=0)
	w.freight, w.gst = w._account("Freight Inward", "", "Expense"), w._account("Input CGST", "Tax", "Asset")
	w.tds, w.cartage = w._account("TDS Payable", "Tax", "Liability"), w._account("Cartage", "", "Expense")
	frappe.db.set_value("Company", w.company, "round_off_account", w.round)


def invoice(w, items, taxes=(), day=DAY, docstatus=1, name=None, rounded=None, **values):
	"""items: (item, qty, amount); taxes: (account, Add/Deduct, amount, category)."""
	shop(w)
	w.number += 1
	name = name or f"TPI-{w.abbr}-{w.number:04d}"
	total = round(sum(a for _i, _q, a in items) + sum(a if s == "Add" else -a for _x, s, a, c in taxes if c != "Valuation"), 2)
	doc = frappe.get_doc({"doctype": "Purchase Invoice", "company": w.company, "supplier": w.supplier, "supplier_name": NASTY,
		"posting_date": day, "currency": "INR", "bill_no": f"INV/{w.number}", "bill_date": day, "base_grand_total": total,
		"base_rounded_total": round(total) if rounded is None else rounded, "is_opening": "No", "is_return": 0, "is_paid": 0,
		"remarks": "maize\nload", **values})
	doc.name, doc.docstatus = name, docstatus
	doc.db_insert()
	for item, qty, amount in items:
		row = doc.append("items", {"item_code": item, "item_name": frappe.db.get_value("Item", item, "item_name"), "item_group": w.group,
			"stock_qty": qty, "qty": qty, "stock_uom": w.kg, "uom": w.kg, "base_net_amount": amount, "expense_account": w.freight})
		row.update({"name": frappe.generate_hash(length=10), "docstatus": docstatus})
		row.db_insert()
	for account, sign, amount, category in taxes:
		row = doc.append("taxes", {"account_head": account, "add_deduct_tax": sign, "base_tax_amount_after_discount_amount": amount,
			"category": category, "charge_type": "Actual", "description": "x"})
		row.update({"name": frappe.generate_hash(length=10), "docstatus": docstatus})
		row.db_insert()
	return name


def confirm(w, doctype, name, tally_name):
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	n.save_map(TALLY, doctype, name, "Confirmed", tally_name)


def balance(got):
	return round(sum(x["debit"] - x["credit"] for x in got["lines"]) + sum(x["amount"] for x in got["inventory"]), 2)


def lists(w, tally=None):
	"""Tally's book: the groups, the test company's own ledgers, one item and the unit."""
	return {
		"GROUP": [("Sundry Creditors", "Primary", "", ""), ("Local Creditors", "Sundry Creditors", "", ""), ("Indirect Expenses", "Primary", "", "")],
		"LEDGER": [("Maize Claim & Shortage", "Indirect Expenses", "", ""), ("Round Off", "Indirect Expenses", "", ""),
			("Freight Inward", "Indirect Expenses", "", ""), ("Input CGST", "Duties & Taxes", "", ""), ("TDS Payable", "Duties & Taxes", "", ""),
			("Purchase Maize", "Purchase Accounts", "", ""), ("HDFC", "Bank Accounts", "", ""), ("Cash", "Cash-in-Hand", "", "")],
		"STOCKITEM": [], "UNIT": [], "GODOWN": [("Main Location", "", "", "")],
	}


def test_invoice_builder(w, v):
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	shop(w)
	build = lambda name: v.build_purchase_invoice(name, TALLY)
	plain_pi = invoice(w, [(w.maize, 1000, 21000.0), (w.loading, 1, 500.0)],
		[(w.gst, "Add", 1050.0, "Total"), (w.tds, "Deduct", 21.0, "Total"), (w.cartage, "Add", 300.0, "Valuation")], bill_no="INV/77")
	try:
		build(plain_pi)
		ok("invoice: waits for the item group's purchase ledger", False)
	except v.Wait as wait:
		ok("invoice: waits for the item group's purchase ledger", w.group in str(wait), str(wait))
	ok("invoice: the item group is listed for a person", frappe.db.get_value(MAPS, {"erp_name": w.group, "tally_company": TALLY}, "status") == "Needs a person")
	confirm(w, "Item Group", w.top, "Purchase Maize")
	got = build(plain_pi)
	party = got["lines"][0]
	ok("invoice: party first, credit, bill by supplier bill no", party["is_party"] and party["credit"] == 22529 and party["bill"] == "INV/77", party)
	ok("invoice: the parent group's ledger covers the sub-group", got["inventory"][0]["ledger"] == "Purchase Maize")
	ok("invoice: item, unit, quantity, godown", (got["inventory"][0]["item"], got["inventory"][0]["unit"], got["inventory"][0]["qty"],
		got["inventory"][0]["godown"]) == (f"Maize Yellow {w.abbr}", w.kg, 1000, "Main Location"))
	ledgers = {x["ledger"]: (x["debit"], x["credit"]) for x in got["lines"][1:]}
	ok("invoice: service line to its expense ledger", ledgers.get("Freight Inward") == (500.0, 0.0), ledgers)
	ok("invoice: GST debit, TDS credit", ledgers.get("Input CGST") == (1050.0, 0.0) and ledgers.get("TDS Payable") == (0.0, 21.0), ledgers)
	ok("invoice: a Valuation charge is not a line", "Cartage" not in ledgers)
	ok("invoice: rounding to the Round Off ledger", ledgers.get("Round Off") == (0.0, 0.0) or "Round Off" not in ledgers, ledgers)
	ok("invoice: balances to the paisa", balance(got) == 0, balance(got))
	ok("invoice: header", (got["voucher_type"], got["number"], got["reference"], got["date"], got["narration"])
		== ("Purchase", plain_pi, "INV/77", DAY, "maize; load"))
	odd = build(invoice(w, [(w.maize, 3, 100.33)], [(w.gst, "Add", 5.02, "Total")], rounded=105))
	ledgers = {x["ledger"]: (x["debit"], x["credit"]) for x in odd["lines"][1:]}
	ok("invoice: 0.35 rounded down goes to Round Off as a credit", ledgers.get("Round Off") == (0.0, 0.35) and balance(odd) == 0, ledgers)
	up = build(invoice(w, [(w.maize, 3, 100.6)], rounded=101))
	ok("invoice: 0.40 rounded up is a debit", {x["ledger"]: x["debit"] for x in up["lines"][1:]}.get("Round Off") == 0.4 and balance(up) == 0)
	none = build(invoice(w, [(w.maize, 3, 100.6)], rounded=0))
	ok("invoice: no rounded total uses the grand total", none["lines"][0]["credit"] == 100.6 and balance(none) == 0)
	off = build(invoice(w, [(w.maize, 3, 100.6)], rounded=101, disable_rounded_total=1))
	ok("invoice: rounding switched off uses the grand total", off["lines"][0]["credit"] == 100.6)
	refused("invoice: more than 1 rupee apart is held", build, invoice(w, [(w.maize, 3, 100.0)], rounded=102), error=v.Hold)
	refused("invoice: foreign currency held", build, invoice(w, [(w.maize, 3, 100.0)], currency="USD"), error=v.Hold)
	refused("invoice: paid at purchase held", build, invoice(w, [(w.maize, 3, 100.0)], is_paid=1), error=v.Hold)
	refused("invoice: amount without quantity held", build, invoice(w, [(w.maize, 0, 100.0)]), error=v.Hold)
	no_bill = build(invoice(w, [(w.maize, 1, 10.0)], bill_no="", bill_date=None))
	ok("invoice: without a supplier bill the ERP number is the bill", no_bill["lines"][0]["bill"] == no_bill["number"] and not no_bill["reference_date"])
	zero_line = build(invoice(w, [(w.maize, 1, 10.0), (w.loading, 1, 0.0)]))
	ok("invoice: a zero line is left out", len(zero_line["inventory"]) == 1 and len(zero_line["lines"]) == 1)
	frappe.db.set_value("Company", w.company, "round_off_account", None)
	refused("invoice: rounding without a Round Off account held", build, invoice(w, [(w.maize, 3, 100.6)], rounded=101), error=v.Hold)
	frappe.db.set_value("Company", w.company, "round_off_account", w.round)
	body = v.names_.xml.voucher_message(got)
	from lxml import etree
	tree = etree.fromstring(body)
	ok("invoice xml: invoice view and ISINVOICE", tree.find(".//VOUCHER").get("OBJVIEW") == "Invoice Voucher View" and tree.findtext(".//ISINVOICE") == "Yes")
	ok("invoice xml: one item line, quantity and rate", tree.findtext(".//ALLINVENTORYENTRIES.LIST/ACTUALQTY") == f"1000 {w.kg}"
		and tree.findtext(".//ALLINVENTORYENTRIES.LIST/RATE") == f"21/{w.kg}")
	ok("invoice xml: godown and purchase ledger", tree.findtext(".//BATCHALLOCATIONS.LIST/GODOWNNAME") == "Main Location"
		and tree.findtext(".//ACCOUNTINGALLOCATIONS.LIST/LEDGERNAME") == "Purchase Maize")
	ok("invoice xml: bill allocation New Ref", tree.findtext(".//BILLALLOCATIONS.LIST/BILLTYPE") == "New Ref"
		and tree.findtext(".//BILLALLOCATIONS.LIST/AMOUNT") == "22529.00")
	ok("invoice xml: supplier bill number and date", tree.findtext(".//REFERENCE") == "INV/77" and tree.findtext(".//REFERENCEDATE") == "20260502")
	top = sum(float(a.text) for a in tree.iter("AMOUNT") if a.getparent().tag in ("LEDGERENTRIES.LIST", "ALLINVENTORYENTRIES.LIST"))
	ok("invoice xml: ledger lines in the tag Tally reads in an item invoice", len(tree.findall(".//LEDGERENTRIES.LIST")) == len(got["lines"])
		and not tree.findall(".//ALLLEDGERENTRIES.LIST"))
	ok("invoice xml: the amounts add up to 0", abs(top) < 0.001, top)
	ok("invoice xml: the party name stays text", tree.findtext(".//PARTYLEDGERNAME") == v.names_.xml.clean(NASTY)
		and len(tree.findall(".//LEDGER")) == 0)
	journal = v.names_.xml.voucher_message(v.build_journal(w.note(), TALLY)).decode()
	ok("journal xml: unchanged by step 2", "ISINVOICE" not in journal and "Accounting Voucher View" in journal and "REFERENCEDATE" not in journal
		and "BILLALLOCATIONS" not in journal)
	ok("names: before any list, ERP's names are used", n.Names(w.company, TALLY).get("Account", w.claim, "Maize Claim & Shortage") == "Maize Claim & Shortage")


def test_names(w, sync, v):
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as x
	shop(w)
	book = lists(w)
	stub = FakeTally([TALLY], masters=book)
	for kind, (tag, _f) in x.LISTS.items():
		rows = x.read_list(stub.post(x.list_message(TALLY, kind)), kind)
		ok(f"lists: {kind} read", rows is not None and len(rows) == len(book[tag]), rows)
		n.store_list(TALLY, kind, rows)
	whole = stub.post(x.list_message(TALLY, "Ledger"))
	broken = whole.replace(b'<LEDGER NAME="Round Off">', b'<LEDGER NAME="Round "Off">', 1)
	ok("lists: a list with a damaged row is not a list", broken != whole and x.read_list(broken, "Ledger") is None)
	ok("lists: a UTF-16 list is read whole", len(x.read_list(b"\xff\xfe" + whole.decode().encode("utf-16-le"), "Ledger") or []) == len(book["LEDGER"]))
	ok("lists: a cut-off list is not a list", x.read_list(stub.post(x.list_message(TALLY, "Ledger"))[:-40], "Ledger") is None)
	ok("lists: parent kept", frappe.db.get_value(MASTERS, {"tally_company": TALLY, "master_name": "Local Creditors"}, "parent_name") == "Sundry Creditors")
	names = n.Names(w.company, TALLY)
	ok("names: exact match", names.get("Account", w.claim, "maize claim &  shortage") == "Maize Claim & Shortage" and not names.missing)
	ok("names: the match is kept", frappe.db.get_value(MAPS, {"erp_name": w.claim}, "status") == "Matched")
	ok("names: an account Tally lacks waits", names.get("Account", w.cartage, "Cartage") is None and "Cartage" in names.missing[-1])
	refused("names: done() names what is missing", names.done, error=n.Wait)
	frappe.db.set_single_value(SETTINGS, "erp_may_create", 0)
	names = n.Names(w.company, TALLY)
	ok("names: supplier missing, ERP may not create", names.get("Supplier", w.supplier, NASTY) is None
		and frappe.db.get_value(MAPS, {"erp_name": w.supplier}, "status") == "Not in Tally" and not frappe.db.exists(ENTRY, {"reference_name": w.supplier}))
	frappe.db.set_single_value(SETTINGS, "erp_may_create", 1)
	names = n.Names(w.company, TALLY)
	ok("names: supplier missing, ERP creates it", names.get("Supplier", w.supplier, NASTY) is None
		and frappe.db.get_value(MAPS, {"erp_name": w.supplier}, "status") == "ERP creates it"
		and frappe.db.get_value(ENTRY, {"reference_name": w.supplier}, "status") == "Ready")
	names.get("Supplier", w.supplier, NASTY)
	ok("names: one creation entry, however often asked", frappe.db.count(ENTRY, {"reference_name": w.supplier}) == 1)
	ok("names: an account is never created", names.get("Account", w.cartage, "Cartage") is None
		and not frappe.db.exists(ENTRY, {"reference_name": w.cartage}))
	other = w._plain("Supplier", f"Sup2 {w.abbr}", supplier_name="Round Off")
	ok("names: a supplier named like an expense ledger needs a person", n.Names(w.company, TALLY).get("Supplier", other, "Round Off") is None
		and frappe.db.get_value(MAPS, {"erp_name": other}, "status") == "Needs a person")
	book["LEDGER"] += [("Sharma Traders", "Local Creditors", "", ""), ("Gupta & Co", "Sundry Creditors", "", ""), ("Gupta & Co.", "Local Creditors", "", "")]
	n.store_list(TALLY, "Ledger", x.read_list(stub.post(x.list_message(TALLY, "Ledger")), "Ledger"))
	sharma = w._plain("Supplier", f"Sup3 {w.abbr}", supplier_name="SHARMA  traders")
	ok("names: supplier in a sub-group of Sundry Creditors matched", n.Names(w.company, TALLY).get("Supplier", sharma, "SHARMA  traders") == "Sharma Traders")
	near = w._plain("Supplier", f"Sup4 {w.abbr}", supplier_name="Sharma-Traders")
	ok("names: a near name is only suggested", n.Names(w.company, TALLY).get("Supplier", near, "Sharma-Traders") is None
		and frappe.db.get_value(MAPS, {"erp_name": near}, ["status", "tally_name"]) == ("Suggested", "Sharma Traders")
		and not frappe.db.exists(ENTRY, {"reference_name": near}))
	gupta = w._plain("Supplier", f"Sup5 {w.abbr}", supplier_name="Gupta Co")
	ok("names: two near names, a person chooses, nothing is created", n.Names(w.company, TALLY).get("Supplier", gupta, "Gupta Co") is None
		and frappe.db.get_value(MAPS, {"erp_name": gupta}, "status") == "Needs a person" and not frappe.db.exists(ENTRY, {"reference_name": gupta}))
	exact = w._plain("Supplier", f"Sup8 {w.abbr}", supplier_name="Gupta & Co")
	ok("names: an exact name wins over a near one", n.Names(w.company, TALLY).get("Supplier", exact, "Gupta & Co") == "Gupta & Co")
	book["LEDGER"] += [("Twin", "Sundry Creditors", "", ""), ("twin", "Local Creditors", "", "")]
	n.store_list(TALLY, "Ledger", x.read_list(stub.post(x.list_message(TALLY, "Ledger")), "Ledger"))
	twin = w._plain("Supplier", f"Sup6 {w.abbr}", supplier_name="Twin")
	ok("names: two ledgers of one name need a person", n.Names(w.company, TALLY).get("Supplier", twin, "Twin") is None
		and frappe.db.get_value(MAPS, {"erp_name": twin}, "status") == "Needs a person")
	if frappe.get_meta("Supplier").has_field("gstin"):
		book["LEDGER"].append(("Verma Agro (Indore)", "Sundry Creditors", "23AAAAA0000A1Z5", ""))
		n.store_list(TALLY, "Ledger", x.read_list(stub.post(x.list_message(TALLY, "Ledger")), "Ledger"))
		verma = w._plain("Supplier", f"Sup7 {w.abbr}", supplier_name="Verma Agro", gstin="23aaaaa0000a1z5")
		ok("names: matched by a unique GSTIN", n.Names(w.company, TALLY).get("Supplier", verma, "Verma Agro") == "Verma Agro (Indore)")
	ok("names: settled rows are kept when the list is read again", frappe.db.get_value(MAPS, {"erp_name": w.group}, "status") == "Needs a person"
		and frappe.db.get_value(MAPS, {"erp_name": w.top}, "status") == "Confirmed")
	ok("names: automatic matches are made again after a new list", frappe.db.get_value(MAPS, {"erp_name": w.claim}, "status") is None)
	unit = n.master_for("UOM", w.kg, w.company, TALLY)
	ok("masters: unit", unit[0] == "Unit" and unit[1] == w.kg and ("ISSIMPLEUNIT", "Yes") in unit[2])
	try:
		n.master_for("Item", w.maize, w.company, TALLY)
		ok("masters: an item waits for its unit", False)
	except n.Wait:
		ok("masters: an item waits for its unit", True)
	ok("masters: the unit is queued for creation", frappe.db.get_value(ENTRY, {"reference_name": w.kg}, "status") == "Ready")
	confirm(w, "UOM", w.kg, w.kg)
	item = n.master_for("Item", w.maize, w.company, TALLY)
	ok("masters: item with its unit", item[:2] == ("Stock Item", f"Maize Yellow {w.abbr}") and ("BASEUNITS", w.kg) in item[2])
	supplier = n.master_for("Supplier", w.supplier, w.company, TALLY)
	ok("masters: supplier under Sundry Creditors, bill by bill", ("PARENT", "Sundry Creditors") in supplier[2] and ("ISBILLWISEON", "Yes") in supplier[2])
	ok("masters: a name with < > is the same here and in Tally", "<" not in supplier[1] and supplier[1] == x.plain(x.clean(NASTY)))
	body = x.master_message(TALLY, "Ledger", supplier[1], supplier[2])
	from lxml import etree
	tree = etree.fromstring(body)
	ok("masters xml: one ledger, name as text", len(tree.findall(".//LEDGER")) == 1 and tree.find(".//LEDGER").get("NAME") == supplier[1]
		and tree.findtext(".//HEADER/ID") == "All Masters")
	ok("masters xml: create only", tree.find(".//LEDGER").get("ACTION") == "Create")
	ok("masters xml: unit has a plain NAME", b"<UNIT NAME=" in x.master_message(TALLY, "Unit", "Kg", unit[2]) and b"NAME.LIST" not in x.master_message(TALLY, "Unit", "Kg", unit[2]))
	twin_item = w._plain("Item", f"TIT-{w.abbr}-3", item_code=f"TIT-{w.abbr}-3", item_name=f"Maize Yellow {w.abbr}", item_group=w.group, stock_uom=w.kg, is_stock_item=1)
	ok("masters: two ERP items of one name use the code", n.master_for("Item", twin_item, w.company, TALLY)[1] == twin_item)
	frappe.db.delete("Item", twin_item)


def pi_world(w, sync, **kw):
	"""Sync on for invoices, and a Tally with lists."""
	tally, p = fresh(w, sync, **{"send_purchase_invoice": 1, "purchase_invoice_from": date(2026, 5, 1), "erp_may_create": 1, **kw})
	frappe.db.delete(MAPS)
	frappe.db.delete(MASTERS)
	frappe.db.delete("Purchase Invoice", {"name": ("like", f"TPI-{w.abbr}-%")})
	tally.masters = lists(w)
	tally.ledgers = [m[0] for m in tally.masters["LEDGER"]]
	confirm(w, "Item Group", w.top, "Purchase Maize")
	return tally, p


def read_lists(p, sync):
	frappe.set_user(MANAGER)
	sync.read_tally_lists()
	frappe.set_user("Administrator")
	for _turn in range(6):  # a round in progress or a companies check may come first
		batch = p.poll()
		if any(m["id"].startswith("L:") for m in batch["messages"]):
			return batch
		age(1)
	ok("test setup: Tally's lists were read", False)
	return batch


def until_quiet(p, rounds=12, fault=lambda m: None):
	for _turn in range(rounds):
		p.poll(fault)
		age(3)


def test_invoice_flow(w, sync):
	shop(w)
	tally, p = pi_world(w, sync)
	batch = read_lists(p, sync)
	ok("flow: lists asked for and read", len(batch["messages"]) == 5 and all(m["id"].startswith("L:") for m in batch["messages"]))
	ok("flow: lists kept", frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"}) == len(tally.masters["LEDGER"])
		and frappe.db.get_single_value(SETTINGS, "lists_read_at"))
	ok("flow: the request is done", not single("lists_requested_at"))
	name = invoice(w, [(w.maize, 10, 210.0)], [(w.gst, "Add", 10.5, "Total")], rounded=221)
	ret = invoice(w, [(w.maize, -1, -21.0)], is_return=1)
	opening = invoice(w, [(w.maize, 1, 21.0)], is_opening="Yes")
	zero = invoice(w, [(w.maize, 1, 0.0)])
	early = invoice(w, [(w.maize, 1, 21.0)], day=date(2026, 4, 30))
	draft = invoice(w, [(w.maize, 1, 21.0)], docstatus=0)
	age(1)
	p.poll()
	ok("flow: return, opening and zero invoices are not sent", [row(n).status for n in (ret, opening, zero)] == ["Not sent"] * 3)
	ok("flow: early and draft invoices are not picked up", not row(early) and not row(draft))
	ok("flow: a new invoice is asked about first", row(name).status in ("Checking", "Ready") and not tally.vouchers)
	until_quiet(p)
	made = [m for m in tally.made]
	ok("flow: supplier, unit and item made in Tally, unit before item",
		[t for t, _n in made] == ["LEDGER", "UNIT", "STOCKITEM"] or [t for t, _n in made] == ["UNIT", "LEDGER", "STOCKITEM"], made)
	ok("flow: the invoice is in Tally once", row(name).status == "In Tally" and sum(v["number"] == name for v in tally.vouchers) == 1,
		(row(name).status, row(name).reason))
	ok("flow: master entries are In Tally with their names", {row(w.supplier).status, row(w.kg).status, row(w.maize).status} == {"In Tally"}
		and row(w.maize).tally_name == f"Maize Yellow {w.abbr}")
	ok("flow: names remembered as made by ERP", frappe.db.get_value(MAPS, {"erp_name": w.maize, "tally_company": TALLY}, "status") == "Created by ERP")
	ok("flow: the made master joins the list", frappe.db.exists(MASTERS, {"tally_company": TALLY, "kind": "Stock Item", "master_name": f"Maize Yellow {w.abbr}"}))
	second = invoice(w, [(w.maize, 5, 105.0)], rounded=105)
	until_quiet(p, 6)
	ok("flow: the next invoice needs no new master", row(second).status == "In Tally" and len(tally.made) == 3)
	until_quiet(p, 6)
	ok("flow: nothing is sent twice", len(tally.vouchers) == 2 and len(tally.made) == 3)
	journal = w.note()
	until_quiet(p, 4)
	ok("flow: a journal whose ledgers are listed goes after the lists", row(journal).status == "In Tally")

	tally, p = pi_world(w, sync, erp_may_create=0)
	read_lists(p, sync)
	name = invoice(w, [(w.maize, 10, 210.0)], rounded=210)
	until_quiet(p, 4)
	r = row(name)
	ok("flow: without ERP creating, the invoice waits and says why", r.status == "Waiting" and "Maize Yellow" in r.reason and not tally.made, r.reason)
	frappe.set_user(MANAGER)
	for erp in (w.maize, w.kg):
		m = frappe.get_doc(MAPS, frappe.db.get_value(MAPS, {"erp_name": erp, "tally_company": TALLY}))
		m.tally_name = "Round Off"
		refused(f"names form: a {m.erp_doctype} cannot take a name of another kind", m.save, error=frappe.ValidationError)
	frappe.set_user("Administrator")
	tally.masters["STOCKITEM"].append((f"MAIZE YELLOW {w.abbr}", "Primary", "", w.kg))
	tally.masters["UNIT"].append((w.kg, "", "", ""))
	tally.masters["LEDGER"].append(("Sharma Supplier", "Sundry Creditors", "", ""))
	tally.ledgers.append("Sharma Supplier")
	read_lists(p, sync)
	frappe.set_user(MANAGER)
	m = frappe.get_doc(MAPS, frappe.db.get_value(MAPS, {"erp_name": w.supplier, "tally_company": TALLY}))
	m.tally_name, m.erp_name, m.tally_company, m.kind = "sharma supplier", f"Sup2 {w.abbr}", "Elsewhere", "Unit"
	m.save()
	m.reload()
	ok("names form: a person's choice is confirmed in Tally's spelling", (m.status, m.tally_name) == ("Confirmed", "Sharma Supplier"))
	ok("names form: only the name can change", (m.erp_name, m.tally_company, m.kind) == (w.supplier, TALLY, "Ledger"))
	frappe.set_user("Administrator")
	until_quiet(p, 6)
	r = row(name)
	ok("flow: after the person chose, the invoice goes, item and unit matched from the new list", r.status == "In Tally"
		and tally.vouchers[-1]["ledgers"][0] == "Sharma Supplier" and not tally.made, (r.status, r.reason))


def test_master_answers(w, sync):
	shop(w)
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	tally.masters["LEDGER"].append((NASTY.replace("<", "(").replace(">", ")"), "Sundry Debtors", "", ""))
	name = invoice(w, [(w.loading, 1, 50.0)], rounded=50)
	until_quiet(p, 4)
	s = row(w.supplier)
	ok("master: Tally already has the name, a person decides", s.status == "Needs attention" and "already has" in s.reason, s.reason)
	ok("master: the invoice waits meanwhile", row(name).status == "Waiting")
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	name = invoice(w, [(w.loading, 1, 50.0)], rounded=50)
	until_quiet(p, 3, lambda m: "refused_by_pc" if m["id"].startswith(f"V:{row(w.supplier).name}:") else None)
	ok("master: refused by the PC", row(w.supplier).status == "Needs attention" and "may not write" in row(w.supplier).reason)
	frappe.set_user(MANAGER)
	sync.try_again(row(w.supplier).name)
	frappe.set_user("Administrator")
	until_quiet(p, 5, lambda m: "reply_lost" if m["id"].startswith(f"V:{row(w.supplier).name}:") else None)
	ok("master: unclear three times, then a person", row(w.supplier).status == "Needs attention" and row(w.supplier).unclear >= 3,
		(row(w.supplier).status, row(w.supplier).unclear))
	ok("master: Tally made it only once although sent again", sum(1 for t, m in tally.made if t == "LEDGER") == 1)
	frappe.set_user(MANAGER)
	sync.try_again(row(w.supplier).name)
	frappe.set_user("Administrator")
	until_quiet(p, 4)
	ok("master: after Try again (a person's fresh start), 'exists' goes to the person", row(w.supplier).status == "Needs attention" and "already has" in row(w.supplier).reason)
	frappe.set_user(MANAGER)
	sync.mark_already_in_tally(row(w.supplier).name, "seen in Tally")
	confirm(w, "Supplier", w.supplier, x_plain(NASTY))
	sync.undo_already_in_tally(row(w.supplier).name, "undo for the test")
	frappe.set_user("Administrator")
	ok("master: undo goes back to Ready, never to Checking", row(w.supplier).status == "Ready")
	until_quiet(p, 6)
	ok("master: the invoice went once", row(name).status == "In Tally" and sum(v["number"] == name for v in tally.vouchers) == 1)

	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	name = invoice(w, [(w.loading, 1, 50.0)], rounded=50)
	until_quiet(p, 3, only("V:", "report_lost"))
	p.poll()
	ok("master: after lost reports the next call leaves nothing in Sending", row(w.supplier).status != "Sending", row(w.supplier).status)
	until_quiet(p, 6)
	ok("master: in the end one ledger, one invoice", sum(1 for t, m in tally.made if t == "LEDGER") == 1
		and sum(v["number"] == name for v in tally.vouchers) == 1 and row(name).status == "In Tally")
	r = row(w.supplier)
	late = FakeTally.answer(created=1)
	frappe.db.set_value(ENTRY, r.name, {"status": "Ready"})
	p.report(f"V:{r.name}:{r.attempts}", "replied", late, lease="old")
	ok("master: a late 'created' is a fact", row(w.supplier).status == "In Tally")
	frappe.db.set_value(ENTRY, r.name, {"tally_company": "Old Name", "status": "Ready"})
	until_quiet(p, 2)
	ok("master: Tally company changed, the old entry is closed", row(w.supplier).status == "Not sent")


def single(field):
	"""The stored value; Frappe turns an empty date into the year 1."""
	return (frappe.db.sql("SELECT value FROM `tabSingles` WHERE doctype = %s AND field = %s", (SETTINGS, field)) or [[None]])[0][0]


def x_plain(text):
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as x
	return x.plain(x.clean(text))


def test_names_access(w, sync):
	shop(w)
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	for user in (ACCOUNTS, AGENT):
		frappe.set_user(user)
		refused(f"access: {user} may not ask for the lists", sync.read_tally_lists, error=frappe.PermissionError)
	frappe.set_user(ACCOUNTS)
	row_name = frappe.db.get_value(MAPS, {"erp_name": w.top})
	m = frappe.get_doc(MAPS, row_name)
	m.tally_name = "Round Off"
	refused("access: an Accounts User cannot choose names", m.save, error=frappe.PermissionError)
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	refused("access: an Accounts User cannot load the choices", n.tally_names_for, row_name, error=frappe.PermissionError)
	ok("access: an Accounts User can read the names", frappe.has_permission(MAPS, "read", doc=row_name))
	frappe.set_user(MANAGER)
	ok("access: a manager gets Tally's ledger names", "Purchase Maize" in n.tally_names_for(row_name))
	refused("access: rows are not made by hand", frappe.get_doc({"doctype": MAPS, "tally_company": TALLY, "erp_doctype": "Account",
		"erp_name": w.claim, "kind": "Ledger", "tally_name": "Round Off"}).insert, error=frappe.PermissionError)
	refused("access: Tally's list is not edited by hand", frappe.get_doc(MASTERS, frappe.db.get_value(MASTERS, {"tally_company": TALLY})).save,
		error=frappe.PermissionError)
	m = frappe.get_doc(MAPS, row_name)
	m.tally_name = "Nonexistent Ledger"
	refused("access: a name Tally does not have is refused", m.save, error=frappe.ValidationError)
	m.tally_name = "Bad <b>"
	refused("access: < > refused", m.save, error=frappe.ValidationError)
	frappe.set_user("Administrator")
	frappe.set_user(AGENT)
	refused("access: the program cannot read the name map", frappe.get_list, MAPS, error=frappe.PermissionError)
	frappe.set_user("Administrator")
	doc = frappe.get_doc(SETTINGS)
	doc.send_purchase_invoice, doc.purchase_invoice_from = 1, None
	refused("settings: invoices need a start date", doc.save, error=frappe.ValidationError)
	doc.reload()
	doc.godown = "Main <x>"
	refused("settings: no < > in a godown", doc.save, error=frappe.ValidationError)
	doc.reload()
	doc.lists_requested_at = now_datetime()
	doc.save()
	ok("settings: the lists request is not set from the form", not single("lists_requested_at"))
	p.report("L:zz:3", "replied", b"<x/>", lease="zz")
	ok("lists: a report for an old lease is ignored", frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"}) > 0)
	refused("lists: a list report without number is refused", p.report, "L:zz", "replied", b"", error=frappe.ValidationError)


def test_invoice_storm(w, sync, seeds=30):
	"""Random faults while suppliers, units, items and invoices go: nothing twice, all in the end."""
	shop(w)
	for seed in range(seeds):
		dice = random.Random(1000 + seed)
		tally, p = pi_world(w, sync)
		read_lists(p, sync)
		names = [invoice(w, [(w.maize, 1 + i, 21.0 * (1 + i))], rounded=21 * (1 + i)) for i in range(4)]

		def fault(m, dice=dice):
			return dice.choice([None, None, "crash", "reply_lost", "report_lost", "unknown", "not_reached", b"<html>"])

		for turn in range(70):
			p.poll(fault if turn < 25 else lambda m: None)
			age(dice.choice([0, 1, 3, 11]))
			for ref in names + [w.supplier, w.kg, w.maize]:
				r = row(ref)
				if r.status == "Needs attention" and "already has" in (r.reason or ""):
					confirm(w, r.reference_doctype, r.reference_name, r.tally_name)  # what the accountant does
					frappe.set_user(MANAGER)
					sync.mark_already_in_tally(r.name, "seen in Tally")
					frappe.set_user("Administrator")
				elif r.status == "Needs attention" and not r.possible_copy:
					frappe.set_user(MANAGER)
					sync.try_again(r.name)
					frappe.set_user("Administrator")
		counts = [sum(v["number"] == n for v in tally.vouchers) for n in names]
		made = sorted(tally.made)
		ok(f"invoice storm {seed}: each invoice once, each master once", counts == [1] * 4 and len(made) == len(set(made)) == 3
			and {row(n).status for n in names} == {"In Tally"}, f"{counts} {made} {[(row(n).status, row(n).reason) for n in names]}")


def test_scan_fixes(w, sync):
	"""Points from the security review of step 2 (15 Dec)."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as x
	shop(w)

	def world():
		tally, p = pi_world(w, sync)
		tally.masters["LEDGER"].append(("Sharma Supplier", "Sundry Creditors", "", ""))
		tally.masters["STOCKITEM"].append((f"Maize Yellow {w.abbr}", "Primary", "", w.kg))
		tally.masters["UNIT"].append((w.kg, "", "", ""))
		tally.ledgers.append("Sharma Supplier")
		read_lists(p, sync)
		confirm(w, "Supplier", w.supplier, "Sharma Supplier")
		return tally, p

	def excel(tally, reference, party, number="77"):
		tally.vouchers.append({"id": 900 + len(tally.vouchers), "company": TALLY, "number": number, "date": "", "type": "Purchase",
			"remote": "", "ledgers": [], "reference": reference, "party": party})

	tally, p = world()
	excel(tally, "INV/77", "Sharma Supplier")
	name = invoice(w, [(w.maize, 10, 210.0)], rounded=210, bill_no="INV/77")
	until_quiet(p, 4)
	r = row(name)
	ok("H1: a purchase keyed by Excel (same bill, same supplier) is not sent", r.status == "Needs attention" and "INV/77" in r.reason
		and sum(v["number"] == name for v in tally.vouchers) == 0, (r.status, r.reason))
	frappe.set_user(MANAGER)
	sync.try_again(r.name)
	frappe.set_user("Administrator")
	until_quiet(p, 3)
	ok("H1: when a person says it is another one, Try again sends it once", row(name).status == "In Tally"
		and sum(v["number"] == name for v in tally.vouchers) == 1)
	other = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="B-9")
	excel(tally, "B-9", "Some Other Firm")
	until_quiet(p, 4)
	ok("H1: the same bill number of another supplier does not hold it", row(other).status == "In Tally")
	manual = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="B-10")
	excel(tally, "b-10", "")
	until_quiet(p, 4)
	ok("H1: a hit without a party name goes to a person", row(manual).status == "Needs attention")
	odd = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="INV#5")
	until_quiet(p, 4)
	ok("H1: a bill number Tally cannot search goes to a person", row(odd).status == "Needs attention" and "cannot be searched" in row(odd).reason
		and not row(odd).possible_copy, row(odd).reason)
	ok("H1: a bill number in the search is formula-checked", "INV/77" in sync._searchable("INV/77") and sync._searchable('x" OR 1') == "")
	frappe.set_user(MANAGER)
	sync.try_again(row(odd).name)
	frappe.set_user("Administrator")
	until_quiet(p, 3)
	ok("H1: after looking, Try again sends it", row(odd).status == "In Tally")

	tally, p = world()
	first = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="A-1")
	until_quiet(p, 4)
	frappe.db.set_value("Purchase Invoice", first, "docstatus", 2)
	second = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="A-1b", amended_from=first)
	third = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="A-1c", amended_from=second)
	until_quiet(p, 4)
	ok("M1: an amended invoice whose original is in Tally waits for a person", row(second).status == "Needs attention"
		and first in row(second).reason and not tally.vouchers[1:], row(second).reason)
	ok("M1: the chain is followed", row(third).status == "Needs attention" and first in row(third).reason, row(third).reason)
	frappe.set_user(MANAGER)
	sync.try_again(row(second).name)
	frappe.set_user("Administrator")
	until_quiet(p, 3)
	ok("M1: after the person fixed Tally, Try again sends it once", row(second).status == "In Tally"
		and sum(v["number"] == second for v in tally.vouchers) == 1)

	tally, p = world()
	twin = w._plain("Supplier", f"Twin1 {w.abbr}", supplier_name="Sharma Supplier")
	twin2 = w._plain("Supplier", f"Twin2 {w.abbr}", supplier_name="Sharma Supplier")
	ok("M2: two ERP suppliers of one name need a person", n.Names(w.company, TALLY).get("Supplier", twin, "Sharma Supplier") is None
		and frappe.db.get_value(MAPS, {"erp_name": twin}, "status") == "Needs a person")
	ok("M2: a new ledger for one of them takes its ERP id", n.master_for("Supplier", twin2, w.company, TALLY)[1] == twin2)
	if frappe.get_meta("Supplier").has_field("gstin"):
		tally.masters["LEDGER"].append(("Mehta Agro", "Sundry Creditors", "23BBBBB0000B1Z5", ""))
		read_lists(p, sync)
		mehta = w._plain("Supplier", f"Mehta {w.abbr}", supplier_name="Mehta Agro", gstin="23CCCCC0000C1Z5")
		ok("M2: same name, other GSTIN needs a person", n.Names(w.company, TALLY).get("Supplier", mehta, "Mehta Agro") is None
			and frappe.db.get_value(MAPS, {"erp_name": mehta}, "status") == "Needs a person")
	unit = w._plain("UOM", f"Bag{w.abbr}", uom_name=f"Bag{w.abbr}")
	n.ensure_master("UOM", unit, w.company, TALLY)
	confirm(w, "UOM", unit, w.kg)
	until_quiet(p, 2)
	ok("M2: a master a person already chose is not created", row(unit).status == "Not sent" and ("UNIT", f"Bag{w.abbr}") not in tally.made)
	n.created(frappe._dict(reference_doctype="UOM", reference_name=unit, tally_company=TALLY), f"Bag{w.abbr}")
	ok("M2: a person's choice is never overwritten", frappe.db.get_value(MAPS, {"erp_name": unit}, ["status", "tally_name"]) == ("Confirmed", w.kg))

	ok("L2: the map key is a fixed-length hash", len(n.map_key(TALLY, "Supplier", "x" * 300)) == 40
		and n.map_key(TALLY, "Supplier", "a" * 200 + "1") != n.map_key(TALLY, "Supplier", "a" * 200 + "2"))
	before = frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"})
	ok("L3: an empty list does not wipe the kept one", n.store_list(TALLY, "Ledger", []) is False
		and frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"}) == before)
	frappe.set_user(MANAGER)
	sync.read_tally_lists()
	frappe.set_user("Administrator")
	tally.masters["LEDGER"] = []
	batch = None
	for _turn in range(4):
		got = p.poll(lambda m: "report_lost" if m["id"].startswith("L:") else None)
		if any(m["id"].startswith("L:") for m in got["messages"]):
			batch = got
			break
		age(1)
	ledger_msg = next(m for m in batch["messages"] if m["id"].endswith(":1"))
	p.report(ledger_msg["id"], "replied", tally.post(base64.b64decode(ledger_msg["body_b64"])))
	ok("L3: an empty Ledger list from Tally keeps the old one", frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"}) == before
		and "empty list" in (single("last_tally_problem") or ""), single("last_tally_problem"))
	p.poll()
	tally.masters["LEDGER"] = [("Only One", "Sundry Creditors", "", "")]
	p.report(ledger_msg["id"], "replied", tally.post(base64.b64decode(ledger_msg["body_b64"])), lease=batch["lease"])
	ok("L1: a list report after its lease ended is ignored", frappe.db.count(MASTERS, {"tally_company": TALLY, "kind": "Ledger"}) == before
		and not single("lists_pending"))


def test_rescan_fixes(w, sync):
	"""Points from the second security review of step 2 (15 Dec)."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	shop(w)
	tally, p = pi_world(w, sync)
	tally.masters["LEDGER"].append(("Sharma Supplier", "Sundry Creditors", "", ""))
	tally.masters["STOCKITEM"].append((f"Maize Yellow {w.abbr}", "Primary", "", w.kg))
	tally.masters["UNIT"].append((w.kg, "", "", ""))
	tally.ledgers.append("Sharma Supplier")
	read_lists(p, sync)
	confirm(w, "Supplier", w.supplier, "Sharma Supplier")
	frappe.db.delete(MAPS, {"erp_doctype": "Item Group"})
	name = invoice(w, [(w.maize, 10, 210.0)], rounded=210, bill_no="W-1")
	until_quiet(p, 4)
	ok("H1b: the invoice waits for its purchase ledger", row(name).status == "Waiting")
	tally.vouchers.append({"id": 950, "company": TALLY, "number": "88", "date": "", "type": "Purchase", "remote": "", "ledgers": [],
		"reference": "W-1", "party": "Sharma Supplier"})  # keyed by Excel while it waited
	confirm(w, "Item Group", w.top, "Purchase Maize")
	until_quiet(p, 4)
	ok("H1b: after the wait Tally is asked again, the Excel copy is found", row(name).status == "Needs attention"
		and "W-1" in row(name).reason and sum(v["number"] == name for v in tally.vouchers) == 0, (row(name).status, row(name).reason))
	late = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="W-2")
	frappe.db.delete(MAPS, {"erp_doctype": "Item Group"})
	until_quiet(p, 3)
	confirm(w, "Item Group", w.top, "Purchase Maize")
	until_quiet(p, 5)
	ok("H1b: with nothing in Tally it goes after the second check, once", row(late).status == "In Tally"
		and sum(v["number"] == late for v in tally.vouchers) == 1)

	first = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="AM-1")
	until_quiet(p, 4)
	frappe.db.set_value("Purchase Invoice", first, "docstatus", 2)
	second = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="AM-1", amended_from=first)
	until_quiet(p, 4)
	ok("M-b: with the same bill, the amendment question comes first", row(second).status == "Needs attention"
		and first in row(second).reason and "replaces" in row(second).reason, row(second).reason)
	frappe.set_user(MANAGER)
	sync.try_again(row(second).name)
	frappe.set_user("Administrator")
	until_quiet(p, 3)
	ok("M-b: Try again releases it for one send", row(second).status == "In Tally" and not row(second).release_amendment)
	third = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="AM-3", amended_from=second)
	until_quiet(p, 4)
	ok("M-b: the release does not carry over", row(third).status == "Needs attention" and second in row(third).reason)

	orig = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="LA-1")
	until_quiet(p, 4)
	frappe.db.set_value(ENTRY, row(orig).name, {"status": "Needs attention", "possible_copy": 1})
	frappe.db.set_value("Purchase Invoice", orig, "docstatus", 2)
	amend = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="LA-2", amended_from=orig)
	until_quiet(p, 4)
	ok("L-a: an original that may be in Tally holds its amendment", row(amend).status == "Needs attention" and orig in row(amend).reason)

	if frappe.get_meta("Supplier").has_field("gstin"):
		tally.masters["LEDGER"] += [("M/s Ram Traders Indore", "Sundry Creditors", "23DDDDD0000D1Z5", ""), ("Ram Traders", "Sundry Creditors", "", "")]
		read_lists(p, sync)
		ram = w._plain("Supplier", f"Ram {w.abbr}", supplier_name="Ram Traders", gstin="23DDDDD0000D1Z5")
		ok("L-b: name on one ledger, GSTIN on another: a person chooses", n.Names(w.company, TALLY).get("Supplier", ram, "Ram Traders") is None
			and frappe.db.get_value(MAPS, {"erp_name": ram}, "status") == "Needs a person")
		gst_only = w._plain("Supplier", f"Ram2 {w.abbr}", supplier_name="Ram Agencies", gstin="23DDDDD0000D1Z5")
		pi = invoice(w, [(w.maize, 1, 21.0)], rounded=21, bill_no="G-1", supplier=gst_only, supplier_name="Ram Agencies")
		tally.vouchers.append({"id": 960, "company": TALLY, "number": "99", "date": "", "type": "Purchase", "remote": "", "ledgers": [],
			"reference": "G-1", "party": "M/s Ram Traders Indore"})
		until_quiet(p, 4)
		ok("M-a: a bill on the ledger found by GSTIN is noticed", row(pi).status == "Needs attention" and "G-1" in row(pi).reason, row(pi).reason)


def test_low_points(w, sync):
	"""Low points of the second review (15 Dec)."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_names as n
	shop(w)
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	name = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 1, lambda m: "report_lost")
	frappe.db.sql(f"UPDATE `tab{ENTRY}` SET status = 'Ready', lease = '', modified = modified - INTERVAL 31 MINUTE, marked_on = NULL WHERE reference_name = %s", name)
	frappe.db.set_single_value(SETTINGS, "lease", "")
	tally.vouchers.append({"id": 970, "company": TALLY, "number": name, "date": "", "type": "Purchase", "remote": "", "ledgers": []})
	until_quiet(p, 6)
	ok("L2: a Ready row checked long ago is asked again, the Excel copy found", row(name).status == "In Tally"
		and row(name).tally_voucher_id == "970" and sum(v["number"] == name for v in tally.vouchers) == 1, (row(name).status, row(name).reason))
	other = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	r = row(other)
	frappe.db.set_value(ENTRY, r.name, {"status": "Needs attention", "possible_copy": 0}, update_modified=False)
	frappe.set_user(MANAGER)
	sync.try_again(r.name)
	frappe.set_user("Administrator")
	ok("L1: Try again on a row not held for an amendment does not release one", not row(other).release_amendment)
	ok("L2: a person's Try again counts as released", sync._released(frappe._dict(row(other))))
	if frappe.get_meta("Supplier").has_field("gstin"):
		tally.masters["LEDGER"] += [("Kohli A", "Sundry Creditors", "23EEEEE0000E1Z5", ""), ("Kohli B", "Sundry Creditors", "23EEEEE0000E1Z5", "")]
		read_lists(p, sync)
		kohli = w._plain("Supplier", f"Kohli {w.abbr}", supplier_name="Kohli Grains", gstin="23EEEEE0000E1Z5")
		ok("L3: two ledgers with the GSTIN, none with the name: a person chooses", n.Names(w.company, TALLY).get("Supplier", kohli, "Kohli Grains") is None
			and frappe.db.get_value(MAPS, {"erp_name": kohli}, "status") == "Needs a person" and not frappe.db.exists(ENTRY, {"reference_name": kohli}))


def test_tester_round(w, sync):
	"""Points of the tester round (15 Dec)."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as x
	shop(w)
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	name = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 1, lambda m: "not_reached")
	ok("T1 setup: not in Tally yet", not any(v["number"] == name for v in tally.vouchers), row(name).status)
	frappe.db.set_value(ENTRY, row(name).name, {"status": "Needs attention", "possible_copy": 0, "lease": ""}, update_modified=False)
	frappe.db.set_single_value(SETTINGS, "lease", "")
	frappe.set_user(MANAGER)
	sync.try_again(row(name).name)
	frappe.set_user("Administrator")
	ok("T1: a fresh Try again counts as released", sync._released(frappe._dict(row(name))))
	frappe.db.sql(f"UPDATE `tab{ENTRY}` SET modified = modified - INTERVAL 120 MINUTE, marked_on = marked_on - INTERVAL 120 MINUTE WHERE reference_name = %s", name)
	ok("T1: a Try again pressed 2 hours ago no longer counts", not sync._released(frappe._dict(row(name))))
	tally.vouchers.append({"id": 5014, "company": TALLY, "number": name, "date": "", "type": "Purchase", "remote": "", "ledgers": []})
	until_quiet(p, 6)
	ok("T1: Tally asked again before sending, the hand copy found, nothing sent twice", row(name).status == "In Tally"
		and row(name).tally_voucher_id == "5014" and sum(v["number"] == name for v in tally.vouchers) == 1, (row(name).status, row(name).reason))
	whole = FakeTally([TALLY], masters=lists(w)).post(x.list_message(TALLY, "Ledger"))
	at = whole.rfind(b'<LEDGER NAME="')
	for label, broken in (
		("a quote in the last row's name", whole[:at + 15] + b'"' + whole[at + 15:]),
		("a < in a value", whole.replace(b"</PARENT>", b" <x</PARENT>", 1)),
		("a bare &", whole.replace(b"&amp;", b"&", 1)),
	):
		ok(f"T2: a list with {label} is not a list", broken != whole and x.read_list(broken, "Ledger") is None)
	ok("T2: the whole list still reads", len(x.read_list(whole, "Ledger") or []) == len(lists(w)["LEDGER"]))


def cancel_row(name):
	return frappe.db.get_value(ENTRY, {"reference_name": name, "action": "Cancel"}, "*", as_dict=True) or frappe._dict()


def test_cancel(w, sync):
	"""Step 3: cancellations and amendments (16 Dec)."""
	shop(w)
	tally, p = pi_world(w, sync, send_cancellations=1)
	read_lists(p, sync)
	sent = lambda n: [v for v in tally.vouchers if v["number"] == n]
	name = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 14)  # the supplier, item and unit are made in Tally first
	ok("C1 setup: in Tally", row(name).status == "In Tally" and len(sent(name)) == 1, row(name).status)
	frappe.db.set_value("Purchase Invoice", name, "docstatus", 2)
	until_quiet(p, 6)
	c = cancel_row(name)
	ok("C1: cancelled in ERP -> cancelled in Tally", c.status == "In Tally" and all(v.get("cancelled") for v in sent(name))
		and len(sent(name)) == 1, (c.status, c.reason))
	ok("C1: the voucher's type and date come from the send", c.tally_voucher_type == row(name).tally_voucher_type and c.posting_date == row(name).posting_date)
	until_quiet(p, 3)
	ok("C2: cancelled once: one Cancel row, one cancel sent", frappe.db.count(ENTRY, {"reference_name": name, "action": "Cancel"}) == 1
		and tally.cancels == 1)

	lost = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.set_value("Purchase Invoice", lost, "docstatus", 2)
	until_quiet(p, 1, lambda m: "report_lost" if m["id"].startswith("V:") else None)
	ok("C3 setup: report lost -> still Sending until the round ends", cancel_row(lost).status == "Sending", cancel_row(lost).status)
	until_quiet(p, 8)
	ok("C3: the check finds it cancelled, nothing sent again", cancel_row(lost).status == "In Tally" and tally.cancels == 2, (cancel_row(lost).status, tally.cancels))

	down = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.set_value("Purchase Invoice", down, "docstatus", 2)
	until_quiet(p, 1, lambda m: "not_reached" if m["id"].startswith("V:") else None)
	until_quiet(p, 8)
	ok("C4: Tally not reached -> sent again later, cancelled", cancel_row(down).status == "In Tally" and all(v.get("cancelled") for v in sent(down)))

	gone = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.sql("DELETE FROM `tabPurchase Invoice` WHERE name = %s", gone)
	until_quiet(p, 6)
	ok("C5: deleted in ERP after it reached Tally -> cancelled from the stored values", cancel_row(gone).status == "In Tally"
		and all(v.get("cancelled") for v in sent(gone)), cancel_row(gone).reason)

	removed = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	tally.vouchers = [v for v in tally.vouchers if v["number"] != removed]
	frappe.db.set_value("Purchase Invoice", removed, "docstatus", 2)
	until_quiet(p, 6)
	ok("C6: deleted in Tally -> Tally refuses, a person looks", cancel_row(removed).status == "Needs attention", cancel_row(removed).status)

	excel = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	tally.vouchers.append({"id": 990, "company": TALLY, "number": excel, "date": "", "type": "Purchase", "remote": "", "ledgers": []})
	until_quiet(p, 6)
	ok("C7 setup: found in Tally (Excel)", row(excel).status == "In Tally" and not row(excel).body_hash)
	frappe.db.set_value("Purchase Invoice", excel, "docstatus", 2)
	until_quiet(p, 3)
	ok("C7: not posted by ERP -> cancel by hand, nothing sent", cancel_row(excel).status == "Needs attention"
		and "by hand" in cancel_row(excel).reason and not tally.vouchers[-1].get("cancelled"), cancel_row(excel).reason)
	frappe.set_user(MANAGER)
	sync.try_again(cancel_row(excel).name)
	frappe.set_user("Administrator")
	until_quiet(p, 2)
	ok("C7: Try again cannot make ERP cancel what it did not post", cancel_row(excel).status == "Needs attention" and not tally.vouchers[-1].get("cancelled"))
	frappe.set_user(MANAGER)
	sync.mark_already_in_tally(cancel_row(excel).name, "cancelled by hand in Tally")
	frappe.set_user("Administrator")
	ok("C7: marked as cancelled by hand", cancel_row(excel).status == "Already in Tally")

	# amendment: the original is cancelled in Tally first, then the new one goes
	first = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	bill = frappe.db.get_value("Purchase Invoice", first, "bill_no")
	frappe.db.set_value("Purchase Invoice", first, "docstatus", 2)
	second = invoice(w, [(w.maize, 1, 42.0)], rounded=42, name=f"{first}-1", amended_from=first, bill_no=bill)
	seen = set()
	for _turn in range(10):
		p.poll()
		seen.add(row(second).status)
		age(3)
	ok("C8: the amendment waited for the original's cancel", "Waiting" in seen, seen)
	ok("C8: original cancelled, amendment sent once (the cancelled one with the same bill does not hold it)",
		cancel_row(first).status == "In Tally" and row(second).status == "In Tally" and len(sent(second)) == 1
		and all(v.get("cancelled") for v in sent(first)), (row(second).status, row(second).reason))

	# switch off: by hand
	frappe.db.set_single_value(SETTINGS, "send_cancellations", 0)
	off = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.set_value("Purchase Invoice", off, "docstatus", 2)
	until_quiet(p, 3)
	ok("C9: switch off -> cancel by hand", cancel_row(off).status == "Needs attention" and "switched off" in cancel_row(off).reason
		and not any(v.get("cancelled") for v in sent(off)))
	again = invoice(w, [(w.maize, 1, 21.0)], rounded=21, name=f"{off}-1", amended_from=off, bill_no=frappe.db.get_value("Purchase Invoice", off, "bill_no"))
	until_quiet(p, 4)
	ok("C9: switch off -> an amendment needs a person, not sent", row(again).status == "Needs attention" and not sent(again), row(again).status)
	frappe.set_user(MANAGER)
	sync.try_again(cancel_row(off).name)
	frappe.set_user("Administrator")
	until_quiet(p, 2)
	ok("C9: Try again while switched off -> back to a person, nothing sent", cancel_row(off).status == "Needs attention"
		and not any(v.get("cancelled") for v in sent(off)))
	frappe.db.set_single_value(SETTINGS, "send_cancellations", 1)
	frappe.set_user(MANAGER)
	sync.try_again(cancel_row(off).name)
	frappe.set_user("Administrator")
	until_quiet(p, 6)
	ok("C9: switched on + Try again -> cancelled", cancel_row(off).status == "In Tally" and all(v.get("cancelled") for v in sent(off)))

	# bulk + message
	before = (frappe.db.count(ENTRY), frappe.db.count(MAPS))
	frappe.set_user(ACCOUNTS)
	refused("B1: an Accounts User cannot use bulk", sync.bulk, [row(again).name], "try_again", error=frappe.PermissionError)
	refused("B1: nor download a message", sync.tally_message, row(again).name, error=frappe.PermissionError)
	frappe.set_user(MANAGER)
	refused("B2: an unknown action is refused", sync.bulk, [row(again).name], "delete")
	refused("B2: more than 500 at once is refused", sync.bulk, ["x"] * 501, "try_again")
	refused("B2: Already in Tally needs a note", sync.bulk, [row(again).name], "already", "")
	got = sync.bulk([row(again).name, row(name).name, "no-such-row"], "try_again")
	ok("B3: bulk does what one-by-one allows, says what it did not", got["done"] == 1 and len(got["failed"]) == 2, got)
	message = sync.tally_message(row(again).name)
	ok("B4: the message is the voucher ERP would send", again in message and "<VOUCHER " in message)
	ok("B4: making it keeps nothing", (frappe.db.count(ENTRY), frappe.db.count(MAPS)) == before)
	ok("B4: a cancel row shows the cancel message", 'ACTION="Cancel"' in sync.tally_message(cancel_row(name).name))
	frappe.set_user("Administrator")


def test_cancel_review(w, sync):
	"""Points of the security review of step 3 (16 Dec)."""
	shop(w)
	tally, p = pi_world(w, sync, send_cancellations=1)
	read_lists(p, sync)
	sent = lambda n: [v for v in tally.vouchers if v["number"] == n]
	first = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 14)
	ok("R1 setup: in Tally", row(first).status == "In Tally", row(first).status)
	tally.vouchers.append({"id": 777, "company": TALLY, "number": first, "date": "", "type": "Journal", "remote": "", "ledgers": []})
	frappe.db.set_value("Purchase Invoice", first, "docstatus", 2)
	second = invoice(w, [(w.maize, 1, 42.0)], rounded=42, name=f"{first}-1", amended_from=first,
		bill_no=frappe.db.get_value("Purchase Invoice", first, "bill_no"))
	until_quiet(p, 16)
	ok("R1: another active voucher with the number -> not called cancelled, a person looks",
		cancel_row(first).status == "Needs attention" and not tally.vouchers[-1].get("cancelled"), (cancel_row(first).status, cancel_row(first).reason))
	ok("R1: the amendment is not released meanwhile", row(second).status != "In Tally" and not sent(second), row(second).status)

	kept = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.set_value(ENTRY, row(kept).name, {"status": "Already in Tally"}, update_modified=False)
	frappe.db.set_value("Purchase Invoice", kept, "docstatus", 2)
	until_quiet(p, 3)
	frappe.set_user(MANAGER)
	sync.try_again(cancel_row(kept).name)
	frappe.set_user("Administrator")
	until_quiet(p, 3)
	ok("R2: a person's mark on the original -> Try again cannot make ERP cancel it", cancel_row(kept).status == "Needs attention"
		and not any(v.get("cancelled") for v in sent(kept)), cancel_row(kept).status)
	frappe.set_user(MANAGER)
	got = sync.bulk([cancel_row(kept).name], "already", "seen cancelled in Tally")
	frappe.set_user("Administrator")
	ok("R3: bulk Already in Tally leaves cancellations to their own form", got["done"] == 0 and len(got["failed"]) == 1
		and cancel_row(kept).status == "Needs attention", got)

	copy = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 6)
	frappe.db.set_value(ENTRY, row(copy).name, {"status": "Needs attention", "possible_copy": 1}, update_modified=False)
	frappe.db.set_value("Purchase Invoice", copy, "docstatus", 2)
	amended = invoice(w, [(w.maize, 1, 42.0)], rounded=42, name=f"{copy}-1", amended_from=copy,
		bill_no=frappe.db.get_value("Purchase Invoice", copy, "bill_no"))
	until_quiet(p, 4)
	ok("R6: original with a possible copy -> the amendment goes to a person, not a waiting loop",
		row(amended).status == "Needs attention" and not sent(amended), row(amended).status)


def test_preview_send_again(w, sync):
	"""Check what would be sent; Send again (16 Dec)."""
	from trustbit_ethanol.ts_gate_entry import ts_tally_vouchers as vouchers
	shop(w)
	tally, p = pi_world(w, sync)
	read_lists(p, sync)
	sent = lambda n: [v for v in tally.vouchers if v["number"] == n and not v.get("cancelled")]
	done = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 14)
	ok("P setup: one invoice in Tally", row(done).status == "In Tally", row(done).status)
	frappe.db.set_single_value(SETTINGS, "send_purchase_invoice", 0)  # nothing new is listed while the preview is set up
	fresh_one, held, broken = (invoice(w, [(w.maize, 1, 21.0)], rounded=21) for _n in range(3))
	newco = w._plain("Supplier", f"Newco {w.abbr}", supplier_name="Newco Traders")
	needs_name = invoice(w, [(w.maize, 1, 21.0)], rounded=21, supplier=newco, supplier_name="Newco Traders")
	series = lambda: frappe.db.sql("SELECT COALESCE(SUM(current), 0) FROM `tabSeries` WHERE name LIKE 'TSYNC-%%'")[0][0]
	snapshot = lambda: (frappe.db.count(ENTRY), frappe.db.count(MAPS), series())
	before = snapshot()
	real = vouchers.BUILDERS["Purchase Invoice"]
	frappe.db.savepoint("control")
	try:
		real(needs_name, TALLY)
	except (vouchers.Wait, vouchers.Hold):
		pass
	ok("P5 control: the builder itself writes for an unknown supplier", snapshot() != before, (before, snapshot()))
	frappe.db.rollback(save_point="control")
	frappe.local.ts_tally_masters = None

	def builder(name, tally_company):
		if name == held:
			raise vouchers.Hold("held for the test")
		if name == broken:
			raise KeyError("broken for the test")
		return real(name, tally_company)

	vouchers.BUILDERS["Purchase Invoice"], errors = builder, frappe.db.count("Error Log")
	frappe.db.savepoint("preview")  # the run undoes each document fully; here that is this savepoint
	real_rollback, frappe.db.rollback = frappe.db.rollback, lambda *a, **k: real_rollback(save_point="preview")
	try:
		sync._preview("Purchase Invoice", MANAGER)
	finally:
		vouchers.BUILDERS["Purchase Invoice"], frappe.db.rollback = real, real_rollback
	text = frappe.db.get_single_value(SETTINGS, "preview_result") or ""
	block = lambda label: next((text.split("\n")[i + 1] for i, line in enumerate(text.split("\n")) if label in line), "")
	ok("P1: would-be-sent group lists the new invoice", fresh_one in block("Would be sent") and done not in block("Would be sent"), text[:600])
	ok("P2: listed already -> by its status", done in block("In the sync list already: In Tally"), text[:600])
	ok("P3: held reason kept", held in block("Needs attention: held for the test"), text[:600])
	ok("P4: an error -> its own group + one Error Log row", broken in block("Could not be prepared")
		and frappe.db.count("Error Log") == errors + 1, text[:600])
	ok("P5: nothing kept: no entries, no name rows, no numbers used, documents still there",
		snapshot() == before and frappe.db.exists("Purchase Invoice", fresh_one) and needs_name in block("Waits"), (before, snapshot()))
	ok("P6: switch and start date stated, Tally not asked", "switched off" in text and "Tally is not asked" in text
		and not any(v["number"] == fresh_one for v in tally.vouchers), text[:300])
	ok("P7: stored text has no angle brackets", "<" not in text and ">" not in text)
	queued = []
	real_enqueue, frappe.enqueue = frappe.enqueue, lambda *a, **k: queued.append(k) or object()
	try:
		frappe.set_user(ACCOUNTS)
		refused("P8: Accounts User cannot start a check", sync.check_what_would_be_sent, "Purchase Invoice", error=frappe.PermissionError)
		frappe.set_user(MANAGER)
		refused("P9: only the sync types", sync.check_what_would_be_sent, "Sales Invoice")
		got = sync.check_what_would_be_sent("Journal Entry")
		ok("P10: a manager starts one background run", got == "started" and len(queued) == 1 and queued[0]["doctype"] == "Journal Entry"
			and queued[0]["deduplicate"] and queued[0]["queue"] == "long", queued)
	finally:
		frappe.enqueue = real_enqueue
		frappe.set_user("Administrator")

	frappe.db.set_single_value(SETTINGS, "send_purchase_invoice", 1)
	name = row(done).name
	frappe.set_user(ACCOUNTS)
	refused("S1: Accounts User cannot send again", sync.send_again, name, "deleted in Tally", error=frappe.PermissionError)
	frappe.set_user(MANAGER)
	refused("S2: a note is needed", sync.send_again, name, "")
	sync.send_again(name, "deleted in Tally by the accountant")
	refused("S3: only from In Tally", sync.send_again, name, "again please")
	frappe.set_user("Administrator")
	ok("S4: goes to Checking with the note", row(done).status == "Checking" and row(done).mark_note, row(done).status)
	until_quiet(p, 8)
	ok("S5: still in Tally -> found, not sent twice", row(done).status == "In Tally" and len(sent(done)) == 1, (row(done).status, len(sent(done))))
	tally.vouchers[:] = [v for v in tally.vouchers if v["number"] != done]
	frappe.set_user(MANAGER)
	got = sync.bulk([name], "send_again", "deleted in Tally by the accountant")
	frappe.set_user("Administrator")
	until_quiet(p, 10)
	ok("S6: deleted in Tally -> sent again once (bulk)", got["done"] == 1 and row(done).status == "In Tally" and len(sent(done)) == 1,
		(got, row(done).status, len(sent(done))))
	frappe.db.set_single_value(SETTINGS, "send_cancellations", 1)
	frappe.db.set_value("Purchase Invoice", done, "docstatus", 2)
	until_quiet(p, 6)
	frappe.set_user(MANAGER)
	said = refused("S7: cancelled in ERP -> not sent again", sync.send_again, name, "deleted in Tally by the accountant") or ""
	ok("S7: for that reason", "cancelled or deleted in ERP" in said, said)
	said = refused("S8: a cancellation cannot be sent again", sync.send_again, cancel_row(done).name, "deleted in Tally") or ""
	ok("S8: for that reason", "Only a document" in said, said)
	master = frappe.db.get_value(ENTRY, {"reference_doctype": "Supplier", "status": "In Tally"}, "name")
	said = refused("S9: a master cannot be sent again", sync.send_again, master, "deleted in Tally") or "" if master else ""
	ok("S9: for that reason", master and "Only a document" in said, (master, said))
	other = invoice(w, [(w.maize, 1, 21.0)], rounded=21)
	until_quiet(p, 14)
	frappe.db.set_value("TS Tally Sync Company", {"parent": SETTINGS, "company": w.company}, "tally_company", "BBF Other TEST")
	said = refused("S10: Tally company changed since -> not sent again", sync.send_again, row(other).name, "deleted in Tally") or ""
	ok("S10: names the company it went to, row unchanged", TALLY in said and row(other).status == "In Tally", (said, row(other).status))
	got = sync.bulk([row(other).name, name], "send_again", "deleted in Tally by the accountant")
	ok("S11: bulk on mixed rows -> each refused with its own reason", got["done"] == 0 and len(got["failed"]) == 2
		and "another one" in got["failed"][0] and "cancelled or deleted" in got["failed"][1], got)
	frappe.db.set_value("TS Tally Sync Company", {"parent": SETTINGS, "company": w.company}, "tally_company", TALLY)
	frappe.set_user("Administrator")
	# a number Tally holds only as a cancelled voucher (18 Dec): a person decides
	for v in tally.vouchers:
		if v["number"] == other:
			v["cancelled"] = True
	frappe.set_user(MANAGER)
	sync.send_again(row(other).name, "cancelled in Tally by the accountant")
	frappe.set_user("Administrator")
	until_quiet(p, 8)
	got = row(other)
	ok("X1: only a cancelled voucher -> Needs attention, nothing sent", got.status == "Needs attention" and got.unclear == 0
		and "only as a cancelled voucher" in (got.reason or "") and len([v for v in tally.vouchers if v["number"] == other]) == 1,
		(got.status, got.reason, got.unclear))
	frappe.set_user(MANAGER)
	sync.try_again(got.name)
	frappe.set_user("Administrator")
	ok("X2: Try again -> Ready", row(other).status == "Ready", row(other).status)
	until_quiet(p, 8)
	live = sent(other)
	ok("X3: sent once, the new voucher is the one recorded", row(other).status == "In Tally" and len(live) == 1
		and str(live[0]["id"]) == (row(other).tally_voucher_id or "").strip(), (row(other).status, len(live), row(other).tally_voucher_id))


def main():
	if "erpbbpl" in SITE:
		sys.exit("Not on production.")
	frappe.init(site=SITE)
	frappe.connect()
	if "erpbbpl" in (frappe.local.site or ""):
		sys.exit("Not on production.")
	frappe.set_user("Administrator")
	from trustbit_ethanol.ts_gate_entry import ts_tally_sync as sync
	from trustbit_ethanol.ts_gate_entry import ts_tally_vouchers as vouchers
	from trustbit_ethanol.ts_gate_entry import ts_tally_xml as xml
	frappe.local.request_ip = "127.0.0.1"
	real_commit, frappe.db.commit = frappe.db.commit, lambda *a, **k: None
	frappe.flags.mute_emails = True
	try:
		if not frappe.db.exists("Role", "Tally Sync Agent"):
			frappe.get_doc({"doctype": "Role", "role_name": "Tally Sync Agent", "desk_access": 0}).insert()
		for user, role in ((AGENT, "Tally Sync Agent"), (MANAGER, "Accounts Manager"), (ACCOUNTS, "Accounts User")):
			doc = frappe.get_doc({"doctype": "User", "email": user, "first_name": user, "send_welcome_email": 0, "roles": [{"role": role}]})
			doc.flags.no_welcome_mail = True
			doc.insert(ignore_permissions=True)
		test_xml(xml)
		test_real_lists(xml)
		w = World()
		for test, args in ((test_journals, (w, vouchers)), (test_life, (w, sync)), (test_storm, (w, sync)), (test_discovery, (w, sync)),
			(test_gate, (w, sync)), (test_desk, (w, sync)), (test_settings, (w, sync)), (test_fixes, (w, sync)),
			(test_invoice_builder, (w, vouchers)), (test_names, (w, sync, vouchers)), (test_invoice_flow, (w, sync)),
			(test_master_answers, (w, sync)), (test_names_access, (w, sync)), (test_scan_fixes, (w, sync)), (test_rescan_fixes, (w, sync)), (test_low_points, (w, sync)), (test_tester_round, (w, sync)), (test_cancel, (w, sync)), (test_cancel_review, (w, sync)), (test_preview_send_again, (w, sync)),
			(test_invoice_storm, (w, sync))):
			if os.environ.get("TALLY_ONLY") and test.__name__ not in os.environ["TALLY_ONLY"].split(","):
				continue
			at = len(RESULTS)
			test(*args)
			print(f"{test.__name__}: {sum(RESULTS[at:])}/{len(RESULTS) - at}")
	finally:
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.db.commit = real_commit
		# Error Log rows outlive the rollback: remove the one the preview test makes on purpose
		frappe.db.delete("Error Log", {"method": "Tally Sync: check what would be sent", "reference_name": ("like", "TPI-%")})
		frappe.db.commit()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		frappe.destroy()
	print(f"RESULT: {sum(RESULTS)}/{len(RESULTS)}")
	sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
	main()
