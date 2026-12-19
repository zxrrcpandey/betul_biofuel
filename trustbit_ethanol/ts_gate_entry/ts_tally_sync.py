"""ERP to Tally, one way. A small program beside TallyPrime asks for work (`next_batch`), posts each message
to Tally as it is, and brings Tally's answer back (`report_result`). Every decision is made here.

The rule everything serves: a document never enters Tally twice. A row becomes "In Tally" only on Tally's own
word. When an answer is lost or unclear the row goes to "Checking" and Tally is asked whether the voucher is
there; only a clear "no" makes it ready again. One lease is active at a time, and the endpoints and desk
actions all take the lock in `_state` first, so they run one after another."""

import base64
import binascii
import hashlib
import ipaddress
import json
import re
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, getdate, now_datetime

from trustbit_ethanol.ts_gate_entry import ts_tally_names as names
from trustbit_ethanol.ts_gate_entry import ts_tally_vouchers as vouchers
from trustbit_ethanol.ts_gate_entry import ts_tally_xml as xml

SETTINGS, ENTRY, COMPANY = "TS Tally Sync Settings", "TS Tally Sync Entry", "TS Tally Sync Company"
AGENT_ROLE = "Tally Sync Agent"
MANAGER_ROLES = ("Accounts Manager", "System Manager")
MIN_PROGRAM = (1, 0)
# ERP document type -> (switch, start date) on the Settings form, and when it is not sent at all
TYPES = {
	"Journal Entry": ("send_journal", "journal_from",
		"CASE WHEN d.voucher_type = 'Opening Entry' OR d.is_opening = 'Yes' THEN 'opening' END"),
	"Purchase Invoice": ("send_purchase_invoice", "purchase_invoice_from",
		"CASE WHEN d.is_opening = 'Yes' THEN 'opening' WHEN d.is_return = 1 THEN 'return' "
		"WHEN d.base_grand_total = 0 THEN 'zero' END"),
}
NOT_SENT = {
	"opening": "Opening entries are not sent.",
	"return": "Returns are not sent yet.",
	"zero": "Nothing to post: the total is 0.",
}
CANCEL_SWITCH = "send_cancellations"
MASTERS = names.CREATABLE  # entries that make a name in Tally
LIST_KINDS = tuple(xml.LISTS)
OUTCOMES = ("replied", "not_reached", "unknown", "refused_by_pc")

BATCH, DISCOVER = 20, 200
WAIT_BACKLOG, WAIT_IDLE, WAIT_OFF, WAIT_BUSY = 5, 120, 600, 60
LEASE = timedelta(minutes=10)
CHECK_DELAY = timedelta(minutes=10)
COMPANIES_FRESH, COMPANIES_RETRY = timedelta(minutes=10), timedelta(seconds=110)
DISCOVER_EVERY = timedelta(seconds=55)
WAIT_AGAIN = timedelta(minutes=2)
READY_FRESH = timedelta(minutes=30)  # an older check is asked again before sending
IMPORT_SECONDS, READ_SECONDS = 120, 60
MAX_UNCLEAR = 3
MAX_REPLY = 25 * 1024 * 1024


# ------------------------------------------------------------------- program
@frappe.whitelist(methods=["POST"])
def next_batch(program_version=None, machine=None, finished_lease=None):
	_gate()
	state, now = _state(), now_datetime()
	machine = xml.plain(xml.clean(machine))[:140]
	stamp = {
		"last_contact": now, "last_contact_ip": frappe.local.request_ip or "",
		"machine": machine, "program_version": xml.plain(xml.clean(program_version))[:20],
	}
	last = state.get("last_contact")
	if last and state.get("machine") and state["machine"] != machine and now - get_datetime(last) < timedelta(minutes=15):
		_stamp({"last_tally_problem": _("Two programs ask for work: {0} and {1}. Only {0} gets work; stop the other.").format(
			state["machine"], machine)})
		return _answer(WAIT_OFF, note="another program is active")
	_stamp(stamp)

	lease = state.get("lease")
	if lease:
		if finished_lease != lease and get_datetime(state["lease_until"]) > now:
			return _answer(WAIT_BUSY, note="busy")
		_end_lease(lease)
	if not cint(state.get("enabled")):
		return _answer(WAIT_OFF, note="switched off")
	if _version(program_version) < MIN_PROGRAM:
		return _answer(WAIT_OFF, note="program too old")

	lease = frappe.generate_hash(length=20)
	checked = state.get("companies_checked_at")
	fresh = COMPANIES_FRESH if state.get("open_companies") else COMPANIES_RETRY
	if not checked or now - get_datetime(checked) > fresh:
		messages = [_message(f"CO:{lease}", xml.companies_message(), READ_SECONDS)]
	elif state.get("lists_requested_at") and _open_mapped(state):
		messages = _list_messages(_open_mapped(state), lease)
	else:
		_discover(state, now)
		companies = _open_mapped(state)
		messages = _checks(companies, lease, now)
		messages += _vouchers(state, companies, lease, now, BATCH - len(messages))
	if not messages and now - get_datetime(checked) > COMPANIES_RETRY:
		# Nothing to send: ask Tally again, so a closed Tally shows within about 2 minutes.
		messages = [_message(f"CO:{lease}", xml.companies_message(), READ_SECONDS)]
	if not messages:
		return _answer(WAIT_IDLE)
	_stamp({"lease": lease, "lease_until": now + LEASE})
	return _answer(WAIT_BACKLOG, lease, messages)


