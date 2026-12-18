"""Messages for TallyPrime and the reading of its answers. Pure functions: no database, no permissions.

The renderer builds strings, not an XML tree, because Tally's own files carry character references that a
standard XML writer refuses. Every ERP value therefore goes through `esc`, the one escape function."""

import re
from datetime import date

from lxml import etree

_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff￾￿]+")
_BAD_REF = re.compile(rb"&#(?:x0*(?:[0-8bcef]|1[0-9a-f])|0*(?:[0-8]|1[124-9]|2[0-9]|3[01]));", re.I)
_COUNTS = ("CREATED", "ALTERED", "DELETED", "CANCELLED", "IGNORED", "ERRORS", "EXCEPTIONS")
ERROR_LIMIT = 500


def clean(value):
	"""One line of text without control characters."""
	return " ".join(_CONTROL.sub(" ", str(value if value is not None else "")).split())


def plain(value):
	"""Text from outside, stored to be shown on a desk form: without angle brackets, lines kept."""
	return _CONTROL.sub(lambda m: m[0] if m[0] == "\n" else " ", str(value or "")).replace("<", "(").replace(">", ")")


def esc(value):
	return (
		clean(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
		.replace('"', "&quot;").replace("'", "&apos;")
	)


def _day(value):
	return value.strftime("%Y%m%d")


def _money(value):
	return f"{value:.2f}"


# ------------------------------------------------------------------ messages
def voucher_message(v):
	"""One voucher in one import message. In Tally a debit is a negative amount with ISDEEMEDPOSITIVE Yes."""
	lines = []
	# in an item invoice Tally reads only LEDGERENTRIES, in every other voucher ALLLEDGERENTRIES
	tag = "LEDGERENTRIES.LIST" if v.get("inventory") else "ALLLEDGERENTRIES.LIST"
	for line in v["lines"]:
		debit = line["debit"] > 0
		lines.append(
			f"<{tag}>"
			f"<LEDGERNAME>{esc(line['ledger'])}</LEDGERNAME>"
			f"<ISDEEMEDPOSITIVE>{'Yes' if debit else 'No'}</ISDEEMEDPOSITIVE>"
			f"<ISPARTYLEDGER>{'Yes' if line['is_party'] else 'No'}</ISPARTYLEDGER>"
			f"<AMOUNT>{_money(-line['debit'] if debit else line['credit'])}</AMOUNT>"
			+ (_bill(line["bill"], -line["debit"] if debit else line["credit"]) if line.get("bill") else "")
			+ f"</{tag}>"
		)
	party = next((line["ledger"] for line in v["lines"] if line["is_party"]), "")
	vtype = esc(v["voucher_type"])
	view = "Invoice Voucher View" if v.get("inventory") else "Accounting Voucher View"
	reference = v["reference"] if "reference" in v else v["number"]
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
		"<ID>Vouchers</ID></HEADER><BODY><DESC><STATICVARIABLES>"
		f"<SVCURRENTCOMPANY>{esc(v['tally_company'])}</SVCURRENTCOMPANY>"
		"</STATICVARIABLES></DESC><DATA><TALLYMESSAGE>"
		f'<VOUCHER REMOTEID="{esc(v["remote_id"])}" VCHTYPE="{vtype}" ACTION="Create" '
		f'OBJVIEW="{view}">'
		f"<DATE>{_day(v['date'])}</DATE><EFFECTIVEDATE>{_day(v['date'])}</EFFECTIVEDATE>"
		f"<VOUCHERTYPENAME>{vtype}</VOUCHERTYPENAME><VOUCHERNUMBER>{esc(v['number'])}</VOUCHERNUMBER>"
		f"<REFERENCE>{esc(reference)}</REFERENCE>"
		+ (f"<REFERENCEDATE>{_day(v['reference_date'])}</REFERENCEDATE>" if v.get("reference_date") else "")
		+ (f"<PARTYLEDGERNAME>{esc(party)}</PARTYLEDGERNAME>" if party else "")
		+ ("<ISINVOICE>Yes</ISINVOICE>" if v.get("inventory") else "")
		+ f"<PERSISTEDVIEW>{view}</PERSISTEDVIEW>"
		f"<NARRATION>{esc(v['narration'])}</NARRATION>" + "".join(lines)
		+ "".join(_stock_line(line) for line in v.get("inventory") or []) + "</VOUCHER>"
		"</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
	).encode("utf-8")


