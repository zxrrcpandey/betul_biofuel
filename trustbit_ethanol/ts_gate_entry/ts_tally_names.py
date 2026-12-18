"""Which Tally name an ERP record has, per Tally company. Tally's lists are read into TS Tally Master;
the answers are kept in TS Tally Name Map, where an accountant can also choose a name by hand.

Before any list was read from a Tally company, ERP's own names are used as they are (step 1 behaviour).
After that a name is used only when it is in Tally's list, or chosen by a person, or created by ERP."""

import hashlib
import re

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from trustbit_ethanol.ts_gate_entry import ts_tally_xml as xml

MASTER, NAME_MAP, ENTRY, SETTINGS = "TS Tally Master", "TS Tally Name Map", "TS Tally Sync Entry", "TS Tally Sync Settings"
# ERP doctype -> the kind of Tally master that carries its name (any other party type is a ledger as well)
KIND = {"Item": "Stock Item", "UOM": "Unit"}
CREATABLE = ("Supplier", "Item", "UOM")
SETTLED = ("Matched", "Confirmed", "Created by ERP")
LIST_LIMIT = 50000


class Wait(Exception):
	"""A name is missing in Tally. The document waits; the text says for what."""


def kind_of(erp_doctype):
	return KIND.get(erp_doctype, "Ledger")


def norm(text):
	return " ".join(str(text or "").lower().split())


def loose(text):
	return re.sub(r"[^a-z0-9]", "", norm(text))


def map_key(tally_company, erp_doctype, erp_name):
	return hashlib.sha1(f"{norm(tally_company)}|{erp_doctype}|{erp_name}".encode()).hexdigest()


def have_lists(tally_company):
	return bool(frappe.db.exists(MASTER, {"tally_company": tally_company}))


def setting(field, default=""):
	return (frappe.db.get_single_value(SETTINGS, field, cache=False) or "").strip() or default


def masters(tally_company, kind):
	"""Tally's list of one kind, once per request."""
	if getattr(frappe.local, "ts_tally_masters", None) is None:
		frappe.local.ts_tally_masters = {}
	cache = frappe.local.ts_tally_masters
	if (tally_company, kind) not in cache:
		cache[(tally_company, kind)] = frappe.get_all(MASTER, filters={"tally_company": tally_company, "kind": kind},
			fields=["master_name", "parent_name", "gstin", "base_unit"], limit=0)
	return cache[(tally_company, kind)]


def groups_under(tally_company, root):
	"""The group and every group below it. With no group list, None: any parent is accepted."""
	children = {}
	for row in masters(tally_company, "Group"):
		children.setdefault(norm(row.parent_name), []).append(norm(row.master_name))
	if not children:
		return None
	found, todo = set(), [norm(root)]
	while todo:
		group = todo.pop()
		if group not in found:
			found.add(group)
			todo += children.get(group, [])
	return found


def map_row(tally_company, erp_doctype, erp_name):
	return frappe.db.get_value(NAME_MAP, {"map_key": map_key(tally_company, erp_doctype, erp_name)},
		["name", "status", "tally_name"], as_dict=True)


def save_map(tally_company, erp_doctype, erp_name, status, tally_name="", note=""):
	values = {"status": status, "tally_name": xml.plain(tally_name)[:140], "note": xml.plain(note)[:500]}
	row = map_row(tally_company, erp_doctype, erp_name)
	if row:
		if (row.status, row.tally_name) != (status, values["tally_name"]):
			frappe.db.set_value(NAME_MAP, row.name, values)
		return
	doc = frappe.get_doc({"doctype": NAME_MAP, "tally_company": tally_company, "erp_doctype": erp_doctype,
		"erp_name": erp_name, "kind": kind_of(erp_doctype), **values})
	doc.flags.from_sync = True
	doc.insert(ignore_permissions=True)