@frappe.whitelist(methods=["POST"])
def report_result(lease=None, id=None, outcome=None, http_status=None, reply_b64=None, error=None):
	_gate()
	match = re.fullmatch(r"(CO|L|V|C):([A-Za-z0-9-]{1,40})(?::(\d{1,6}))?", str(id or ""))
	if not match or not lease or outcome not in OUTCOMES or (match[1] != "CO" and not match[3]):
		frappe.throw(_("This report is not valid."))
	raw = _reply_bytes(reply_b64)
	if outcome == "replied" and cint(http_status) != 200:
		outcome = "unknown"
	state = _state()
	_stamp({"last_contact": now_datetime()})
	if match[1] in ("CO", "L"):
		if state.get("lease") == lease == match[2]:
			_companies_answer(outcome, raw) if match[1] == "CO" else _list_answer(state, match[3], outcome, raw)
		return {"ok": 1}
	row = _row(match[2])
	if not row or cint(match[3]) > row.attempts or (match[1] == "V" and cint(match[3]) < 1):
		frappe.throw(_("This report is not valid."))
	current = row.lease == lease and row.attempts == cint(match[3])
	if outcome == "not_reached" and current:
		_tally_down(_("Tally does not answer on that computer. Open TallyPrime and its companies."))
	(_voucher_answer if match[1] == "V" else _check_answer)(row, outcome, raw, current)
	return {"ok": 1}


def _gate():
	"""Written out, not `frappe.only_for`: that one lets everything pass while tests run."""
	if AGENT_ROLE not in frappe.get_roles():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	allowed = frappe.db.get_single_value(SETTINGS, "ip_allowlist", cache=False)
	if (allowed or "").strip() and not _ip_listed(frappe.local.request_ip, allowed):
		frappe.throw(_("Not permitted from this address"), frappe.PermissionError)


def parse_ip_list(text):
	return [ipaddress.ip_network(part, strict=False) for part in re.split(r"[\s,;]+", text or "") if part]


def _ip_listed(address, text):
	try:
		address = ipaddress.ip_address(address)
		return any(address in network for network in parse_ip_list(text))
	except ValueError:
		return False


def _version(text):
	match = re.fullmatch(r"(\d{1,4})\.(\d{1,4})(?:\.\d{1,4})?", str(text or ""))
	return (int(match[1]), int(match[2])) if match else (0, 0)


def _reply_bytes(reply_b64):
	if not reply_b64:
		return b""
	if not isinstance(reply_b64, str) or len(reply_b64) > MAX_REPLY * 4 // 3 + 4:
		frappe.throw(_("This report is not valid."))
	try:
		return base64.b64decode(reply_b64, validate=True)
	except (binascii.Error, ValueError):
		frappe.throw(_("This report is not valid."))


def _message(message_id, body, seconds):
	return {
		"id": message_id, "content_type": "text/xml; charset=utf-8",
		"body_b64": base64.b64encode(body).decode(), "timeout_seconds": seconds,
	}


def _answer(wait, lease="", messages=None, note=""):
	return {
		"lease": lease, "lease_seconds": int(LEASE.total_seconds()), "wait_seconds": wait,
		"messages": messages or [], "note": note,
	}


# --------------------------------------------------------------------- state
def _state():
	"""The Settings values, read through a lock that is held until the request commits."""
	return dict(frappe.db.sql("SELECT field, value FROM `tabSingles` WHERE doctype = %s FOR UPDATE", SETTINGS))


def _stamp(values):
	frappe.db.set_single_value(SETTINGS, values, update_modified=False)


def _row(name):
	"""Through a lock as well: a plain read could still show the row as it was before we waited."""
	rows = frappe.db.sql(f"SELECT * FROM `tab{ENTRY}` WHERE name = %s FOR UPDATE", name, as_dict=True)
	return rows[0] if rows else None


def _set(row, status, reason="", **values):
	frappe.db.set_value(ENTRY, row.name, {"status": status, "reason": xml.plain(reason), **values})


def _company_map():
	rows = frappe.get_all(COMPANY, filters={"parent": SETTINGS, "parenttype": SETTINGS}, fields=["company", "tally_company"])
	return {r.company: r.tally_company for r in rows}


def _open_mapped(state):
	names = set((state.get("open_companies") or "").split("\n"))
	return {company: tally for company, tally in _company_map().items() if tally in names}


def _end_lease(lease):
	"""Whatever was handed out and never answered may or may not be in Tally."""
	for row in frappe.db.sql(
		f"SELECT * FROM `tab{ENTRY}` WHERE status = 'Sending' AND lease = %s FOR UPDATE", lease, as_dict=True
	):
		if row.reference_doctype in MASTERS:
			_set(row, "Ready", lease="", unclear=row.unclear + 1)  # sending a master again cannot make a second one
		else:
			_to_checking(row, _("No answer came back from the Tally computer."))
	_stamp({"lease": "", "lease_until": None, "lists_pending": ""})


def _tally_down(problem):
	_stamp({
		"tally_reachable": 0, "last_tally_problem": problem, "open_companies": "", "companies_checked_at": now_datetime(),
	})


def _companies_answer(outcome, raw):
	if outcome != "replied":
		return _tally_down(_("Tally does not answer on that computer. Open TallyPrime and its companies."))
	names, educational = xml.read_companies(raw)
	names = names and [xml.plain(name) for name in names]
	if names is None:
		return _tally_down(_("Tally's answer about its open companies could not be read."))
	if educational and not frappe.conf.get("ts_tally_allow_educational"):  # set only in a test server's site_config
		return _tally_down(_("Tally runs in Educational mode there (no free licence seat). Nothing is sent."))
	missing = sorted(set(_company_map().values()) - set(names))
	_stamp({
		"tally_reachable": 1, "open_companies": "\n".join(names), "companies_checked_at": now_datetime(),
		"last_tally_problem": _("Not open in Tally: {0}").format(", ".join(missing)) if missing else "",
	})