def cancel_message(tally_company, voucher_type, number, posting_date):
	"""Cancel one voucher that ERP posted: Tally keeps it, marked cancelled, with its number."""
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
		"<ID>Vouchers</ID></HEADER><BODY><DESC><STATICVARIABLES>"
		f"<SVCURRENTCOMPANY>{esc(tally_company)}</SVCURRENTCOMPANY>"
		"</STATICVARIABLES></DESC><DATA><TALLYMESSAGE>"
		f'<VOUCHER DATE="{_day(posting_date)}" TAGNAME="Voucher Number" TAGVALUE="{esc(number)}" '
		f'VCHTYPE="{esc(voucher_type)}" ACTION="Cancel"><NARRATION>{esc("Cancelled in ERP: " + number)}</NARRATION></VOUCHER>'
		"</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
	).encode("utf-8")


def _bill(name, amount):
	return (
		f"<BILLALLOCATIONS.LIST><NAME>{esc(name)}</NAME><BILLTYPE>New Ref</BILLTYPE>"
		f"<AMOUNT>{_money(amount)}</AMOUNT></BILLALLOCATIONS.LIST>"
	)


def _qty(value, unit):
	return f"{value:.3f}".rstrip("0").rstrip(".") + f" {esc(unit)}"


def _stock_line(line):
	"""One purchased item: quantity into the godown, value to the purchase ledger."""
	amount, qty = _money(-line["amount"]), _qty(line["qty"], line["unit"])
	rate = f"{line['amount'] / line['qty']:.5f}".rstrip("0").rstrip(".")
	return (
		"<ALLINVENTORYENTRIES.LIST>"
		f"<STOCKITEMNAME>{esc(line['item'])}</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>"
		f"<RATE>{rate}/{esc(line['unit'])}</RATE><AMOUNT>{amount}</AMOUNT>"
		f"<ACTUALQTY>{qty}</ACTUALQTY><BILLEDQTY>{qty}</BILLEDQTY>"
		f"<BATCHALLOCATIONS.LIST><GODOWNNAME>{esc(line['godown'])}</GODOWNNAME><AMOUNT>{amount}</AMOUNT>"
		f"<ACTUALQTY>{qty}</ACTUALQTY><BILLEDQTY>{qty}</BILLEDQTY></BATCHALLOCATIONS.LIST>"
		f"<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{esc(line['ledger'])}</LEDGERNAME>"
		f"<ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>{amount}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST>"
		"</ALLINVENTORYENTRIES.LIST>"
	)


# Tally kind -> (tag, the fields its list brings)
LISTS = {
	"Group": ("GROUP", "Name, Parent"),
	"Ledger": ("LEDGER", "Name, Parent, PartyGSTIN"),
	"Stock Item": ("STOCKITEM", "Name, Parent, BaseUnits"),
	"Unit": ("UNIT", "Name"),
	"Godown": ("GODOWN", "Name"),
}


def master_message(tally_company, kind, name, fields):
	"""One new master. Tally keeps one master per name, so sending it again cannot make a second one.
	`fields` are (tag, value) pairs; the tags are written in code, only the values come from ERP."""
	tag = LISTS[kind][0]
	title = f"<NAME>{esc(name)}</NAME>" if kind == "Unit" else f"<NAME.LIST><NAME>{esc(name)}</NAME></NAME.LIST>"
	inner = "".join(f"<{key}>{esc(value)}</{key}>" for key, value in fields if value not in (None, ""))
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Import</TALLYREQUEST><TYPE>Data</TYPE>"
		"<ID>All Masters</ID></HEADER><BODY><DESC><STATICVARIABLES>"
		f"<SVCURRENTCOMPANY>{esc(tally_company)}</SVCURRENTCOMPANY>"
		"</STATICVARIABLES></DESC><DATA><TALLYMESSAGE>"
		f'<{tag} NAME="{esc(name)}" ACTION="Create">{title}{inner}</{tag}>'
		"</TALLYMESSAGE></DATA></BODY></ENVELOPE>"
	).encode("utf-8")


def _collection_message(name, statics, definition):
	return (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>"
		f"<ID>{name}</ID></HEADER><BODY><DESC><STATICVARIABLES>"
		f"<SVEXPORTFORMAT>XML (Data Interchange)</SVEXPORTFORMAT>{statics}</STATICVARIABLES>"
		f"<TDL><TDLMESSAGE>{definition}</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
	).encode("utf-8")