class Names:
	"""The Tally names one voucher needs. What is missing is collected, so one wait names all of it."""

	def __init__(self, company, tally_company):
		self.company, self.tally = company, tally_company
		self.lists = have_lists(tally_company)
		self.missing = []

	def done(self):
		if self.missing:
			raise Wait(_("Waiting for names in Tally ({0}): {1}").format(self.tally, "; ".join(self.missing[:6])))

	def get(self, erp_doctype, erp_name, label):
		"""`label` is the name ERP shows (supplier name, account name, item name)."""
		label = xml.clean(label or erp_name)
		if not self.lists:
			return label
		row = map_row(self.tally, erp_doctype, erp_name)
		if row and row.status in SETTLED:
			return row.tally_name
		status, tally_name, note = self._match(erp_doctype, erp_name, label)
		if status == "Not in Tally" and erp_doctype in CREATABLE and cint(frappe.db.get_single_value(SETTINGS, "erp_may_create")):
			status, note = "ERP creates it", _("ERP creates it in Tally.")
			note = ensure_master(erp_doctype, erp_name, self.company, self.tally) or note
		save_map(self.tally, erp_doctype, erp_name, status, tally_name, note)
		if status == "Matched":
			return tally_name
		self.missing.append(f"{_(erp_doctype)} {label}: {note}")
		return None

	def purchase_ledger(self, item_group):
		"""Chosen per item group by a person; a choice on a parent group covers its sub-groups."""
		group = item_group
		while group:
			row = map_row(self.tally, "Item Group", group)
			if row and row.status in SETTLED:
				return row.tally_name
			group = frappe.get_cached_value("Item Group", group, "parent_item_group")
		if item_group:
			save_map(self.tally, "Item Group", item_group, "Needs a person", "", _(
				"Choose the purchase ledger in Tally for this item group. It also covers its sub-groups."))
		self.missing.append(_("purchase ledger for item group {0}").format(item_group or "?"))
		return None

	def _match(self, erp_doctype, erp_name, label):
		kind = kind_of(erp_doctype)
		rows = masters(self.tally, kind)
		wanted = {norm(label), norm(erp_name)}
		exact = [r for r in rows if norm(r.master_name) in wanted]
		if erp_doctype == "Supplier":
			allowed = groups_under(self.tally, setting("supplier_group", "Sundry Creditors"))
			if allowed is not None:
				outside = [r for r in exact if norm(r.parent_name) not in allowed]
				if outside and len(outside) == len(exact):
					return "Needs a person", "", _("Tally has a ledger of this name under {0}, not under the supplier group.").format(
						outside[0].parent_name)
				exact = [r for r in exact if r not in outside]
			gstin = supplier_gstin(erp_name)
			same_gstin = [r for r in rows if gstin and r.gstin == gstin and (allowed is None or norm(r.parent_name) in allowed)]
			if len(same_gstin) == 1 and (not exact or exact == same_gstin):
				return "Matched", same_gstin[0].master_name, ""
			if len(same_gstin) > 1 and not exact:
				return "Needs a person", "", _("Tally has more than one ledger with this GSTIN: {0}. Choose one.").format(
					", ".join(r.master_name for r in same_gstin[:5]))
			if same_gstin and exact and exact != same_gstin:
				return "Needs a person", "", _("Tally's {0} has this name, but {1} has this supplier's GSTIN. Choose one.").format(
					exact[0].master_name, same_gstin[0].master_name)
			if len(exact) == 1 and gstin and exact[0].gstin and exact[0].gstin != gstin:
				return "Needs a person", "", _("Tally's {0} has GSTIN {1}, ERP has {2}. Choose the right ledger.").format(
					exact[0].master_name, exact[0].gstin, gstin)
			if exact and shared_supplier_name(erp_name):
				return "Needs a person", "", _("Two suppliers in ERP have this name. Choose the ledger of this one.")
		if len(exact) == 1:
			return "Matched", exact[0].master_name, ""
		if exact:
			return "Needs a person", "", _("Tally has more than one: {0}. Choose one.").format(", ".join(r.master_name for r in exact[:5]))
		near = [r for r in rows if loose(r.master_name) and loose(r.master_name) in {loose(label), loose(erp_name)}]
		if len(near) == 1:
			return "Suggested", near[0].master_name, _("Tally has {0}. Confirm it here, or choose another.").format(near[0].master_name)
		if near:
			return "Needs a person", "", _("Tally has similar names: {0}. Choose one.").format(", ".join(r.master_name for r in near[:5]))
		return "Not in Tally", "", _("Not in Tally's list. Choose the name in Tally here.")


def supplier_gstin(name):
	if not frappe.get_meta("Supplier").has_field("gstin"):
		return ""
	return (frappe.db.get_value("Supplier", name, "gstin") or "").strip().upper()


def shared_supplier_name(name):
	label = frappe.db.get_value("Supplier", name, "supplier_name")
	return bool(label) and frappe.db.count("Supplier", {"supplier_name": label}) > 1


# ------------------------------------------------------------------- masters
def ensure_master(erp_doctype, erp_name, company, tally_company):
	"""A creation entry for one master, once per Tally company. Returns a note when it went wrong before."""
	key = f"{erp_doctype}|{erp_name}|Create|{norm(tally_company)}"
	row = frappe.db.get_value(ENTRY, {"dedupe_key": key}, ["name", "status"], as_dict=True)
	if row:
		return _("Creating it in Tally failed, see {0}.").format(row.name) if row.status == "Needs attention" else ""
	entry = frappe.get_doc({"doctype": ENTRY, "action": "Create", "reference_doctype": erp_doctype, "reference_name": erp_name,
		"company": company, "tally_company": tally_company, "status": "Ready", "posting_date": now_datetime().date(),
		"reason": _("A name a document needs. Tally keeps one master per name, so it is never made twice.")})
	entry.flags.from_sync = True
	entry.insert(ignore_permissions=True)
	return ""