# ----------------------------------------------------------------- hand-out
def _discover(state, now):
	last = state.get("last_discovery")
	if last and now - get_datetime(last) < DISCOVER_EVERY:
		return
	_stamp({"last_discovery": now})
	companies = _company_map()
	if not companies:
		return
	for doctype, (switch, start, skip) in TYPES.items():
		if not cint(state.get(switch)) or not state.get(start):
			continue
		found = frappe.db.sql(
			f"""SELECT d.name, d.company, d.posting_date, {skip} AS skip
			FROM `tab{doctype}` d
			WHERE d.docstatus = 1 AND d.posting_date >= %(start)s AND d.company IN %(companies)s
				AND NOT EXISTS (SELECT 1 FROM `tab{ENTRY}` e WHERE e.reference_name = d.name
					AND e.reference_doctype = %(doctype)s AND e.action = 'Create')
			ORDER BY d.posting_date, d.name LIMIT {DISCOVER}""",
			{"start": getdate(state[start]), "companies": list(companies), "doctype": doctype}, as_dict=True,
		)
		for doc in found:
			_add_entry(doctype, doc, companies[doc.company], now)
	for doctype in TYPES:  # also when the type is switched off: what ERP posted is cancelled all the same
		for row in frappe.db.sql(
			f"""SELECT e.* FROM `tab{ENTRY}` e LEFT JOIN `tab{doctype}` d ON d.name = e.reference_name
			WHERE e.reference_doctype = %(doctype)s AND e.action = 'Create' AND e.status IN ('In Tally', 'Already in Tally')
				AND e.company IN %(companies)s AND (d.name IS NULL OR d.docstatus = 2)
				AND NOT EXISTS (SELECT 1 FROM `tab{ENTRY}` c WHERE c.reference_doctype = e.reference_doctype
					AND c.reference_name = e.reference_name AND c.action = 'Cancel')
			ORDER BY e.posting_date, e.name LIMIT {DISCOVER}""",
			{"doctype": doctype, "companies": list(companies)}, as_dict=True,
		):
			_add_cancel(row, cint(state.get(CANCEL_SWITCH)))


def _add_entry(doctype, doc, tally_company, now):
	entry = frappe.get_doc({
		"doctype": ENTRY, "action": "Create", "reference_doctype": doctype, "reference_name": doc.name,
		"company": doc.company, "tally_company": tally_company, "posting_date": doc.posting_date,
		"status": "Not sent" if doc.skip else "Checking",
		"reason": _(NOT_SENT[doc.skip]) if doc.skip else _(
			"ERP first asks Tally whether it is there already (for example from the Excel file)."),
		"check_after": None if doc.skip else now,
	})
	entry.flags.from_sync = True
	entry.insert(ignore_permissions=True)


def _add_cancel(row, switched_on):
	"""Cancelled (or deleted) in ERP after it reached Tally."""
	by_erp = row.status == "In Tally" and row.body_hash and row.tally_voucher_type
	entry = frappe.get_doc({
		"doctype": ENTRY, "action": "Cancel", "reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
		"company": row.company, "tally_company": row.tally_company, "posting_date": row.posting_date,
		"tally_voucher_type": row.tally_voucher_type, "tally_voucher_id": row.tally_voucher_id, "remote_id": row.remote_id,
		"status": "Ready" if by_erp and switched_on else "Needs attention",
		"reason": _("Cancelled in ERP. ERP cancels it in Tally.") if by_erp and switched_on else _by_hand(row, switched_on),
	})
	entry.flags.from_sync = True
	entry.insert(ignore_permissions=True)


def _by_hand(row, switched_on):
	if not switched_on:
		return _("Cancelled in ERP. Cancel in Tally is switched off: cancel {0} in Tally by hand, then mark it here.").format(
			row.reference_name)
	return _("Cancelled in ERP. ERP did not post this one: cancel it in Tally by hand, then mark it here.")


def _checks(companies, lease, now):
	messages = []
	rows = frappe.db.sql(
		f"""SELECT * FROM `tab{ENTRY}` WHERE status = 'Checking' AND check_after <= %s AND company IN %s
		ORDER BY check_after LIMIT {BATCH} FOR UPDATE""", (now, list(companies) or [""]), as_dict=True)
	for row in rows:
		if row.tally_company and row.tally_company != companies[row.company]:
			_set(row, "Needs attention", _(
				"The Tally company for {0} was changed while this was being checked. Look in {1} first, then mark it here.").format(
				row.company, row.tally_company), possible_copy=1)
			continue
		try:
			body = xml.find_message(
				companies[row.company], row.reference_name,
				vouchers.remote_id(row.reference_doctype, row.reference_name), row.posting_date, _searchable(_bill(row)))
		except ValueError:
			_set(row, "Needs attention", _("Look in Tally for this number by hand, then mark it here."), possible_copy=1)
			continue
		frappe.db.set_value(ENTRY, row.name, {"lease": lease, "check_after": now + CHECK_DELAY}, update_modified=False)
		messages.append(_message(f"C:{row.name}:{row.attempts}", body, READ_SECONDS))
	return messages