def companies_message():
	"""Which companies are open, and whether Tally runs without a licence seat (Educational mode)."""
	return _collection_message(
		"BBPL Open Companies", "",
		'<COLLECTION NAME="BBPL Open Companies" ISMODIFY="No"><TYPE>Company</TYPE><FETCH>Name</FETCH>'
		"<COMPUTE>BBPLEducational : $$LicenseInfo:IsEducationalMode</COMPUTE></COLLECTION>",
	)


def list_message(tally_company, kind):
	"""Read only: every master of one kind in one company."""
	tag, fetch = LISTS[kind]
	return _collection_message(
		"BBPL List", f"<SVCURRENTCOMPANY>{esc(tally_company)}</SVCURRENTCOMPANY>",
		f'<COLLECTION NAME="BBPL List" ISMODIFY="No"><TYPE>{tag}</TYPE><FETCH>{fetch}</FETCH></COLLECTION>',
	)


def find_message(tally_company, number, remote_id, posting_date, bill=""):
	"""Read only: the vouchers of that financial year which carry this ERP number or id.

	The whole year is searched, so an accountant who moved the voucher to another day does not cause a
	second posting. The two values sit inside Tally formulas; `_formula` keeps them plain."""
	start = posting_date.year if posting_date.month > 3 else posting_date.year - 1
	number, remote_id = _formula(number), _formula(remote_id)
	same_bill = f" OR $Reference = &quot;{_formula(bill)}&quot;" if bill else ""  # a purchase keyed by hand or by Excel
	return _collection_message(
		"BBPL Find Voucher",
		f"<SVCURRENTCOMPANY>{esc(tally_company)}</SVCURRENTCOMPANY>"
		f'<SVFROMDATE TYPE="Date">{_day(date(start, 4, 1))}</SVFROMDATE>'
		f'<SVTODATE TYPE="Date">{_day(date(start + 1, 3, 31))}</SVTODATE>',
		'<COLLECTION NAME="BBPL Find Voucher" ISMODIFY="No"><TYPE>Voucher</TYPE>'
		"<FETCH>VoucherNumber, Reference, RemoteID, MasterID, Date, VoucherTypeName, PartyLedgerName, IsCancelled</FETCH>"
		"<FILTER>BBPLSameVoucher</FILTER></COLLECTION>"
		'<SYSTEM TYPE="Formulae" NAME="BBPLSameVoucher">'
		f"$VoucherNumber = &quot;{number}&quot; OR $Reference = &quot;{number}&quot; "
		f"OR $RemoteID = &quot;{remote_id}&quot;{same_bill}</SYSTEM>",
	)


def _formula(value):
	text = clean(value)
	if not re.fullmatch(r"[A-Za-z0-9/_. -]{1,140}", text):
		raise ValueError("This number cannot be used in a Tally search.")
	return text


# ------------------------------------------------------------------- answers
def _utf8(raw):
	if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
		return raw.decode("utf-16", "replace").encode("utf-8")
	if raw[:200].count(b"\x00") > 20:
		return raw.decode("utf-16-le", "replace").encode("utf-8")
	return raw


def _tree(raw, strict=False):
	if not raw or not raw.strip():
		return None
	raw = _utf8(raw)
	raw = re.sub(rb"^(?:\xef\xbb\xbf)?\s*<\?xml[^>]*\?>", b"", raw.lstrip())
	raw = _BAD_REF.sub(b"", raw)
	parser = etree.XMLParser(
		recover=not strict, resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, encoding="utf-8"
	)
	try:
		return etree.fromstring(raw, parser)
	except (etree.XMLSyntaxError, ValueError):
		return None


def _complete(raw):
	"""A cut-off answer must not count as one: the recovering parser would repair it silently."""
	if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or raw[:200].count(b"\x00") > 20:
		raw = raw.replace(b"\x00", b"")
	return raw.rstrip().upper().endswith((b"</ENVELOPE>", b"</RESPONSE>"))


def _text(node, limit=200):
	"""A node's own text only, cut before anything else is done with it."""
	return plain(clean((node.text or "")[:limit]))


def _whole(text):
	return int(text) if re.fullmatch(r"-?\d{1,9}", text) else 0