def title(value):
	"""A new master's name: the same text is sent to Tally and kept here."""
	return xml.plain(xml.clean(value))[:140]


def master_for(erp_doctype, erp_name, company, tally_company):
	"""(kind, Tally name, fields) for a new master; raises Wait when the master itself needs a name."""
	if erp_doctype == "UOM":
		whole = cint(frappe.db.get_value("UOM", erp_name, "must_be_whole_number"))
		return "Unit", title(erp_name), [("ISSIMPLEUNIT", "Yes"), ("DECIMALPLACES", "0" if whole else "3")]
	if erp_doctype == "Supplier":
		supplier = frappe.get_doc("Supplier", erp_name)
		gstin = supplier_gstin(erp_name)
		label = supplier.name if shared_supplier_name(erp_name) else (supplier.supplier_name or erp_name)
		return "Ledger", title(label), [
			("PARENT", setting("supplier_group", "Sundry Creditors")), ("ISBILLWISEON", "Yes"),
			("GSTREGISTRATIONTYPE", "Regular" if gstin else "Unregistered"), ("PARTYGSTIN", gstin),
		]
	item = frappe.get_doc("Item", erp_name)
	names = Names(company, tally_company)
	unit = names.get("UOM", item.stock_uom, item.stock_uom)
	names.done()
	label = title(item.item_name or item.name)
	if frappe.db.count("Item", {"item_name": item.item_name}) > 1:
		label = title(item.name)  # two ERP items of one name would meet in one Tally item
	return "Stock Item", label, [("PARENT", setting("stock_group")), ("BASEUNITS", unit)]


def created(entry, tally_name):
	"""A master ERP made is now in Tally: remember the name and add it to the list."""
	kind = kind_of(entry.reference_doctype)
	row = map_row(entry.tally_company, entry.reference_doctype, entry.reference_name)
	if not (row and row.status in ("Matched", "Confirmed")):  # a person's or Tally's own choice stays
		save_map(entry.tally_company, entry.reference_doctype, entry.reference_name, "Created by ERP", tally_name)
	if not frappe.db.exists(MASTER, {"tally_company": entry.tally_company, "kind": kind, "master_name": tally_name}):
		supplier = entry.reference_doctype == "Supplier"
		parent = setting("supplier_group", "Sundry Creditors") if supplier else ""
		gstin = supplier_gstin(entry.reference_name) if supplier else ""
		_insert_masters(entry.tally_company, kind, [{"name": tally_name, "parent": parent, "gstin": gstin, "unit": ""}])


# --------------------------------------------------------------------- lists
def store_list(tally_company, kind, rows):
	"""Tally's whole list of one kind replaces the one kept. Automatic matches are made again.
	Returns False for an empty list where one was kept before: that is kept, not wiped."""
	if not rows and frappe.db.exists(MASTER, {"tally_company": tally_company, "kind": kind}):
		return False
	frappe.db.delete(MASTER, {"tally_company": tally_company, "kind": kind})
	_insert_masters(tally_company, kind, rows[:LIST_LIMIT])
	frappe.db.delete(NAME_MAP, {"tally_company": tally_company, "kind": kind, "status": ("in", ("Matched", "Suggested"))})
	frappe.local.ts_tally_masters = None
	return True


def _insert_masters(tally_company, kind, rows):
	now, user = now_datetime(), frappe.session.user
	values = [
		(frappe.generate_hash(length=12), now, now, user, user, tally_company, kind,
			row["name"][:140], (row["parent"] or "")[:140], (row["gstin"] or "")[:20], (row["unit"] or "")[:140])
		for row in rows
	]
	frappe.db.bulk_insert(MASTER, ["name", "creation", "modified", "owner", "modified_by", "tally_company", "kind",
		"master_name", "parent_name", "gstin", "base_unit"], values)
	frappe.local.ts_tally_masters = None


# ---------------------------------------------------------------------- desk
@frappe.whitelist()
def tally_names_for(name):
	"""The names a person can choose from on a Tally Name Map row."""
	frappe.has_permission(NAME_MAP, "write", doc=name, throw=True)
	row = frappe.get_doc(NAME_MAP, name)
	return sorted({r.master_name for r in masters(row.tally_company, row.kind)})