def _vouchers(state, companies, lease, now, room):
	types = [doctype for doctype, (switch, *_rest) in TYPES.items() if cint(state.get(switch))]
	if room <= 0 or not companies:
		return []
	messages = []
	rows = frappe.db.sql(
		f"""SELECT * FROM `tab{ENTRY}` WHERE (status = 'Ready' OR (status = 'Waiting' AND check_after <= %s))
			AND company IN %s AND (reference_doctype IN %s OR action = 'Cancel')
		ORDER BY reference_doctype IN %s DESC, action = 'Cancel', posting_date, name LIMIT {room} FOR UPDATE""",
		(now, list(companies), types + list(MASTERS), list(MASTERS)), as_dict=True)
	for row in rows:
		if row.reference_doctype in MASTERS or row.action == "Cancel":
			message = (_master if row.action != "Cancel" else _cancel)(row, companies, lease, now)
			if message:
				messages.append(message)
			continue
		start = state.get(TYPES[row.reference_doctype][1])
		if not start or getdate(row.posting_date) < getdate(start):
			_set(row, "Not sent", _("Dated before the start date on the Tally Sync Settings."))
			continue
		if row.tally_company and row.tally_company != companies[row.company]:
			_set(row, "Needs attention", _(
				"The Tally company for {0} was changed after this was checked in {1}. Look in both, then mark it here.").format(
				row.company, row.tally_company), possible_copy=1)
			continue
		if frappe.db.get_value(row.reference_doctype, row.reference_name, "docstatus") != 1:
			_set(row, "Not sent", _("Cancelled or deleted in ERP before it was sent."))
			continue
		if row.status == "Ready" and now - get_datetime(row.modified) > READY_FRESH and not _released(row):
			_set(row, "Checking", _("Tally was checked a while ago. ERP asks again before sending."), check_after=now)
			continue
		older = None if row.release_amendment else _amends_one_in_tally(row.reference_doctype, row.reference_name)
		if older:
			_hold_for_older(row, older, now)
			continue
		try:
			voucher = vouchers.BUILDERS[row.reference_doctype](row.reference_name, companies[row.company])
		except vouchers.Hold as hold:
			_set(row, "Needs attention", str(hold))
			continue
		except vouchers.Wait as wait:
			_set(row, "Waiting", str(wait), check_after=now + WAIT_AGAIN, release_amendment=0)
			continue
		except Exception:
			frappe.log_error(title="Tally Sync: document could not be prepared", reference_doctype=ENTRY, reference_name=row.name)
			_set(row, "Needs attention", _("ERP could not prepare this document. IT finds the cause in the Error Log."))
			continue
		if row.status == "Waiting":
			# the check before the wait may be old: Tally is asked again before anything is sent
			_set(row, "Checking", _("The names are there now. ERP asks Tally again whether the entry is there."), check_after=now)
			continue
		body = xml.voucher_message(voucher)
		attempt = row.attempts + 1
		_set(
			row, "Sending", lease=lease, attempts=attempt, handed_out_at=now, tally_company=voucher["tally_company"],
			tally_voucher_type=voucher["voucher_type"], posting_date=voucher["date"], remote_id=voucher["remote_id"],
			body_hash=hashlib.sha256(body).hexdigest(), release_amendment=0,
		)
		messages.append(_message(f"V:{row.name}:{attempt}", body, IMPORT_SECONDS))
	return messages


def _bill(row):
	"""The supplier's bill number of a purchase: Tally keeps it as the voucher's Reference."""
	if row.reference_doctype != "Purchase Invoice" or row.action == "Cancel":
		return ""
	return xml.clean(frappe.db.get_value("Purchase Invoice", row.reference_name, "bill_no"))


def _released(row):
	"""Made Ready by a person's Try again (the press and the status change are written together), within READY_FRESH."""
	if not row.marked_on:
		return False
	pressed = get_datetime(row.marked_on)
	return abs(get_datetime(row.modified) - pressed) < timedelta(seconds=5) and now_datetime() - pressed <= READY_FRESH


def _searchable(bill):
	try:
		return bill and xml._formula(bill)
	except ValueError:
		return ""


def _amends_one_in_tally(doctype, name):
	"""The earlier version this document replaces, when that one is (or may be) in Tally."""
	for _step in range(10):
		name = frappe.db.get_value(doctype, name, "amended_from")
		if not name:
			return None
		if frappe.db.get_value(ENTRY, {"reference_doctype": doctype, "reference_name": name, "action": "Cancel"},
				"status") in ("In Tally", "Already in Tally") and not frappe.db.get_value(
				ENTRY, {"reference_doctype": doctype, "reference_name": name, "action": "Create"}, "possible_copy"):
			continue  # cancelled in Tally: it no longer stands in the way
		if frappe.db.sql(
			f"""SELECT 1 FROM `tab{ENTRY}` WHERE reference_doctype = %s AND reference_name = %s AND action = 'Create'
			AND (status IN ('In Tally', 'Already in Tally', 'Sending', 'Checking')
				OR (status = 'Needs attention' AND possible_copy = 1)) LIMIT 1""", (doctype, name)):
			return name
	return None


def _hold_for_older(row, older, now, **values):
	if _cancel_coming(row.reference_doctype, older):
		return _set(row, "Waiting", _("Waits until {0} is cancelled in Tally.").format(older), check_after=now + WAIT_AGAIN, **values)
	return _set(row, "Needs attention", _amendment_reason(older), **values)


def _cancel_coming(doctype, older):
	"""ERP itself is about to cancel the earlier version in Tally."""
	if not cint(frappe.db.get_single_value(SETTINGS, CANCEL_SWITCH, cache=False)):
		return False
	status = frappe.db.get_value(ENTRY, {"reference_doctype": doctype, "reference_name": older, "action": "Cancel"}, "status")
	if status:
		return status in ("Ready", "Sending", "Checking")
	posted = frappe.db.get_value(ENTRY, {"reference_doctype": doctype, "reference_name": older, "action": "Create"}, "status")
	return posted in ("In Tally", "Already in Tally") and frappe.db.get_value(doctype, older, "docstatus") in (2, None)


def _cancel(row, companies, lease, now):
	"""Cancel in Tally a voucher that ERP posted there."""
	if not cint(frappe.db.get_single_value(SETTINGS, CANCEL_SWITCH, cache=False)):
		return _set(row, "Needs attention", _by_hand(row, False))
	posted = frappe.db.get_value(ENTRY, {"reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
		"action": "Create"}, ["status", "body_hash", "tally_voucher_type"], as_dict=True)
	if not (row.tally_voucher_type and posted and posted.status == "In Tally" and posted.body_hash and posted.tally_voucher_type):
		return _set(row, "Needs attention", _by_hand(row, True))
	if row.tally_company != companies[row.company]:
		return _set(row, "Needs attention", _(
			"The Tally company for {0} was changed. Cancel {1} in {2} by hand, then mark it here.").format(
			row.company, row.reference_name, row.tally_company))
	body = xml.cancel_message(row.tally_company, row.tally_voucher_type, row.reference_name, getdate(row.posting_date))
	attempt = row.attempts + 1
	_set(row, "Sending", lease=lease, attempts=attempt, handed_out_at=now, body_hash=hashlib.sha256(body).hexdigest())
	return _message(f"V:{row.name}:{attempt}", body, IMPORT_SECONDS)


