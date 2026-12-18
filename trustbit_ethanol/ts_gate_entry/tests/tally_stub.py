"""A stand-in for TallyPrime: answers the three kinds of message the sync sends. As a function for the tests,
or as a small web server for the PowerShell program:  python tally_stub.py --port 9000 --company "TEST"

It behaves as the plan expects Tally to behave. How the real one behaves is proven on the client's TEST company."""

import argparse
import re
from html import unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
from xml.sax.saxutils import escape as _escape


def escape(text):
	return _escape(text, {'"': "&quot;"})  # as Tally does inside attributes


def _tag(text, name):
	match = re.search(rf"<{name}(?:\s[^>]*)?>(.*?)</{name}>", text, re.S)
	return unescape(match[1]) if match else ""


class FakeTally:
	def __init__(self, companies, ledgers=None, educational=False, masters=None):
		self.companies, self.ledgers, self.educational = list(companies), ledgers, educational
		self.masters = masters if masters is not None else {}  # tag -> [(name, parent, gstin, unit)], one book for all companies
		self.made = []  # masters created by import, in order
		self.vouchers, self.next_id = [], 100  # always adds a second copy when a message is repeated

	def post(self, body):
		text = body.decode("utf-8")
		if "<ID>All Masters</ID>" in text:
			return self._master(text)
		if "<TALLYREQUEST>Import</TALLYREQUEST>" in text:
			return self._import(text)
		if "BBPL List" in text:
			tag = re.search(r"<COLLECTION [^>]*><TYPE>(\w+)</TYPE>", text)[1]
			return self._collection("".join(
				f'<{tag} NAME="{escape(n)}"><PARENT>{escape(p)}</PARENT><PARTYGSTIN>{escape(g)}</PARTYGSTIN>'
				f"<BASEUNITS>{escape(u)}</BASEUNITS></{tag}>" for n, p, g, u in self.masters.get(tag, [])))
		if "BBPL Open Companies" in text:
			return self._collection("".join(
				f'<COMPANY NAME="{escape(c)}"><NAME TYPE="String">{escape(c)}</NAME><BBPLEDUCATIONAL TYPE="Logical">'
				f"{'Yes' if self.educational else 'No'}</BBPLEDUCATIONAL></COMPANY>" for c in self.companies))
		if "BBPL Find Voucher" in text:
			number = re.search(r"\$VoucherNumber = &quot;(.*?)&quot;", text)[1]
			references = {r.lower() for r in re.findall(r"\$Reference = &quot;(.*?)&quot;", text)}  # Tally compares without case
			company = _tag(text, "SVCURRENTCOMPANY")
			return self._collection("".join(
				f'<VOUCHER REMOTEID="{v["remote"]}" VCHTYPE="{v["type"]}"><DATE>{v["date"]}</DATE><VOUCHERNUMBER>'
				f'{escape(v["number"] or "")}</VOUCHERNUMBER><REFERENCE>{escape(v.get("reference") or "")}</REFERENCE>'
				f'<PARTYLEDGERNAME>{escape(v.get("party") or "")}</PARTYLEDGERNAME><MASTERID TYPE="Number"> {v["id"]}</MASTERID>'
				f'<ISCANCELLED TYPE="Logical">{"Yes" if v.get("cancelled") else "No"}</ISCANCELLED></VOUCHER>'
				for v in self.vouchers if v["company"] == company and (v["number"] == number or (v.get("reference") or "").lower() in references)))
		return b"<RESPONSE>Unknown Request, cannot be processed</RESPONSE>"

	def _collection(self, rows):
		return (
			"<ENVELOPE><HEADER><VERSION>1</VERSION><STATUS>1</STATUS></HEADER><BODY><DESC><CMPINFO><COMPANY>0</COMPANY>"
			"<GROUP>0</GROUP><LEDGER>0</LEDGER><GODOWN>0</GODOWN><STOCKITEM>0</STOCKITEM><UNIT>0</UNIT>"  # as TallyPrime 7.2 sends
			f"<VOUCHER>0</VOUCHER></CMPINFO></DESC><DATA><COLLECTION>{rows}</COLLECTION></DATA></BODY></ENVELOPE>"
		).encode()

	def _import(self, text):
		company = _tag(text, "SVCURRENTCOMPANY")
		if 'ACTION="Cancel"' in text:
			return self._cancel(text, company)
		names = [unescape(n) for n in re.findall(r"<LEDGERNAME>(.*?)</LEDGERNAME>", text)]
		missing = [n for n in names if self.ledgers is not None and n not in self.ledgers]
		items = [unescape(n) for n in re.findall(r"<STOCKITEMNAME>(.*?)</STOCKITEMNAME>", text)]
		known = {m[0] for m in self.masters.get("STOCKITEM", [])}
		missing += [n for n in items if self.masters and n not in known]
		if company not in self.companies:
			return self.answer(error=f"Could not set 'SVCurrentCompany' to '{escape(company)}'")
		if missing:
			return self.answer(error=f"Ledger '{escape(missing[0])}' does not exist!")
		if "<ISINVOICE>Yes</ISINVOICE>" in text:  # TallyPrime 7.2 skips these lines in an item invoice (18 Dec)
			text = re.sub(r"<ALLLEDGERENTRIES\.LIST>.*?</ALLLEDGERENTRIES\.LIST>", "", text)
		top = re.sub(r"<(BATCHALLOCATIONS|ACCOUNTINGALLOCATIONS|BILLALLOCATIONS)\.LIST>.*?</\1\.LIST>", "", text)
		if abs(sum(float(a) for a in re.findall(r"<AMOUNT>(.*?)</AMOUNT>", top))) > 0.001:
			return self.answer(exceptions=1)  # parked in Tally's import exceptions, not a voucher
		self.next_id += 1
		self.vouchers.append({
			"id": self.next_id, "company": company, "number": _tag(text, "VOUCHERNUMBER"), "date": _tag(text, "DATE"),
			"type": _tag(text, "VOUCHERTYPENAME"), "remote": re.search(r'REMOTEID="(.*?)"', text)[1], "ledgers": names,
			"reference": _tag(text, "REFERENCE"), "party": _tag(text, "PARTYLEDGERNAME"),
		})
		return self.answer(created=1, vch=self.next_id)

	def _cancel(self, text, company):
		attrs = dict(re.findall(r'(\w+)="(.*?)"', re.search(r"<VOUCHER [^>]*>", text)[0]))
		if company not in self.companies:
			return self.answer(error="Could not set 'SVCurrentCompany'")
		day = attrs["DATE"]
		found = [v for v in self.vouchers if v["company"] == company and v["number"] == unescape(attrs["TAGVALUE"])
			and v["type"] == unescape(attrs["VCHTYPE"]) and (not v["date"] or v["date"] == day)]
		if not found:
			return self.answer(error="Voucher does not exist!")
		for v in found:
			v["cancelled"] = True
		self.cancels = getattr(self, "cancels", 0) + 1
		return self.answer(altered=len(found), vch=found[-1]["id"])  # as TallyPrime 7.2 answers (18 Dec)

	def _master(self, text):
		tag, name = re.search(r'<TALLYMESSAGE><(\w+) NAME="(.*?)"', text).groups()
		name = unescape(name)
		if _tag(text, "SVCURRENTCOMPANY") not in self.companies:
			return self.answer(error="Could not set 'SVCurrentCompany'")
		if any(m[0].lower() == name.lower() for m in self.masters.get(tag, [])):
			return self.answer(error=f"{tag.title()} '{escape(name)}' already exists!")
		self.masters.setdefault(tag, []).append((name, _tag(text, "PARENT"), _tag(text, "PARTYGSTIN"), _tag(text, "BASEUNITS")))
		self.made.append((tag, name))
		if tag == "LEDGER" and self.ledgers is not None:
			self.ledgers.append(name)
		return self.answer(created=1)

	@staticmethod
	def answer(created=0, altered=0, ignored=0, vch=0, error="", exceptions=0, cancelled=0):
		return (
			f"<RESPONSE>{f'<LINEERROR>{error}</LINEERROR>' if error else ''}<CREATED>{created}</CREATED>"
			f"<ALTERED>{altered}</ALTERED><DELETED>0</DELETED><LASTVCHID>{vch}</LASTVCHID><LASTMID>0</LASTMID>"
			f"<COMBINED>0</COMBINED><IGNORED>{ignored}</IGNORED><ERRORS>{1 if error else 0}</ERRORS>"
			f"<CANCELLED>{cancelled}</CANCELLED><EXCEPTIONS>{exceptions}</EXCEPTIONS></RESPONSE>"
		).encode()


if __name__ == "__main__":
	ap = argparse.ArgumentParser()
	ap.add_argument("--port", type=int, default=9000)
	ap.add_argument("--bind", default="127.0.0.1")
	ap.add_argument("--company", action="append", required=True)
	args = ap.parse_args()
	tally = FakeTally(args.company)

	class Handler(BaseHTTPRequestHandler):
		def do_POST(self):
			reply = tally.post(self.rfile.read(int(self.headers["Content-Length"])))
			self.send_response(200)
			self.send_header("Content-Length", str(len(reply)))
			self.end_headers()
			self.wfile.write(reply)

	HTTPServer((args.bind, args.port), Handler).serve_forever()
