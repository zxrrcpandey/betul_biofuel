# Copyright (c) 2026, Trustbit Software and contributors
# NRGP Phase N2 — G2/G1 gate endorsement of non-returnable dispatches
# (v2.54.0). OUT legs only: there is no return.
#
# Doctrine (same as ts_rgp_gate):
# - POST-only + in-body re-assert (L366/376) + has_permission ptype="read"
#   (guards hold read-only DocPerms BY DESIGN; authorization is the role
#   gate, L-1) + role gate + FOR-UPDATE locked read (L362/M-3).
# - Control-plane trios written ONLY via db_set; the Material Issue posts
#   BEFORE the G1 stamps, and status flips LAST (L288) — a ledger failure
#   fails the whole endorsement, never a stamped exit with an unmoved ledger.
# - NOT flag-gated (D3-4): endorsement continues an already-issued pass.

import frappe
from frappe import _
from frappe.utils import cstr

# Shared single-source imports (L-1 — never re-declare)
from trustbit_ethanol.ts_gate_entry.ts_rgp import (
	G1_GATE_ROLES,
	G2_GATE_ROLES,
	_require_post,
	_require_role,
)
from trustbit_ethanol.ts_gate_entry.ts_rgp_gate import _stamp
from trustbit_ethanol.ts_gate_entry.ts_nrgp import NRGP_DOCTYPE, _locked_doc
from trustbit_ethanol.ts_gate_entry.doctype.ts_non_returnable_gate_pass.ts_non_returnable_gate_pass import (
	_nrgp_log,
)


@frappe.whitelist(methods=["POST"])
def nrgp_gate_out(nrgp, checkpoint, remark=""):
	"""Endorse a non-returnable dispatch OUT. checkpoint 'G2' (plant gate,
	first): Issued → Out of Plant. 'G1' (campus gate, final): posts the
	Material Issue, then Out of Plant → Dispatched - Closed."""
	_require_post()
	if checkpoint not in ("G1", "G2"):
		frappe.throw(_("Invalid checkpoint."))
	_require_role(G2_GATE_ROLES if checkpoint == "G2" else G1_GATE_ROLES)
	frappe.has_permission(NRGP_DOCTYPE, doc=nrgp, ptype="read", throw=True)

	doc = _locked_doc(nrgp)
	if doc.docstatus != 1:
		frappe.throw(_("Pass is not submitted."))

	if checkpoint == "G2":
		if (doc.status or "") != "Issued":
			frappe.throw(_("G2 can endorse OUT only an Issued pass "
				"(status: {0}).").format(doc.status))
		if doc.g2_out_by:
			frappe.throw(_("Already endorsed OUT at G2 by {0}.").format(doc.g2_out_by))
		_stamp(doc, "g2_out", remark)
		doc.db_set("status", "Out of Plant", update_modified=True)
		_nrgp_log(doc, "Gate Out Endorsed", "Issued", "Out of Plant",
			comment=_("G2 plant-gate exit endorsed. {0}").format(cstr(remark)[:140]))
		return {"status": "Out of Plant"}

	# G1 — final campus exit: ledger FIRST (L288), then stamps, then status.
	if (doc.status or "") != "Out of Plant":
		frappe.throw(_("G1 endorses the final exit only after G2 "
			"(status: {0}).").format(doc.status))
	if doc.g1_out_by:
		frappe.throw(_("Already endorsed OUT at G1 by {0}.").format(doc.g1_out_by))

	from trustbit_ethanol.ts_gate_entry.ts_nrgp_stock import make_issue_entry
	se_name = make_issue_entry(doc)  # throws on ledger failure — atomic
	if se_name:
		doc.db_set("stock_entry", se_name, update_modified=True)
	_stamp(doc, "g1_out", remark)
	doc.db_set("status", "Dispatched - Closed", update_modified=True)
	_nrgp_log(doc, "Gate Out Endorsed", "Out of Plant", "Dispatched - Closed",
		comment=(_("G1 final exit — material dispatched permanently. "
			"Stock issued via {0}. {1}").format(se_name, cstr(remark)[:140])
			if se_name else
			_("G1 final exit — material dispatched permanently "
			  "(register-only: no stock lines). {0}").format(cstr(remark)[:140])))
	return {"status": "Dispatched - Closed", "stock_entry": se_name}