def _amendment_reason(older):
	return _("This replaces {0}, which is (or may be) in Tally. Cancel or delete {0} in Tally first (do not change it into "
		"the new version), then press Try again here.").format(older)


def _master(row, companies, lease, now):
	"""A supplier, item or unit that a document needs in Tally."""
	chosen = names.map_row(row.tally_company, row.reference_doctype, row.reference_name)
	if chosen and chosen.status in ("Matched", "Confirmed"):
		return _set(row, "Not sent", _("Not needed: Tally has it as {0}.").format(chosen.tally_name))
	if row.tally_company != companies[row.company]:
		return _set(row, "Not sent", _("The Tally company for {0} was changed. A new entry is made when a document needs it.").format(
			row.company))
	if not frappe.db.exists(row.reference_doctype, row.reference_name):
		return _set(row, "Not sent", _("Deleted in ERP."))
	try:
		kind, name, fields = names.master_for(row.reference_doctype, row.reference_name, row.company, row.tally_company)
	except names.Wait as wait:
		return _set(row, "Waiting", str(wait), check_after=now + WAIT_AGAIN)
	if not name:
		return _set(row, "Needs attention", _("ERP has no name for it."))
	body = xml.master_message(row.tally_company, kind, name, fields)
	attempt = row.attempts + 1
	_set(row, "Sending", lease=lease, attempts=attempt, handed_out_at=now, tally_voucher_type=kind, tally_name=name,
		body_hash=hashlib.sha256(body).hexdigest())
	return _message(f"V:{row.name}:{attempt}", body, IMPORT_SECONDS)


def _list_messages(companies, lease):
	plan = [[tally, kind] for tally in sorted(set(companies.values())) for kind in LIST_KINDS][:BATCH]
	_stamp({"lists_requested_at": None, "lists_pending": json.dumps({"lease": lease, "plan": plan})})
	return [_message(f"L:{lease}:{n}", xml.list_message(tally, kind), IMPORT_SECONDS) for n, (tally, kind) in enumerate(plan)]


def _list_answer(state, number, outcome, raw):
	try:
		pending = json.loads(state.get("lists_pending") or "{}")
		tally, kind = pending["plan"][cint(number)]
	except (ValueError, IndexError, TypeError, KeyError):
		return
	if pending.get("lease") != state.get("lease"):
		return
	rows = xml.read_list(raw, kind) if outcome == "replied" else None
	if rows is None:
		return _stamp({"last_tally_problem": _("Tally's list of {0} in {1} could not be read. Press Read Tally's lists again.").format(
			_(kind), tally)})
	if not names.store_list(tally, kind, rows):
		return _stamp({"last_tally_problem": _("Tally sent an empty list of {0} in {1}. The list kept before is used.").format(
			_(kind), tally)})
	_stamp({"lists_read_at": now_datetime()})


@frappe.whitelist(methods=["POST"])
def read_tally_lists():
	"""The program reads Tally's groups, ledgers, items, units and godowns at its next call."""
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only an Accounts Manager can do this."), frappe.PermissionError)
	_state()
	_stamp({"lists_requested_at": now_datetime()})


# ------------------------------------------------------------------ answers
def _master_answer(row, outcome, raw, current):
	answer = xml.read_import_answer(raw) if outcome == "replied" else None
	if answer and answer["readable"] and (answer["created"] or answer["altered"]) and not answer["errors"]:
		if row.status != "In Tally":
			_set(row, "In Tally", lease="", answered_at=now_datetime(), unclear=0)
			names.created(row, row.tally_name)
		return None
	if not current or row.status != "Sending":
		return None
	if outcome == "refused_by_pc":
		return _set(row, "Needs attention", _("The program on the Tally computer may not write into {0}. IT adds the company there.").format(
			row.tally_company), lease="")
	if answer and answer["readable"] and answer["errors"]:
		if "already exist" in answer["error"].lower() and row.unclear:
			# an earlier send of ours went unanswered: that one made it
			_set(row, "In Tally", lease="", answered_at=now_datetime(), unclear=0)
			return names.created(row, row.tally_name)
		if "already exist" in answer["error"].lower():
			return _set(row, "Needs attention", _(
				"Tally already has {0}. If it is the right one, choose it on Tally Names; then mark this as Already in Tally.").format(
				row.tally_name), lease="")
		return _set(row, "Needs attention", _("Tally refused it: {0}").format(answer["error"] or _("no reason given")), lease="")
	if outcome != "not_reached" and row.unclear + 1 >= MAX_UNCLEAR:
		return _set(row, "Needs attention", _("No clear answer from Tally {0} times. Press Try again.").format(row.unclear + 1),
			lease="", unclear=row.unclear + 1)
	return _set(row, "Ready", lease="", unclear=row.unclear + (outcome != "not_reached"))


def _voucher_answer(row, outcome, raw, current):
	if row.reference_doctype in MASTERS:
		return _master_answer(row, outcome, raw, current)
	if row.action == "Cancel":
		return _cancel_answer(row, outcome, raw, current)
	answer = xml.read_import_answer(raw) if outcome == "replied" else None
	if answer and answer["readable"] and answer["created"] and not answer["errors"]:
		return _created(row, answer["voucher_id"])  # a fact, also when it comes late
	if not current or row.status != "Sending":
		return None
	if outcome == "not_reached":
		return _set(row, "Ready", lease="")
	if outcome == "refused_by_pc":
		return _set(row, "Needs attention", lease="", reason=_(
			"The program on the Tally computer may not write into {0}. IT adds the company there.").format(row.tally_company))
	nothing_done = answer and answer["readable"] and not (answer["created"] or answer["altered"])
	if nothing_done and answer["exceptions"] and not answer["errors"]:
		# `unclear` makes Try again ask Tally first: someone may have accepted it in Tally meanwhile
		return _set(row, "Needs attention", lease="", answered_at=now_datetime(), unclear=row.unclear + 1, reason=_(
			"Tally did not accept it and put it in its list of import exceptions (Alt+O, then Exceptions), where the cause is shown. "
			"Delete it from that list, put the cause right, then press Try again."))
	if nothing_done and answer["errors"]:
		return _set(row, "Needs attention", lease="", answered_at=now_datetime(), reason=_("Tally refused it: {0}").format(
			answer["error"] or _("no reason given")))
	return _to_checking(row, _("Tally's answer was not clear.") if answer else _("No answer came back from Tally."))