def read_import_answer(raw):
	"""{readable, created, altered, ..., voucher_id, error}. `readable` is False unless Tally's counts are there."""
	out = {key.lower(): 0 for key in _COUNTS}
	out.update(readable=False, voucher_id="", error="")
	tree = _tree(raw)
	if tree is None:
		return out
	errors, seen = [], set()
	for node in tree.iter(etree.Element):
		tag = node.tag.upper()
		if tag in _COUNTS:
			out[tag.lower()] += _whole(_text(node, 20))
			seen.add(tag)
		elif tag == "LASTVCHID":
			out["voucher_id"] = _text(node, 40)
		elif tag == "LINEERROR":
			if len(errors) < 20:
				errors.append(_text(node, ERROR_LIMIT))
			else:
				errors.append("")
	out["error"] = "; ".join(e for e in errors if e)[:ERROR_LIMIT]
	out["readable"] = "CREATED" in seen and _complete(raw)
	# Tally can answer with an error line and an error count of 0
	if errors and not out["errors"]:
		out["errors"] = len(errors)
	return out


def _collection(raw, tag):
	"""The rows of a collection answer, or None when the answer does not prove anything."""
	tree = _tree(raw)
	if tree is None or not _complete(raw):
		return None
	status = tree.find("./HEADER/STATUS")
	if status is None or _text(status) != "1" or tree.find(".//COLLECTION") is None:
		return None
	if tree.find(".//LINEERROR") is not None:
		return None
	return [node for node in tree.iter(etree.Element) if node.tag.upper() == tag and node.getparent().tag.upper() == "COLLECTION"]


def _child(node, name):
	for child in node:
		if isinstance(child.tag, str) and child.tag.upper() == name:
			return _text(child)
	return plain(clean((node.get(name) or "")[:200]))


def read_companies(raw):
	"""(open company names, Educational mode?) or (None, False) when the answer is not usable."""
	rows = _collection(raw, "COMPANY")
	if rows is None:
		return None, False
	names = [name for name in (_child(row, "NAME") for row in rows) if name]
	return names, any(_child(row, "BBPLEDUCATIONAL").lower() in ("yes", "1") for row in rows)


def read_found(raw, number, remote_id, with_cancelled=False):
	"""Tally ids of the matching vouchers, or None when the answer is not usable. Matched again here,
	so the result does not rest on Tally's filter alone. With `with_cancelled`: [(id, cancelled?)]."""
	rows = _collection(raw, "VOUCHER")
	if rows is None:
		return None
	return [
		(_child(row, "MASTERID") or "?", _cancelled(row)) if with_cancelled else _child(row, "MASTERID") or "?"
		for row in rows
		if number.lower() in (_child(row, "VOUCHERNUMBER").lower(), _child(row, "REFERENCE").lower()) or _child(row, "REMOTEID") == remote_id
	]


def _cancelled(row):
	return _child(row, "ISCANCELLED").lower() in ("yes", "1")


def read_same_bill(raw, number, remote_id, bill):
	"""[(Tally id, party)] of other vouchers carrying this supplier bill number, or None when not usable."""
	rows = _collection(raw, "VOUCHER")
	if rows is None:
		return None
	return [
		(_child(row, "MASTERID") or "?", _child(row, "PARTYLEDGERNAME"))
		for row in rows
		if _child(row, "REFERENCE").lower() == bill.lower() and _child(row, "REMOTEID") != remote_id and not _cancelled(row)
		and number.lower() not in (_child(row, "VOUCHERNUMBER").lower(), _child(row, "REFERENCE").lower())
	]


def read_list(raw, kind):
	"""[{name, parent, gstin, unit}] of one kind, or None when the answer is not usable."""
	tag = LISTS[kind][0]
	rows = _collection(raw, tag)
	if rows is None:
		return None
	# Tally's own summary in front names every kind once (<CMPINFO>..<LEDGER>0</LEDGER>..): it is not a row
	body = re.sub(rb"<CMPINFO>.*?</CMPINFO>", b"", _utf8(raw), count=1, flags=re.I | re.S)
	if len(rows) < len(re.findall(rb"<" + tag.encode() + rb"[\s>]", body, re.I)):
		return None  # the reader had to skip damaged rows: a partial list is not Tally's list
	if _tree(raw, strict=True) is None:
		return None  # a list is used only when it reads without any repair
	out = []
	for row in rows:
		name = _child(row, "NAME")
		if name:
			out.append({"name": name, "parent": _child(row, "PARENT"), "gstin": _child(row, "PARTYGSTIN").upper(),
				"unit": _child(row, "BASEUNITS")})
	return out