def _cancel_answer(row, outcome, raw, current):
	"""Cancelling twice cannot make anything twice: an unclear answer is checked, then sent again if needed."""
	answer = xml.read_import_answer(raw) if outcome == "replied" else None
	if not current or row.status != "Sending":
		return None
	if answer and answer["readable"] and (answer["cancelled"] or answer["altered"]) and not answer["errors"]:
		# TallyPrime 7.2 counts a cancelled voucher as altered. It chooses the voucher by number: ERP asks
		# which ones carry it, and whether they are cancelled, before calling this done
		return _set(row, "Checking", _("Tally has taken the cancellation. ERP checks every voucher with this number."), lease="",
			answered_at=now_datetime(), check_after=now_datetime())
	if outcome == "not_reached":
		return _set(row, "Ready", lease="")
	if outcome == "refused_by_pc":
		return _set(row, "Needs attention", lease="", reason=_(
			"The program on the Tally computer may not write into {0}. IT adds the company there.").format(row.tally_company))
	if answer and answer["readable"] and answer["errors"] and not row.unclear:
		return _set(row, "Needs attention", lease="", answered_at=now_datetime(), reason=_(
			"Tally refused to cancel it: {0}. If it is cancelled in Tally, mark it here; if not, cancel it there by hand.").format(
			answer["error"] or _("no reason given")))
	return _to_checking(row, _("Tally's answer was not clear.") if answer else _("No answer came back from Tally."))


def _cancel_check(row, raw):
	found = xml.read_found(raw, row.reference_name, vouchers.remote_id(row.reference_doctype, row.reference_name), True)
	if found is None:
		return None
	if not found:
		return _set(row, "Needs attention", lease="", reason=_(
			"Tally does not have {0} any more. Look in Tally, then mark it here.").format(row.reference_name))
	if all(cancelled for _id, cancelled in found):
		return _set(row, "In Tally", _("Cancelled in Tally."), lease="", answered_at=now_datetime(), unclear=0)
	if row.unclear >= MAX_UNCLEAR:
		return _set(row, "Needs attention", lease="", reason=_(
			"Asked {0} times without a clear answer, and it is not cancelled in Tally. Look at Tally, then press Try again.").format(
			row.unclear))
	return _set(row, "Ready", _("Not cancelled in Tally yet: ERP sends the cancellation again."), lease="", unclear=row.unclear + 1)


def _created(row, voucher_id):
	if row.status == "In Tally" and (voucher_id or "") == (row.tally_voucher_id or ""):
		return None  # the same report twice
	if row.status in ("In Tally", "Already in Tally") or row.possible_copy:
		return _possible_copy(row, f"{row.tally_voucher_id or _('entered by hand')}, {voucher_id}")
	return _set(row, "In Tally", lease="", answered_at=now_datetime(), tally_voucher_id=voucher_id, unclear=0)


def _possible_copy(row, ids):
	_set(row, "Needs attention", lease="", possible_copy=1, reason=_(
		"Tally may hold two copies ({0}). Delete one in Tally, then mark this as Already in Tally.").format(ids))


def _to_checking(row, reason):
	after = get_datetime(row.handed_out_at or now_datetime()) + CHECK_DELAY
	_set(row, "Checking", reason + " " + _("ERP asks Tally whether the entry is there."), lease="", check_after=after,
		unclear=row.unclear + 1)


def _check_answer(row, outcome, raw, current):
	if current and row.status == "Checking" and outcome == "refused_by_pc":
		return _set(row, "Checking", _(
			"The program on the Tally computer may not read {0}. IT adds the company there; until then this waits.").format(
			row.tally_company), lease="")
	if not current or row.status != "Checking" or outcome != "replied":
		return None  # stays in Checking and is asked again
	if row.action == "Cancel":
		return _cancel_check(row, raw)
	found = xml.read_found(raw, row.reference_name, vouchers.remote_id(row.reference_doctype, row.reference_name), True)
	if found is None:
		return None
	live = [tally_id for tally_id, cancelled in found if not cancelled]
	if len(live) > 1:
		return _possible_copy(row, ", ".join(live[:5]))
	if live:
		return _set(row, "In Tally", lease="", answered_at=now_datetime(), tally_voucher_id=live[0], unclear=0)
	if found:  # only cancelled vouchers carry this number: a person decides
		return _set(row, "Needs attention", lease="", unclear=0, reason=_(
			"Tally has {0} only as a cancelled voucher ({1}). If that is this entry, mark it Already in Tally. "
			"If not, delete the cancelled voucher in Tally, then press Try again.").format(
			row.reference_name, ", ".join(tally_id for tally_id, _cancelled in found[:5])))
	older = None if row.release_amendment else _amends_one_in_tally(row.reference_doctype, row.reference_name)
	if older:
		return _hold_for_older(row, older, now_datetime(), lease="")
	bill = _bill(row)
	if bill and not _searchable(bill):
		return _set(row, "Needs attention", lease="", reason=_(
			"Tally cannot be searched for the supplier bill number {0}. Look for it in Tally: if this invoice is there, "
			"mark it Already in Tally; if not, press Try again to send it.").format(bill))
	if bill:
		hits = xml.read_same_bill(raw, row.reference_name, vouchers.remote_id(row.reference_doctype, row.reference_name), bill)
		if hits is None:
			return None
		party = _parties(row)
		hits = [tally_id for tally_id, ledger in hits if not ledger or names.loose(ledger) in party]
		if hits:
			return _set(row, "Needs attention", lease="", reason=_(
				"Tally has a purchase from this supplier with bill number {0} ({1}), perhaps from the Excel file. If it is this "
				"invoice, mark it Already in Tally. If it is another one, press Try again to send this.").format(bill, ", ".join(hits[:5])))
	if row.unclear >= MAX_UNCLEAR:
		return _set(row, "Needs attention", lease="", reason=_(
			"Sent {0} times without a clear answer, and Tally does not have it. Look at Tally, then press Try again.").format(row.unclear))
	return _set(row, "Ready", lease="")


def _parties(row):
	"""The supplier's names: in ERP and, when known, in Tally."""
	supplier, label = frappe.db.get_value("Purchase Invoice", row.reference_name, ["supplier", "supplier_name"])
	known = names.map_row(row.tally_company, "Supplier", supplier)
	gstin = names.supplier_gstin(supplier)
	same_gstin = [m.master_name for m in names.masters(row.tally_company, "Ledger") if gstin and m.gstin == gstin]
	return {names.loose(x) for x in (supplier, label, known and known.tally_name, *same_gstin) if x}


# --------------------------------------------------------------------- desk
def _desk_row(name, allowed):
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only an Accounts Manager can do this."), frappe.PermissionError)
	_state()
	row = _row(str(name or ""))
	if not row:
		frappe.throw(_("This entry does not exist."), frappe.DoesNotExistError)
	frappe.has_permission(ENTRY, "read", doc=row.name, throw=True)
	if row.status not in allowed:
		frappe.throw(_("Not possible while the status is {0}.").format(_(row.status)))
	return row


def _note(note):
	note = xml.clean(note)
	if len(note) < 5:
		frappe.throw(_("Write a short note (why)."))
	return {"mark_note": xml.plain(note)[:500], "marked_by": frappe.session.user, "marked_on": now_datetime()}


@frappe.whitelist(methods=["POST"])
def try_again(name):
	row = _desk_row(name, ("Needs attention",))
	if row.possible_copy:
		frappe.throw(_("Tally may already hold this entry. Look there first, then mark it as Already in Tally."))
	# a person looked: an amendment held for its original is released for this one send
	document = row.action == "Create" and row.reference_doctype in TYPES
	held = document and bool(_amends_one_in_tally(row.reference_doctype, row.reference_name))
	if document and row.unclear:
		return _set(row, "Checking", _("ERP asks Tally whether the entry is there."), unclear=0, check_after=now_datetime(),
			marked_by=frappe.session.user, marked_on=now_datetime(), release_amendment=int(held))
	_set(row, "Ready", unclear=0, marked_by=frappe.session.user, marked_on=now_datetime(), release_amendment=int(held))


@frappe.whitelist(methods=["POST"])
def mark_already_in_tally(name, note=None):
	row = _desk_row(name, ("Ready", "Waiting", "Checking", "Needs attention"))
	_set(row, "Already in Tally", possible_copy=0, **_note(note))


@frappe.whitelist(methods=["POST"])
def undo_already_in_tally(name, note=None):
	"""Back through Checking: Tally is asked before anything is sent."""
	row = _desk_row(name, ("Already in Tally",))
	if row.reference_doctype in MASTERS:
		return _set(row, "Ready", _("Sent again: Tally keeps one master per name."), unclear=0, **_note(note))
	_set(row, "Checking", _("ERP asks Tally whether the entry is there."), check_after=now_datetime(), unclear=0,
		possible_copy=0, tally_company=row.tally_company if row.action == "Cancel" else _company_map().get(row.company) or row.tally_company,
		**_note(note))


@frappe.whitelist(methods=["POST"])
def send_again(name, note=None):
	"""In Tally, and a person says it should go again (for example it was deleted there): Tally is asked first."""
	row = _desk_row(name, ("In Tally",))
	if row.action != "Create" or row.reference_doctype in MASTERS:
		frappe.throw(_("Only a document can be sent again."))
	if frappe.db.get_value(row.reference_doctype, row.reference_name, "docstatus") != 1:
		frappe.throw(_("This document is cancelled or deleted in ERP."))
	if _company_map().get(row.company) != row.tally_company:
		frappe.throw(_("It went to the Tally company {0}, and {1} now goes to another one. Look in {0} first; "
			"if it must go again, enter it there by hand.").format(row.tally_company, row.company))
	_set(row, "Checking", _("Sent again on request. ERP asks Tally whether the entry is there."), check_after=now_datetime(),
		unclear=0, possible_copy=0, tally_voucher_id="", **_note(note))


@frappe.whitelist(methods=["POST"])
def bulk(names, action, note=None):
	"""Try again / Already in Tally on many rows: each row goes through the same rules as one by one."""
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only an Accounts Manager can do this."), frappe.PermissionError)
	names = frappe.parse_json(names) if isinstance(names, str) else names
	if not isinstance(names, list) or not 0 < len(names) <= 500 or action not in ("try_again", "already", "send_again"):
		frappe.throw(_("This request is not valid."))
	if action != "try_again":
		_note(note)
	done, failed = 0, []
	for name in names:
		if action == "already" and frappe.db.get_value(ENTRY, str(name or ""), "action") == "Cancel":
			failed.append(_("{0}: a cancellation; mark it on its own form").format(xml.plain(xml.clean(name))[:140]))
			continue
		try:
			{"try_again": try_again, "already": mark_already_in_tally, "send_again": send_again}[action](
				name, *([] if action == "try_again" else [note]))
			done += 1
		except (frappe.ValidationError, frappe.PermissionError) as error:
			frappe.clear_messages()
			failed.append(f"{xml.plain(xml.clean(name))[:140]}: {xml.plain(str(error))[:200]}")
	return {"done": done, "failed": failed[:50]}


@frappe.whitelist(methods=["POST"])
def tally_message(name):
	"""The message ERP sends (or would send now) for one entry, to look at. Nothing it builds is kept."""
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only an Accounts Manager can do this."), frappe.PermissionError)
	row = frappe.db.get_value(ENTRY, str(name or ""), "*", as_dict=True)
	if not row:
		frappe.throw(_("This entry does not exist."), frappe.DoesNotExistError)
	frappe.has_permission(ENTRY, "read", doc=row.name, throw=True)
	if frappe.db.exists(row.reference_doctype, row.reference_name):
		frappe.has_permission(row.reference_doctype, "read", doc=row.reference_name, throw=True)
	tally = _company_map().get(row.company) or row.tally_company
	if row.action == "Cancel":
		body = xml.cancel_message(row.tally_company, row.tally_voucher_type or "?", row.reference_name, getdate(row.posting_date))
		return body.decode()
	frappe.db.savepoint("ts_tally_message")
	try:
		if row.reference_doctype in MASTERS:
			kind, title, fields = names.master_for(row.reference_doctype, row.reference_name, row.company, tally)
			body = xml.master_message(tally, kind, title, fields)
		else:
			body = xml.voucher_message(vouchers.BUILDERS[row.reference_doctype](row.reference_name, tally))
	except (vouchers.Hold, vouchers.Wait) as reason:
		body = None
		problem = str(reason)
	finally:
		frappe.db.rollback(save_point="ts_tally_message")
		frappe.local.ts_tally_masters = None
	if body is None:
		frappe.throw(_("No message can be made now: {0}").format(frappe.utils.escape_html(problem)))
	return body.decode()


# ------------------------------------------------------------------ preview
PREVIEW_CAP, PREVIEW_NUMBERS, PREVIEW_REASONS = 5000, 30, 40


@frappe.whitelist(methods=["POST"])
def check_what_would_be_sent(doctype):
	"""A background run that prepares every message of one type and keeps none: counts by reason on Settings."""
	if not set(MANAGER_ROLES) & set(frappe.get_roles()):
		frappe.throw(_("Only an Accounts Manager can do this."), frappe.PermissionError)
	if doctype not in TYPES:
		frappe.throw(_("This request is not valid."))
	job = frappe.enqueue(_preview, queue="long", timeout=3600, job_id="ts_tally_preview", deduplicate=True,
		doctype=doctype, user=frappe.session.user)
	return "started" if job else "running"


def _preview(doctype, user):
	switch, start, skip = TYPES[doctype]
	since = frappe.db.get_single_value(SETTINGS, start)
	companies = _company_map()
	docs = frappe.db.sql(
		f"""SELECT d.name, d.company, {skip} AS skip,
			(SELECT e.status FROM `tab{ENTRY}` e WHERE e.reference_doctype = %(doctype)s AND e.reference_name = d.name
				AND e.action = 'Create' LIMIT 1) AS entry
		FROM `tab{doctype}` d WHERE d.docstatus = 1 AND d.company IN %(companies)s
			{"AND d.posting_date >= %(start)s" if since else ""}
		ORDER BY d.posting_date, d.name LIMIT {PREVIEW_CAP + 1}""",
		{"doctype": doctype, "companies": list(companies) or [""], "start": since}, as_dict=True)
	groups, error = {}, None
	frappe.db.rollback()  # each document is prepared and undone on its own; Tally's lists are read once for the run
	frappe.local.ts_tally_masters = None
	for doc in docs[:PREVIEW_CAP]:
		if doc.entry:
			reason = _("In the sync list already: {0}").format(_(doc.entry))
		elif doc.skip:
			reason = _("Not sent: {0}").format(_(NOT_SENT[doc.skip]))
		else:
			reason, failed = _preview_one(doctype, doc.name, companies[doc.company])
			error = error or failed
		groups.setdefault(reason, []).append(doc.name)
	lines = [
		_("{0}: switched {1}, start date {2}. Checked {3}, {4} documents.").format(
			_(doctype), _("on") if cint(frappe.db.get_single_value(SETTINGS, switch)) else _("off"),
			since or _("not set (every date counted)"), now_datetime().strftime("%d-%m-%Y %H:%M"), len(docs[:PREVIEW_CAP])),
		_("Tally is not asked here; before sending, ERP still asks Tally whether each one is there."),
	]
	if not companies:
		lines.append(_("No ERP company is matched to a Tally company."))
	if len(docs) > PREVIEW_CAP:
		lines.append(_("Only the first {0} documents were checked.").format(PREVIEW_CAP))
	ranked = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
	for reason, numbers in ranked[:PREVIEW_REASONS]:
		more = len(numbers) - PREVIEW_NUMBERS
		lines += ["", f"{len(numbers)} - {reason}",
			"    " + ", ".join(numbers[:PREVIEW_NUMBERS]) + (_(" and {0} more").format(more) if more > 0 else "")]
	if len(ranked) > PREVIEW_REASONS:
		lines += ["", _("{0} other reasons, {1} documents.").format(
			len(ranked) - PREVIEW_REASONS, sum(len(numbers) for _reason, numbers in ranked[PREVIEW_REASONS:]))]
	frappe.local.ts_tally_masters = None
	if error:
		frappe.log_error(title="Tally Sync: check what would be sent", message=error[1], reference_doctype=doctype,
			reference_name=error[0])
	frappe.db.set_single_value(SETTINGS, {"preview_result": xml.plain("\n".join(lines)), "preview_on": now_datetime()})
	frappe.db.commit()
	frappe.publish_realtime("ts_tally_preview_done", user=user)


def _preview_one(doctype, name, tally):
	"""Prepared and thrown away: nothing it writes is kept."""
	failed = None
	try:
		vouchers.BUILDERS[doctype](name, tally)
		reason = _("Would be sent")
	except vouchers.Hold as hold:
		reason = _("Needs attention: {0}").format(hold)
	except vouchers.Wait as wait:
		reason = _("Waits: {0}").format(wait)
	except Exception:
		failed = (name, frappe.get_traceback())
		reason = _("Could not be prepared (IT finds the cause in the Error Log)")
	finally:
		frappe.db.rollback()  # nothing it wrote is kept, and no lock is held into the next document
	return reason, failed
