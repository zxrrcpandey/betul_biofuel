import random
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime, time_diff_in_seconds, getdate, nowtime, flt, cint


# v2.8.3 Two-Pass Gate Flow role constants
TWO_PASS_G2_ROLE = "G2 Gate Operator"
TWO_PASS_G1_ROLE = "G1 Security"

# v2.18.0 Non-Raw-Material Stores-approved exit
NON_RM_PURPOSE = "Non-Raw Material"
# Who may allow a Non-RM / held-grain vehicle out. v2.80.0 (client request,
# 1 Nov 2026): G2 only — Stores has no exit power. G2 normally does it in the
# same click as "Record G2 Exit" (see _g2_exit_kind).
G2_EXIT_ROLES = (TWO_PASS_G2_ROLE,)
# Who may link the Sales Invoice and let a Stock OUT (sales) truck out (v2.86.0):
# G2; IT Head / System Manager only as break-glass, like Record G2 Exit.
MARK_EXIT_MATERIAL_ROLES = (TWO_PASS_G2_ROLE, "IT Head", "System Manager")
# Invoice vs weighbridge: within this many percent the truck goes (with a bell).
SALES_OUT_TOLERANCE_PCT = 0.5
# Statuses that mean the vehicle has already left — never re-process exit from these.
_EXITED_STATUSES = ("Plant Exited", "Campus Exited", "Exited")


def _two_pass_flag_on():
	"""v2.8.3: feature flag for two-pass material gate flow.
	Fail-closed: any exception treated as OFF (legacy behavior preserved).
	Lesson 171/172: tabSingles has no `modified` column; Check fields return 0 not None."""
	try:
		return bool(frappe.db.get_single_value("TS Settings", "ts_two_pass_gates_enabled"))
	except Exception:
		return False


class TSToken(Document):
	def before_insert(self):
		self._check_blacklist()
		self.generate_token_number()
		# Post-dated entry: use user-provided dates if set, otherwise current
		if not self.entry_date:
			self.entry_date = getdate()
		if not self.entry_time:
			self.entry_time = nowtime()
		if not self.g1_entry_time:
			self.g1_entry_time = now_datetime()
		self.status = "Token Generated"

		# Gate Pass: set initial status
		if self.entry_type == "Gate Pass":
			self.gate_pass_status = "Inside Campus"

			# Auto-fill from TS Visitor master if linked
			if self.visitor and not self.visitor_name:
				visitor = frappe.get_doc("TS Visitor", self.visitor)
				self.visitor_name = visitor.visitor_name
				self.visitor_company = self.visitor_company or visitor.visitor_company
				self.contact_number = self.contact_number or visitor.contact_number
				self.id_proof_type = self.id_proof_type or visitor.id_proof_type
				self.id_proof_number = self.id_proof_number or visitor.id_proof_number
				if not self.visitor_photo and visitor.visitor_photo:
					self.visitor_photo = visitor.visitor_photo

			# Auto-create TS Visitor master for new visitors
			if not self.visitor and self.visitor_name:
				existing = frappe.db.get_value(
					"TS Visitor",
					{"visitor_name": self.visitor_name, "contact_number": self.contact_number or ""},
					"name"
				)
				if existing:
					self.visitor = existing
				else:
					new_visitor = frappe.get_doc({
						"doctype": "TS Visitor",
						"visitor_name": self.visitor_name,
						"visitor_company": self.visitor_company,
						"contact_number": self.contact_number,
						"id_proof_type": self.id_proof_type,
						"id_proof_number": self.id_proof_number,
						"visitor_photo": self.visitor_photo,
						"first_visit_date": getdate(),
					})
					new_visitor.insert(ignore_permissions=True)
					self.visitor = new_visitor.name

			# Admin Reception: auto-set destination to Admin Office
			if frappe.session.user != "Administrator":
				user_roles = set(frappe.get_roles())
				is_admin_reception = "Admin Reception" in user_roles
				is_g1 = "G1 Security" in user_roles
				if is_admin_reception and not is_g1 and not self.destination:
					self.destination = "Admin Office"

		# Auto-fill host name from destination default
		if self.entry_type == "Gate Pass" and self.destination:
			default_host = frappe.db.get_value(
				"TS Gate Pass Destination", self.destination, "default_host"
			)
			if default_host and not self.host_name:
				self.host_name = default_host

	def _check_blacklist(self):
		"""Block token creation for blacklisted vehicles or drivers.
		vehicle_number is now Data field — lookup by name match in Vehicle Master.
		Driver check only if driver Link is set (filled at G2).
		"""
		if self.vehicle_number:
			# vehicle_number is Data — check if it exists in Vehicle Master and is blacklisted
			bl = frappe.db.get_value(
				"TS Vehicle Master", self.vehicle_number,
				["is_blacklisted", "blacklist_reason"], as_dict=True
			)
			if bl and bl.is_blacklisted:
				reason = bl.blacklist_reason or "No reason specified"
				frappe.throw(
					f"Vehicle <b>{self.vehicle_number}</b> is blacklisted and cannot enter the premises.<br><br>"
					f"<b>Reason:</b> {reason}<br><br>"
					f"Contact IT Head to resolve.",
					title="Blacklisted Vehicle"
				)

		if self.driver:
			bl = frappe.db.get_value(
				"TS Driver Master", self.driver,
				["is_blacklisted", "blacklist_reason"], as_dict=True
			)
			if bl and bl.is_blacklisted:
				reason = bl.blacklist_reason or "No reason specified"
				frappe.throw(
					f"Driver <b>{self.driver}</b> is blacklisted and cannot enter the premises.<br><br>"
					f"<b>Reason:</b> {reason}<br><br>"
					f"Contact IT Head to resolve.",
					title="Blacklisted Driver"
				)

	def generate_token_number(self):
		# Format: BBPL-TKN-YYYY-NNNNN (sequential per year)
		year = getdate(self.entry_date).strftime("%Y") if self.entry_date else getdate().strftime("%Y")
		prefix = f"BBPL-TKN-{year}-"

		# Get next sequential number
		last = frappe.db.sql(
			"SELECT name FROM `tabTS Token` WHERE name LIKE %s ORDER BY name DESC LIMIT 1",
			prefix + "%", as_list=True
		)

		if last and last[0][0]:
			try:
				last_num = int(last[0][0].split("-")[-1])
			except (ValueError, IndexError):
				last_num = 0
		else:
			last_num = 0

		next_num = last_num + 1
		token = f"{prefix}{next_num:05d}"

		# Safety: ensure uniqueness
		for _ in range(100):
			if not frappe.db.exists("TS Token", token):
				self.token_number = token
				return
			next_num += 1
			token = f"{prefix}{next_num:05d}"

		frappe.throw("Could not generate unique token number. Please try again.")

	def validate(self):
		# Post-dated entry: validate date (past dates need approval, future dates blocked)
		if self.entry_date and getdate(self.entry_date) != getdate():
			from trustbit_ethanol.ts_gate_entry.ts_post_dated import validate_post_dated_date
			validate_post_dated_date("TS Token", self.entry_date)

		if self.entry_type == "Material":
			if not self.vehicle_number:
				frappe.throw("Vehicle Number is required for Material entries")
			self.calculate_turnaround()

		# Gate Pass validation
		if self.entry_type == "Gate Pass":
			if not self.visitor_name:
				frappe.throw("Visitor Name is required for Gate Pass")
			if not self.visit_purpose:
				frappe.throw("Visit Purpose is required for Gate Pass")
			if not self.destination:
				frappe.throw("Destination is required for Gate Pass")

	def before_save(self):
		# v2.18.0: protect the Non-RM exit-approval control-plane fields from REST
		# tamper. These permlevel-0 fields are set ONLY by approve_non_rm_exit (via
		# db_set, which skips save hooks), so this guard fires only on unauthorised
		# frappe.client.set_value mutations (Lesson 162/176). Administrator / System
		# Manager bypass is built into the shared helper (REUSE, not rebuild).
		from trustbit_ethanol.ts_gate_entry.ts_po_approval import _block_gate_field_tampering
		_block_gate_field_tampering(self, (
			"non_rm_exit_approved",
			"non_rm_exit_approved_by",
			"non_rm_exit_approved_at",
			# v2.30.0: grain pre-GRN exit release trio — set ONLY by approve_pre_grn_exit.
			"ts_pre_grn_exit_approved",
			"ts_pre_grn_exit_approved_by",
			"ts_pre_grn_exit_approved_at",
			# v2.30.0: escalation fire-once stamp — set ONLY by the scheduled scan
			# (db.set_value skips save hooks); guarded so REST tamper can neither
			# silence nor re-spam the overdue-GRN bell (security re-scan L1).
			"ts_pre_grn_escalated_at",
			# v2.80.0: the form locks entry_type after save; enforce it here too, so a
			# Material truck can't be relabelled "Gate Pass" to use the visitor exit.
			"entry_type",
		))

	def calculate_turnaround(self):
		self.g1_to_g2_minutes = self._diff_minutes(self.g1_entry_time, self.g2_link_time)
		self.g2_to_wb_minutes = self._diff_minutes(self.g2_link_time, self.wb_gross_time)
		self.wb_to_quality_minutes = self._diff_minutes(self.wb_gross_time, self.quality_time)
		self.quality_to_grading_minutes = self._diff_minutes(self.quality_time, self.grading_time)
		self.grading_to_unload_minutes = self._diff_minutes(self.grading_time, self.unload_start_time)
		self.unloading_duration_minutes = self._diff_minutes(self.unload_start_time, self.unload_end_time)
		self.unload_to_tare_minutes = self._diff_minutes(self.unload_end_time, self.wb_tare_time)
		self.tare_to_grn_minutes = self._diff_minutes(self.wb_tare_time, self.grn_time)
		self.total_turnaround_minutes = self._diff_minutes(self.g1_entry_time, self.g1_exit_time)

	@staticmethod
	def _diff_minutes(start, end):
		if start and end:
			diff = time_diff_in_seconds(end, start)
			return max(round(diff / 60, 1), 0)
		return 0

	@staticmethod
	def _format_duration(minutes):
		"""Format minutes into human-readable duration string."""
		if not minutes or minutes < 0:
			return "0m"
		hours = int(minutes // 60)
		mins = int(minutes % 60)
		if hours > 0:
			return f"{hours}h {mins}m"
		return f"{mins}m"

	@frappe.whitelist(methods=["POST"])
	def create_grn(self):
		"""Create a Purchase Receipt (GRN) from token data."""
		# methods=["POST"] is not checked on GET /api/resource/...?run_method= (L447): re-assert it.
		# No request (console, scheduler, tests) stays allowed.
		req = getattr(frappe.local, "request", None)
		if req is not None and req.method != "POST":
			raise frappe.PermissionError
		if self.entry_type == "Gate Pass":
			frappe.throw("GRN cannot be created for Gate Pass entries")

		if self.stock_direction == "Stock OUT":
			frappe.throw("GRN cannot be created for Stock OUT entries. Use Mark Exit to create Delivery Note.")

		allowed_roles = {"Accounts Manager", "Accounts User", "Stores User", "IT Head", "System Manager"}
		if not allowed_roles.intersection(set(frappe.get_roles())):
			frappe.throw("You do not have permission to create GRN")

		if self.status != "Tare Weighed":
			frappe.throw("GRN can only be created when status is 'Tare Weighed'")

		if self.purchase_receipt:
			frappe.throw(f"Purchase Receipt {self.purchase_receipt} already exists for this token")

		# v2.67.0 — the shared requester-verification gate (same rule as the Stores dashboard).
		from trustbit_ethanol.ts_gate_entry.stores_receiving_api import _fill_from_inspection, _inspection_gate
		insp_gate = _inspection_gate(self.name)

		# Gather all linked data
		gate_entry = frappe.db.get_value(
			"TS Gate Entry",
			{"token_number": self.name, "docstatus": 1},
			["name", "purchase_order", "transporter", "lr_number", "lr_date", "supplier_name"],
			as_dict=True
		)
		if not gate_entry:
			frappe.throw("No submitted Gate Entry found for this token")
		if not gate_entry.purchase_order:
			frappe.throw("No Purchase Order linked in the Gate Entry")
		from trustbit_ethanol.ts_gate_entry.ts_pr_bill_check import refuse_mixed_truck
		refuse_mixed_truck(gate_entry.name, self.name)

		# Get primary PO for PR header (supplier, company, currency)
		po = frappe.get_doc("Purchase Order", gate_entry.purchase_order)
		if po.docstatus != 1:
			frappe.throw(f"Purchase Order {po.name} is not submitted")

		# Get weighbridge net weight
		wb_log = frappe.db.get_value(
			"TS Weighbridge Log",
			{"token_number": self.name},
			["gross_weight", "tare_weight", "net_weight"],
			as_dict=True
		)
		if not wb_log or not wb_log.net_weight:
			frappe.throw("Weighbridge Log with net weight not found. Ensure both gross and tare weights are recorded.")

		# Get deduction sheet if exists
		deduction_sheet = frappe.db.get_value(
			"TS Deduction Sheet",
			{"token_number": self.name, "status": "Approved"},
			["name", "net_weight", "net_payable", "total_deduction", "item_rate"],
			as_dict=True
		)

		# Get settings
		settings = frappe.get_single("TS Settings")
		# v2.80.4 — warehouse of the PO's company (TS Settings default for BBPL)
		from trustbit_ethanol.ts_gate_entry.stores_receiving_api import _grn_warehouses
		warehouse, accepted_warehouse = _grn_warehouses(po)

		# Build Purchase Receipt items from PO items
		pr_items = []
		gate_entry_items = frappe.get_all(
			"TS Gate Entry Item",
			filters={"parent": gate_entry.name},
			fields=["item_code", "item_name", "ordered_qty", "uom", "purchase_order"]
		)

		if not gate_entry_items:
			frappe.throw("No items found in Gate Entry")

		net_weight_kg = flt(wb_log.net_weight)

		for idx, ge_item in enumerate(gate_entry_items):
			# For single-item deliveries (most common), use full net weight
			# For multi-item, proportionally distribute
			if len(gate_entry_items) == 1:
				weight_kg = net_weight_kg
			else:
				total_ordered = sum(flt(i.ordered_qty) for i in gate_entry_items)
				proportion = flt(ge_item.ordered_qty) / total_ordered if total_ordered else 1
				weight_kg = net_weight_kg * proportion

			item_uom = ge_item.uom or "Kg"

			# Convert KG to PO's UOM
			if item_uom == "Kg":
				received_qty = weight_kg
			else:
				conversion_factor = self._get_uom_conversion_to_kg(ge_item.item_code, item_uom)
				if conversion_factor and flt(conversion_factor) > 0:
					received_qty = flt(weight_kg / conversion_factor, 3)
				else:
					# No conversion found — use KG as-is and log warning
					received_qty = weight_kg
					item_uom = "Kg"
					frappe.msgprint(
						f"No UOM conversion found for {ge_item.item_code}: {ge_item.uom} → Kg. Using KG as quantity.",
						indicator="orange"
					)

			# Get rate: per-item from its own PO, fallback to deduction sheet rate
			item_po_name = ge_item.purchase_order or po.name
			po_item = frappe.db.get_value(
				"Purchase Order Item",
				{"parent": item_po_name, "item_code": ge_item.item_code},
				["name", "rate"],
				as_dict=True
			)

			if po_item:
				item_rate = flt(po_item.rate)
				po_item_name = po_item.name
			else:
				item_rate = flt(deduction_sheet.item_rate) if deduction_sheet and deduction_sheet.item_rate else 0
				po_item_name = None

			# Fetch ts_delivery_location and ts_item_remark from PO Item (fetch_from doesn't trigger in programmatic creation)
			ts_delivery_location = ""
			ts_item_remark = ""
			if po_item_name:
				ts_delivery_location = frappe.db.get_value("Purchase Order Item", po_item_name, "ts_delivery_location") or ""
				ts_item_remark = frappe.db.get_value("Purchase Order Item", po_item_name, "ts_item_remark") or ""

			# v2.8.1.2: propagate PO HEADER project to PR item (uniform across rows).
			# ERPNext PR validation rejects mixed project values in the same PR.
			item_po_project = frappe.db.get_value("Purchase Order", item_po_name, "project") or po.project or ""
			item_po_cc = frappe.db.get_value("Purchase Order", item_po_name, "cost_center") or po.cost_center

			pr_item = {
				"item_code": ge_item.item_code,
				"item_name": ge_item.item_name,
				"qty": received_qty,
				"uom": item_uom,
				"stock_uom": item_uom,
				"rate": item_rate,
				"warehouse": accepted_warehouse or warehouse,
				"purchase_order": item_po_name,
				"purchase_order_item": po_item_name,
				"project": item_po_project,
				# Without it ERPNext fills the company default (Main).
				"cost_center": item_po_cc,
				"ts_delivery_location": ts_delivery_location,
				"ts_item_remark": ts_item_remark,
			}
			pr_items.append(pr_item)

		_fill_from_inspection(pr_items, insp_gate, po.company)

		# Create Purchase Receipt
		pr = frappe.get_doc({
			"doctype": "Purchase Receipt",
			"supplier": po.supplier,
			"supplier_name": po.supplier_name,
			"posting_date": getdate(),
			"company": po.company,
			"currency": po.currency,
			"buying_price_list": po.buying_price_list,
			"set_warehouse": warehouse,
			"items": pr_items,
			"ts_token": self.name,
			"ts_gate_entry": gate_entry.name,
			"lr_no": gate_entry.lr_number or "",
			"lr_date": gate_entry.lr_date,
			"transporter_name": gate_entry.transporter or "",
		})

		# v2.8.1.3: copy missing PO header fields that ERPNext's make_purchase_receipt
		# mapper would normally propagate (tax template, project, cost center, terms,
		# payment terms, addresses, contact, discount, taxes child table).
		# v2.8.2: `self` (Token) passed so RST Number flows through to PR.
		from trustbit_ethanol.ts_gate_entry.stores_receiving_api import _copy_po_header_fields
		_copy_po_header_fields(pr, po, self)

		pr.flags.ignore_permissions = True
		pr.insert()

		# Auto-submit if configured
		if settings.auto_submit_grn:
			pr.submit()

		# Update token (use db_set to skip mandatory field validation)
		self.db_set({
			"grn_time": now_datetime(),
			"status": "GRN Created",
			"purchase_receipt": pr.name
		})

		frappe.msgprint(
			f"Purchase Receipt <b>{pr.name}</b> created successfully",
			title="GRN Created",
			indicator="green"
		)

		return {"purchase_receipt": pr.name, "docstatus": pr.docstatus}

	@frappe.whitelist(methods=["POST"])
	def mark_exit(self, sales_invoice=None, confirm_mismatch=0):
		# v2.9.8.20: Raw Material tokens ALWAYS use the two-step exit
		# (Record G2 Exit → Record G1 Final Exit). mark_exit is for
		# (a) Gate Pass tokens (visitors), and (b) Stock OUT dispatch.
		# methods=["POST"] is not checked on GET /api/resource/...?run_method= (L447): re-assert it.
		req = getattr(frappe.local, "request", None)
		if req is not None and req.method != "POST":
			raise frappe.PermissionError
		# v2.80.0: work from the saved token, not the browser's copy.
		self.reload()
		if self.entry_type == "Material":
			# v2.80.0 (client: exit power with the gates only). Every other Material
			# vehicle leaves through Record G2 Exit; Mark Exit stays only for Stock OUT
			# (it creates the Delivery Note), read from the submitted Gate Entry.
			ge_dir = frappe.db.get_value("TS Gate Entry", {"token_number": self.name, "docstatus": 1}, "stock_direction")
			if ge_dir != "Stock OUT" or self.stock_direction != "Stock OUT":
				frappe.throw(_("Mark Exit is only for Stock OUT dispatch vehicles. Use 'Record G2 Exit' for this vehicle."))
			if not set(MARK_EXIT_MATERIAL_ROLES).intersection(frappe.get_roles()):
				frappe.throw(_("Only G2 can link the Sales Invoice and let a sales truck out."), frappe.PermissionError)
		if self.entry_type == "Material" and (self.purpose == "Raw Material" or _two_pass_flag_on()):
			frappe.throw(
				"This token uses the two-step gate exit flow. Use 'Record G2 Exit' "
				"(when status = GRN Created) followed by 'Record G1 Final Exit' "
				"(when status = Plant Exited)."
			)

		# Prevent double-exit
		if self.entry_type == "Gate Pass":
			if self.gate_pass_status == "Exited":
				frappe.throw("This gate pass is already marked as exited")
			if self.gate_pass_status == "Inside Plant":
				frappe.throw("Visitor is still inside the plant. Please log G2 exit first.")
		else:
			if self.status in ("Exited", "Campus Exited"):
				frappe.throw("This token is already marked as exited")

		# Admin Reception can mark exit too
		if self.entry_type == "Gate Pass":
			allowed_roles = {"G1 Security", "Admin Reception", "IT Head", "System Manager"}
			if not allowed_roles.intersection(set(frappe.get_roles())):
				frappe.throw("You do not have permission to mark exit")

		# Material tokens: exit restrictions based on purpose, weighing, and stock direction
		if self.entry_type == "Material":
			if not self.purpose:
				frappe.throw("This token has no purpose set. Gate Entry must be submitted at G2 before exit.")

			# Stock OUT: must have completed weighbridge (Gross Recorded or Dispatch Ready)
			if self.stock_direction == "Stock OUT":
				if self.status not in ("Gross Recorded", "Dispatch Ready"):
					frappe.throw("Stock OUT vehicle must complete weighbridge (Tare + Loading + Gross) before exit.")
			elif self.purpose == "Raw Material" and self.status != "GRN Created":
				frappe.throw("Raw Material tokens can only be marked as exited after GRN is created")
			elif self.purpose != "Raw Material":
				# Non-RM with requires_weighing: must complete weighbridge
				requires_weighing = frappe.db.get_value(
					"TS Gate Entry",
					{"token_number": self.name, "docstatus": 1},
					"requires_weighing"
				)
				if requires_weighing and self.status not in ("Tare Weighed", "GRN Created"):
					frappe.throw("This vehicle requires weighing. Please complete weighbridge (gross + tare) before marking exit.")

		exit_time = now_datetime()
		self.g1_exit_time = exit_time

		if self.entry_type == "Gate Pass":
			# Calculate campus duration
			campus_minutes = self._diff_minutes(self.g1_entry_time, exit_time)
			self.db_set({
				"g1_exit_time": exit_time,
				"gate_pass_status": "Exited",
				"status": "Exited",
				"total_campus_time": self._format_duration(campus_minutes),
				"total_turnaround_minutes": campus_minutes
			})
			# Update TS Visitor stats
			self._update_visitor_stats(campus_minutes)
		else:
			# Stock OUT: G2 links the Sales Invoice here; the Delivery Note is made
			# before the truck is marked out. "wait" / "confirm" leave it inside.
			if self.stock_direction == "Stock OUT":
				result = self._sales_out_exit(sales_invoice, cint(confirm_mismatch))
				if result.get("status") != "exited":
					return result

			self.status = "Exited"
			self.db_set({
				"g1_exit_time": exit_time,
				"status": "Exited"
			})
			self._update_vehicle_master()
			self._update_transport_master()
			if self.stock_direction == "Stock OUT":
				return result

	@frappe.whitelist()
	def g2_log_entry(self):
		"""G2 operator logs visitor entry into the plant."""
		if self.entry_type != "Gate Pass":
			frappe.throw("G2 checkpoint is only for Gate Pass entries")

		if self.gate_pass_status != "Inside Campus":
			frappe.throw("Visitor must be 'Inside Campus' to log G2 entry")

		# Verify destination has G2 checkpoint
		has_g2 = frappe.db.get_value(
			"TS Gate Pass Destination", self.destination, "has_g2_checkpoint"
		)
		if not has_g2:
			frappe.throw(f"Destination '{self.destination}' does not have a G2 checkpoint")

		# Role check — only G2 Gate Operator, IT Head, System Manager
		allowed_roles = {"G2 Gate Operator", "IT Head", "System Manager"}
		if not allowed_roles.intersection(set(frappe.get_roles())):
			frappe.throw("You do not have permission to log G2 entry")

		entry_time = now_datetime()
		self.db_set({
			"g2_entry_time_gp": entry_time,
			"g2_entry_by": frappe.session.user,
			"gate_pass_status": "Inside Plant"
		})

		frappe.msgprint("G2 entry logged successfully", indicator="green")

	@frappe.whitelist()
	def g2_log_exit(self):
		"""G2 operator logs visitor exit from the plant."""
		if self.entry_type != "Gate Pass":
			frappe.throw("G2 checkpoint is only for Gate Pass entries")

		if self.gate_pass_status != "Inside Plant":
			frappe.throw("Visitor must be 'Inside Plant' to log G2 exit")

		# Role check — only G2 Gate Operator, IT Head, System Manager
		allowed_roles = {"G2 Gate Operator", "IT Head", "System Manager"}
		if not allowed_roles.intersection(set(frappe.get_roles())):
			frappe.throw("You do not have permission to log G2 exit")

		exit_time = now_datetime()
		# Calculate plant duration
		plant_minutes = self._diff_minutes(self.g2_entry_time_gp, exit_time)

		self.db_set({
			"g2_exit_time_gp": exit_time,
			"g2_exit_by": frappe.session.user,
			"gate_pass_status": "Inside Campus",
			"total_plant_time": self._format_duration(plant_minutes)
		})

		frappe.msgprint("G2 exit logged successfully", indicator="green")

	def _get_uom_conversion_to_kg(self, item_code, uom):
		"""Get how many KG per 1 unit of the given UOM.
		Returns conversion factor (e.g., Quintal → 100, MT → 1000).
		"""
		from frappe.utils import flt

		# 1. Check item-level UOM conversion
		if item_code:
			conversions = frappe.get_all(
				"UOM Conversion Detail",
				filters={"parent": item_code},
				fields=["uom", "conversion_factor"]
			)
			conv_map = {c.uom: flt(c.conversion_factor) for c in conversions}

			if uom in conv_map and "Kg" in conv_map:
				# conversion_factor is relative to stock_uom
				# e.g., if stock_uom=Quintal: Kg=0.01, Quintal=1
				# So 1 Quintal = 1/0.01 = 100 Kg
				uom_factor = conv_map[uom]
				kg_factor = conv_map["Kg"]
				if kg_factor > 0:
					return uom_factor / kg_factor

		# 2. Check global UOM Conversion Factor
		global_factor = frappe.db.get_value(
			"UOM Conversion Factor",
			{"from_uom": uom, "to_uom": "Kg"},
			"value"
		)
		if global_factor and flt(global_factor) > 0:
			return flt(global_factor)

		# Reverse lookup
		reverse_factor = frappe.db.get_value(
			"UOM Conversion Factor",
			{"from_uom": "Kg", "to_uom": uom},
			"value"
		)
		if reverse_factor and flt(reverse_factor) > 0:
			return 1 / flt(reverse_factor)

		# 3. Known conversions fallback
		known = {"Quintal": 100, "MT": 1000, "Ton": 1000, "Gram": 0.001}
		return known.get(uom)

	def _sales_out_exit(self, si_name, confirm):
		"""v2.86.0 — G2 links the Sales Invoice at exit. The loaded weight is checked
		against the invoice, the Delivery Note is made from the invoice, then the
		truck may go. Returns {"status": "exited" | "wait" | "confirm", "message"}."""
		si_name = (si_name or "").strip()
		if not si_name:
			frappe.throw(_("Pick the Sales Invoice for this truck."))
		# One exit per truck: lock the token row and read its status again (L362).
		row = frappe.db.sql("SELECT status FROM `tabTS Token` WHERE name = %s FOR UPDATE", self.name)
		if not row or row[0][0] not in ("Gross Recorded", "Dispatch Ready"):
			frappe.throw(_("This truck is not ready to leave (status {0}).").format(row[0][0] if row else "-"))
		# One invoice per weighing: the Gate Entry's invoice is set only here and
		# cannot be cleared after submit, so a token status put back by hand
		# cannot let a second invoice out on the same weighing.
		# A cancelled entry keeps its invoice too, so cancel + amend cannot reopen it.
		ges = frappe.db.sql("""SELECT name, sales_invoice, docstatus FROM `tabTS Gate Entry`
			WHERE token_number = %s AND docstatus IN (1, 2) AND stock_direction = 'Stock OUT'
			FOR UPDATE""", self.name, as_dict=True)
		shipped = [g.sales_invoice for g in ges if g.sales_invoice]
		if shipped:
			frappe.throw(_("This truck already left with Sales Invoice {0}.").format(shipped[0]))
		live = [g.name for g in ges if g.docstatus == 1]
		if len(live) != 1:
			frappe.throw(_("This truck needs exactly one submitted Stock OUT Gate Entry (found {0}).").format(len(live)))
		ge = live[0]

		si = self._sales_out_invoice(si_name)
		# The invoice (and its e-way bill) must name this truck.
		def _plate(v):
			return "".join(ch for ch in (v or "").upper() if ch.isalnum())
		if not _plate(si.get("vehicle_no")) or _plate(si.get("vehicle_no")) != _plate(self.vehicle_number):
			frappe.throw(_("Vehicle number on Sales Invoice {0} is '{1}', but this truck is '{2}'. "
				"Ask Accounts to correct the invoice; the truck waits at G2.").format(
				si.name, frappe.utils.escape_html(si.get("vehicle_no") or "-"),
				frappe.utils.escape_html(self.vehicle_number or "-")))
		net_kg = self._sales_out_net_kg()
		stock_rows, inv_kg = self._sales_out_invoice_kg(si)
		diff_pct = (net_kg - inv_kg) / inv_kg * 100
		if abs(net_kg - inv_kg) < 1:
			band = "same"
		elif abs(diff_pct) <= SALES_OUT_TOLERANCE_PCT:
			band = "within"
		else:
			band = "over"
		mode = _sales_out_setting("ts_sales_out_qty_mismatch", ("Block", "Warn", "Allow"), "Block")
		figures = _("Invoice {0}: {1} kg. Weighbridge net: {2} kg. Difference: {3}%.").format(
			si.name, flt(inv_kg, 2), flt(net_kg, 2), "{0:+.2f}".format(diff_pct))

		if band == "over" and mode == "Block":
			self._sales_out_bell(si, figures, "truck held at G2")
			return {"status": "wait", "message": figures + " " + _(
				"More than {0}% apart: the truck waits at G2 until Accounts corrects the invoice. "
				"MD and Sales Manager have been told.").format(SALES_OUT_TOLERANCE_PCT)}
		if band == "over" and mode == "Warn" and not confirm:
			return {"status": "confirm", "message": figures + " " + _(
				"More than {0}% apart. Let the truck go anyway? MD and Sales Manager will be told.").format(
					SALES_OUT_TOLERANCE_PCT)}

		dn = self._sales_out_make_dn(si, stock_rows, net_kg, inv_kg)
		# Only after the Delivery Note is submitted (L288).
		frappe.db.set_value("TS Gate Entry", ge,
			{"sales_invoice": si.name, "customer_name": si.customer_name}, update_modified=False)
		self.db_set("delivery_note", dn.name)
		if band != "same":
			self._sales_out_bell(si, figures, "truck let out, Delivery Note " + dn.name)
		note = _("Sales Invoice {0} linked at exit by {1}. {2} Setting: {3}. Delivery Note {4}.").format(
			si.name, frappe.session.user, figures, mode, dn.name)
		if band == "over" and mode == "Warn":
			note += " " + _("G2 confirmed the difference.")
		self.add_comment("Comment", note)
		return {"status": "exited", "delivery_note": dn.name,
			"message": _("Delivery Note {0} made. Truck marked out.").format(dn.name)}

	def _sales_out_invoice(self, si_name):
		"""The invoice must be submitted, not a credit note, Update Stock off and not
		yet used or delivered. Locking reads, so two trucks cannot take one invoice."""
		if not frappe.db.sql("SELECT name FROM `tabSales Invoice` WHERE name = %s FOR UPDATE", si_name):
			frappe.throw(_("Sales Invoice {0} not found.").format(frappe.utils.escape_html(si_name)))
		si = frappe.get_doc("Sales Invoice", si_name)
		if si.docstatus != 1:
			frappe.throw(_("Sales Invoice {0} is not submitted.").format(si.name))
		if cint(si.is_return):
			frappe.throw(_("Sales Invoice {0} is a credit note.").format(si.name))
		if cint(si.update_stock):
			frappe.throw(_("Sales Invoice {0} has Update Stock ticked, so the stock already left with "
				"the invoice. Ask Accounts for an invoice without Update Stock.").format(si.name))
		used = frappe.db.sql("""SELECT token_number FROM `tabTS Gate Entry`
			WHERE sales_invoice = %s AND docstatus = 1 AND stock_direction = 'Stock OUT'
			AND token_number != %s LIMIT 1 FOR UPDATE""",
			(si.name, self.name))
		if used:
			frappe.throw(_("Sales Invoice {0} is already linked to truck {1}.").format(si.name, used[0][0]))
		delivered = frappe.db.sql("""SELECT dn.name FROM `tabDelivery Note Item` dni
			JOIN `tabDelivery Note` dn ON dn.name = dni.parent
			WHERE dni.against_sales_invoice = %s AND dn.docstatus = 1 LIMIT 1 FOR UPDATE""", si.name)
		if delivered or any(it.delivery_note or it.dn_detail for it in si.items):
			frappe.throw(_("Sales Invoice {0} is already delivered.").format(si.name))
		return si

	def _sales_out_net_kg(self):
		row = frappe.db.sql("""SELECT net_weight FROM `tabTS Weighbridge Log`
			WHERE token_number = %s AND status = 'Completed' ORDER BY modified DESC LIMIT 1""", self.name)
		net = flt(row[0][0]) if row else 0
		if net <= 0:
			frappe.throw(_("No completed weighbridge net weight for this truck."))
		return net

	def _sales_out_invoice_kg(self, si):
		"""Kg on the invoice's stock rows. A row without a warehouse or a unit that
		does not convert to kg stops here, naming the item."""
		from trustbit_ethanol.ts_gate_entry.stores_receiving_api import _is_kg_uom
		rows, total = [], 0.0
		for it in si.items:
			if not cint(frappe.get_cached_value("Item", it.item_code, "is_stock_item")):
				continue
			if not it.warehouse:
				frappe.throw(_("Row {0} ({1}) of Sales Invoice {2} has no warehouse.").format(
					it.idx, it.item_code, si.name))
			factor = 1.0 if _is_kg_uom(it.uom) else flt(self._get_uom_conversion_to_kg(it.item_code, it.uom))
			if factor <= 0:
				frappe.throw(_("Item {0} is sold in {1}, which has no kg figure. Add the kg per {1} "
					"in the item master so the truck can be checked.").format(it.item_code, it.uom))
			rows.append(it.name)
			total += flt(it.qty) * factor
		if not rows or total <= 0:
			frappe.throw(_("Sales Invoice {0} has no stock item to send.").format(si.name))
		return rows, total

	def _sales_out_make_dn(self, si, stock_rows, net_kg, inv_kg):
		"""ERPNext's own Sales Invoice -> Delivery Note map (make_delivery_note), run
		without its permission check: G2 has no Sales Invoice rights and the checks
		above have already been made. Each row keeps the invoice's unit and warehouse."""
		from frappe.model.mapper import get_mapped_doc

		def set_missing_values(source, target):
			target.flags.ignore_permissions = True  # customer details: G2 cannot read Customer
			target.run_method("set_missing_values")
			target.run_method("set_po_nos")
			target.run_method("calculate_taxes_and_totals")

		def update_item(source_doc, target_doc, source_parent):
			target_doc.qty = flt(source_doc.qty) - flt(source_doc.delivered_qty)
			target_doc.stock_qty = target_doc.qty * flt(source_doc.conversion_factor)
			target_doc.base_amount = target_doc.qty * flt(source_doc.base_rate)
			target_doc.amount = target_doc.qty * flt(source_doc.rate)

		dn = get_mapped_doc("Sales Invoice", si.name, {
			"Sales Invoice": {"doctype": "Delivery Note", "validation": {"docstatus": ["=", 1]}},
			"Sales Invoice Item": {
				"doctype": "Delivery Note Item",
				"field_map": {"name": "si_detail", "parent": "against_sales_invoice",
					"serial_no": "serial_no", "sales_order": "against_sales_order",
					"so_detail": "so_detail", "cost_center": "cost_center"},
				"postprocess": update_item,
				"condition": lambda doc: doc.delivered_by_supplier != 1
					and not doc.dn_detail and doc.qty - doc.delivered_qty > 0,
			},
			"Sales Taxes and Charges": {"doctype": "Sales Taxes and Charges", "reset_value": True},
			"Sales Team": {"doctype": "Sales Team", "field_map": {"incentives": "incentives"},
				"add_if_empty": True},
		}, None, set_missing_values, ignore_permissions=True)

		if _sales_out_setting("ts_sales_out_dn_qty", ("Invoice Qty", "Weighbridge Qty"),
				"Invoice Qty") == "Weighbridge Qty":
			ratio = min(net_kg / inv_kg, 1.0)  # a DN can never pass its invoice row
			for it in dn.items:
				if it.si_detail in stock_rows:
					it.qty = flt(it.qty * ratio, it.precision("qty"))
					it.stock_qty = it.qty * flt(it.conversion_factor)
			dn.run_method("calculate_taxes_and_totals")

		for dn_field, token_field in (("ts_vehicle_number", "vehicle_number"),
				("ts_driver_name", "driver_name"), ("ts_driver_mobile", "driver_mobile"),
				("ts_driver_license_number", "driver_license_number")):
			if dn.meta.has_field(dn_field) and self.get(token_field):
				dn.set(dn_field, self.get(token_field))

		dn.flags.ignore_permissions = True
		try:
			dn.insert()
			dn.submit()
		except Exception as e:
			frappe.clear_messages()
			frappe.throw(_("Delivery Note could not be made: {0}. The truck waits at G2.").format(
				frappe.utils.strip_html(str(e))))
		return dn

	def _sales_out_bell(self, si, figures, outcome):
		"""Bell to MD + Sales Manager (TS Notification Audience). Once per truck,
		invoice and outcome. Never stops the exit (L238/L276)."""
		try:
			from trustbit_ethanol.ts_gate_entry.ts_notification_routing import audience
			from trustbit_ethanol.ts_gate_entry.ts_rgp_overdue import _bell_once
			users = audience("sales_out_qty_mismatch", raised_by=si.owner)
			if users:
				prefix = "Sales truck qty differs — {0} — {1} — {2}".format(self.name, si.name, outcome)
				_bell_once(users, prefix, "{0}<br>{1}: {2} ({3})".format(
					frappe.utils.escape_html(figures), _("Vehicle"),
					frappe.utils.escape_html(self.vehicle_number or "-"),
					frappe.utils.escape_html(si.customer_name or "")),
					doctype="TS Token", docname=self.name, dedupe_prefix=prefix)
		except Exception:
			frappe.log_error(title="Sales truck bell failed: {0}".format(self.name),
				message=frappe.get_traceback()[:2000])
			frappe.clear_messages()

	def _update_vehicle_master(self):
		if not self.vehicle_number or not frappe.db.exists("TS Vehicle Master", self.vehicle_number):
			return

		vehicle = frappe.get_doc("TS Vehicle Master", self.vehicle_number)
		vehicle.total_trips = (vehicle.total_trips or 0) + 1
		vehicle.last_visit_date = getdate()

		if self.total_turnaround_minutes:
			prev_trips = max(vehicle.total_trips - 1, 0)
			prev_total = (vehicle.avg_turnaround_minutes or 0) * prev_trips
			vehicle.avg_turnaround_minutes = round(
				(prev_total + self.total_turnaround_minutes) / vehicle.total_trips, 1
			)

		vehicle.save(ignore_permissions=True)

	def _update_visitor_stats(self, campus_minutes):
		"""Update TS Visitor master with visit statistics."""
		if not self.visitor or not frappe.db.exists("TS Visitor", self.visitor):
			return

		visitor = frappe.get_doc("TS Visitor", self.visitor)
		visitor.total_visits = (visitor.total_visits or 0) + 1
		visitor.last_visit_date = getdate()

		if not visitor.first_visit_date:
			visitor.first_visit_date = getdate()

		if campus_minutes and campus_minutes > 0:
			prev_visits = max(visitor.total_visits - 1, 0)
			prev_total = (visitor.average_duration_minutes or 0) * prev_visits
			visitor.average_duration_minutes = round(
				(prev_total + campus_minutes) / visitor.total_visits, 1
			)

		visitor.save(ignore_permissions=True)

	def _update_transport_master(self):
		transporter_name = frappe.db.get_value(
			"TS Gate Entry", {"token_number": self.name}, "transporter"
		)
		if not transporter_name or not frappe.db.exists("TS Transport Master", transporter_name):
			return

		transporter = frappe.get_doc("TS Transport Master", transporter_name)
		transporter.total_trips = (transporter.total_trips or 0) + 1
		transporter.last_trip_date = getdate()

		if self.total_turnaround_minutes:
			prev_trips = max(transporter.total_trips - 1, 0)
			prev_total = (transporter.avg_turnaround_minutes or 0) * prev_trips
			transporter.avg_turnaround_minutes = round(
				(prev_total + self.total_turnaround_minutes) / transporter.total_trips, 1
			)

		transporter.save(ignore_permissions=True)


# =============================================================================
# v2.8.3 Two-Pass Gate Flow — module-level whitelisted POST APIs
# -----------------------------------------------------------------------------
# These methods own the final 3 status transitions when `ts_two_pass_gates_enabled`
# is ON. All mutation endpoints declare methods=["POST"] (Lesson 175).
# Role checks are enforced server-side (IT Head / System Manager retain break-glass
# override). No `allow_guest` — operators authenticate via standard Frappe session.
# =============================================================================


@frappe.whitelist(methods=["POST"])
def g2_mat_log_entry(token_name):
	"""Record G2 Entry for a Material token.

	Role: G2 Gate Operator (IT Head / System Manager may override).
	Required prior status: 'G1 Entered' (flag ON) or legacy 'PO Linked' (backward compat).
	Writes: g2_mat_entry_time, g2_mat_entry_by, status='G2 Entered'.
	"""
	# v2.8.3 Phase 4 Fix 7: hard existence check before any load (defence in depth).
	if not frappe.db.exists("TS Token", token_name):
		frappe.throw(_("Token {0} not found").format(token_name))
	user_roles = set(frappe.get_roles())
	if TWO_PASS_G2_ROLE not in user_roles and "IT Head" not in user_roles and "System Manager" not in user_roles:
		frappe.throw(_("Only G2 Gate Operator can record G2 entry"), frappe.PermissionError)
	tok = frappe.get_doc("TS Token", token_name)
	if tok.entry_type != "Material":
		frappe.throw(_("G2 material entry is only valid for Material tokens (not Gate Pass)."))
	valid_prev = ("G1 Entered", "PO Linked")
	if tok.status not in valid_prev:
		frappe.throw(_("Token {0} is at '{1}' — cannot record G2 Entry (expected 'G1 Entered').").format(token_name, tok.status))
	tok.db_set({
		"g2_mat_entry_time": now_datetime(),
		"g2_mat_entry_by": frappe.session.user,
		"status": "G2 Entered",
	})
	return {"ok": True, "token": token_name, "status": "G2 Entered"}


@frappe.whitelist(methods=["POST"])
def g2_mat_log_exit(token_name):
	"""Record G2 Exit (first exit checkpoint — leaving the plant area).

	Role: G2 Gate Operator (IT Head / System Manager may override).
	Required prior status: 'Tare Weighed' or 'GRN Created'.
	Writes: g2_mat_exit_time, g2_mat_exit_by, status='Plant Exited'.
	"""
	# v2.8.3 Phase 4 Fix 7: hard existence check before any load (defence in depth).
	if not frappe.db.exists("TS Token", token_name):
		frappe.throw(_("Token {0} not found").format(token_name))
	user_roles = set(frappe.get_roles())
	if TWO_PASS_G2_ROLE not in user_roles and "IT Head" not in user_roles and "System Manager" not in user_roles:
		frappe.throw(_("Only G2 Gate Operator can record G2 exit"), frappe.PermissionError)
	tok = frappe.get_doc("TS Token", token_name)
	if tok.entry_type != "Material":
		frappe.throw(_("G2 material exit is only valid for Material tokens (not Gate Pass)."))
	kind = _g2_exit_kind(tok)
	if not kind:
		frappe.throw(_("Token {0} is at '{1}' — cannot record G2 Exit (a weighed vehicle can exit only after Tare; a Non-Raw-Material vehicle needs its submitted Gate Entry).").format(token_name, tok.status))
	now, user = now_datetime(), frappe.session.user
	updates = {"g2_mat_exit_time": now, "g2_mat_exit_by": user, "status": "Plant Exited"}
	# v2.80.0: the one click also records the exit permission in G2's name, in the
	# same fields the old approve/release buttons wrote — the "Exited — GRN pending"
	# queues (Section B / G), the GRN status logic and the 6-hour reminder read them.
	if kind == "grain_release":
		updates.update({"ts_pre_grn_exit_approved": 1, "ts_pre_grn_exit_approved_by": user, "ts_pre_grn_exit_approved_at": now})
	elif kind == "non_rm":
		updates.update({"non_rm_exit_approved": 1, "non_rm_exit_approved_by": user, "non_rm_exit_approved_at": now})
	tok.db_set(updates)
	return {"ok": True, "token": token_name, "status": "Plant Exited"}


def _g2_exit_kind(tok):
	"""v2.80.0: may G2 record exit for this token now, and how?

	'standard'      — Tare Weighed / GRN Created, or a Non-RM token already approved.
	'grain_release' — grain held by the PO-link hold, at Tare Weighed: exit now,
	                  PO link + GRN stay owed in Stores Receiving → Section G.
	'non_rm'        — submitted Non-RM Gate Entry that needs no weighing.
	None            — not allowed yet.
	The grain hold (exit_hold_active) stays byte-identical and is checked first,
	as before; the Non-RM flow comes only from the submitted Gate Entry, never
	from tok.purpose (REST-writable)."""
	if tok.status in _EXITED_STATUSES:
		return None
	from trustbit_ethanol.ts_gate_entry.ts_grain_defer import exit_hold_active, pre_grn_exit_released
	if exit_hold_active(tok) and not pre_grn_exit_released(tok):
		return "grain_release" if tok.status == "Tare Weighed" else None
	if tok.status in ("Tare Weighed", "GRN Created"):
		return "standard"
	if not _non_rm_flow_confirmed(tok.name):
		return None
	ge = frappe.db.get_value(
		"TS Gate Entry",
		{"token_number": tok.name, "docstatus": 1, "material_flow": NON_RM_PURPOSE},
		["requires_weighing", "stock_direction"], as_dict=True)
	# Stock OUT entries also carry material_flow "Non-Raw Material" (TSGateEntry.set_route);
	# they leave via weighbridge + Mark Exit (which makes the Delivery Note), never here —
	# even if an older "Exit Approved" flag is set on the token.
	if not ge or ge.stock_direction == "Stock OUT":
		return None
	if cint(getattr(tok, "non_rm_exit_approved", 0)):
		return "standard"
	if cint(ge.requires_weighing):
		return None
	return "non_rm"


def _non_rm_requires_weighing(token_name):
	return cint(frappe.db.get_value(
		"TS Gate Entry",
		{"token_number": token_name, "docstatus": 1, "material_flow": NON_RM_PURPOSE},
		"requires_weighing"))


@frappe.whitelist()
def g2_exit_state(token_name):
	"""v2.80.0: read-only — should the TS Token form show "Record G2 Exit"?
	Uses the same _g2_exit_kind rule g2_mat_log_exit enforces. Fail-soft."""
	if not ({TWO_PASS_G2_ROLE, "IT Head", "System Manager"} & set(frappe.get_roles())):
		return {"ready": 0}
	if not token_name or not frappe.db.exists("TS Token", token_name):
		return {"ready": 0}
	if not frappe.has_permission("TS Token", "read", doc=token_name):
		return {"ready": 0}
	tok = frappe.get_doc("TS Token", token_name)
	if tok.entry_type != "Material":
		return {"ready": 0}
	kind = _g2_exit_kind(tok)
	return {"ready": 1 if kind else 0, "kind": kind or ""}


@frappe.whitelist(methods=["POST"])
def g1_final_exit(token_name):
	"""Record G1 Final Exit (vehicle physically leaves the campus — terminal).

	Role: G1 Security (IT Head / System Manager / Admin Reception may override).
	Required prior status: 'Plant Exited' (when flag ON). When flag OFF we accept
	legacy 'Tare Weighed' / 'GRN Created' / 'Exited' / 'Campus Exited' so existing
	tokens aren't stranded. Always transitions status to 'Campus Exited'.
	"""
	# v2.8.3 Phase 4 Fix 7: hard existence check before any load (defence in depth).
	if not frappe.db.exists("TS Token", token_name):
		frappe.throw(_("Token {0} not found").format(token_name))
	user_roles = set(frappe.get_roles())
	if (TWO_PASS_G1_ROLE not in user_roles
			and "IT Head" not in user_roles
			and "System Manager" not in user_roles
			and "Admin Reception" not in user_roles):
		frappe.throw(_("Only G1 Security can record final G1 exit"), frappe.PermissionError)
	tok = frappe.get_doc("TS Token", token_name)
	if tok.entry_type != "Material":
		frappe.throw(_("G1 final exit API is only for Material tokens (use mark_exit for Gate Pass)."))
	# v2.9.8.20: G1 Final Exit is now ALWAYS the second step of Material exit —
	# always require status == "Plant Exited" (set by g2_mat_log_exit). Removed
	# the flag-aware fallback that accepted legacy single-pass statuses; the
	# legacy mark_exit path is now blocked for Raw Material tokens entirely
	# (see mark_exit() below) so this endpoint is the only path to Campus Exited.
	if tok.status != "Plant Exited":
		frappe.throw(_("Token {0} is at '{1}' — G2 Exit must be recorded first (expected 'Plant Exited').").format(token_name, tok.status))
	tok.db_set({
		"g1_exit_time": now_datetime(),
		"status": "Campus Exited",
	})
	# Refresh vehicle/transport masters to capture turnaround even on the new path
	try:
		tok.reload()
		tok._update_vehicle_master()
		tok._update_transport_master()
	except Exception as e:
		frappe.log_error(message=f"g1_final_exit post-write update: {e}", title="g1_final_exit")
	return {"ok": True, "token": token_name, "status": "Campus Exited"}


def _non_rm_flow_confirmed(token_name):
	"""The token's `purpose` is permlevel-0 and REST-writable by gate roles, so
	it must never solely gate the weighbridge/GRN-free exit (security H1, 5 Aug).
	The SUBMITTED Gate Entry's material_flow is the tamper-resistant source —
	reqd, immutable after submit, and the very value update_token_status mirrors
	into purpose. Fail-closed: no submitted Non-RM Gate Entry (or it was
	cancelled later) → not a Non-RM flow."""
	return bool(frappe.db.exists(
		"TS Gate Entry",
		{"token_number": token_name, "docstatus": 1, "material_flow": NON_RM_PURPOSE},
	))


@frappe.whitelist(methods=["POST"])
def approve_non_rm_exit(token_name):
	"""v2.18.0: Stores approves a Non-Raw-Material vehicle to exit.

	Decouples the non-RM exit from the two-pass flag, the weighbridge, and the
	GRN: once approved, g2_mat_log_exit accepts the token (→ 'Plant Exited') and
	g1_final_exit releases it (→ 'Campus Exited'). Writes three permlevel-0
	control-plane fields via db_set (which skips save hooks); REST tamper of those
	fields is blocked by TSToken.before_save (Lesson 162/176).

	Role: G2 Gate Operator (IT Head / System Manager break-glass); Stores removed
	in v2.80.0. Since v2.80.0 "Record G2 Exit" does this in the same click — this
	endpoint has no button any more. Mutation endpoint → POST only (Lesson 175).
	"""
	# Defence in depth: hard existence check before any load (mirrors g2/g1 exit).
	if not frappe.db.exists("TS Token", token_name):
		frappe.throw(_("Token {0} not found").format(token_name))
	user_roles = set(frappe.get_roles())
	allowed = set(G2_EXIT_ROLES) | {"IT Head", "System Manager"}
	if not (allowed & user_roles):
		frappe.throw(_("Only G2 can approve a Non-Raw-Material vehicle exit"), frappe.PermissionError)
	tok = frappe.get_doc("TS Token", token_name)
	if tok.entry_type != "Material":
		frappe.throw(_("Exit approval is only valid for Material tokens (not Gate Pass)."))
	# Resolve the flow from the SUBMITTED Gate Entry, never from tok.purpose —
	# purpose is REST-writable by gate roles, so trusting it would let a
	# re-labeled Raw-Material token skip the weighbridge/GRN via this path.
	if not _non_rm_flow_confirmed(token_name):
		frappe.throw(_("Token {0} has no submitted Non-Raw-Material Gate Entry — exit approval does not apply.").format(token_name))
	# A weighed Non-RM truck exits through the normal Tare path (G2 Exit accepts
	# 'Tare Weighed'). Approving it earlier lets it leave with no net weight, and
	# then no GRN route accepts it (weighed path needs 'Tare Weighed'; the
	# non-weighing path refuses requires_weighing=1).
	if _non_rm_requires_weighing(token_name):
		frappe.throw(_("Token {0} must go over the weighbridge — Exit Approved is only for Non-Raw-Material vehicles that are not weighed. After Tare, G2 can record exit directly.").format(token_name))
	if tok.status in _EXITED_STATUSES:
		frappe.throw(_("Token {0} has already exited (status '{1}').").format(token_name, tok.status))
	if cint(getattr(tok, "non_rm_exit_approved", 0)):
		frappe.throw(_("Exit is already approved for token {0}.").format(token_name))
	tok.db_set({
		"non_rm_exit_approved": 1,
		"non_rm_exit_approved_by": frappe.session.user,
		"non_rm_exit_approved_at": now_datetime(),
	})
	return {"ok": True, "token": token_name, "approved": True}


@frappe.whitelist(methods=["POST"])
def approve_pre_grn_exit(token_name):
	"""v2.30.0: G2 releases a grain-held vehicle to exit BEFORE the GRN (Stores removed in v2.80.0;
	since v2.80.0 "Record G2 Exit" does this in the same click — no button calls this any more).

	Applies ONLY to a token currently held by the grain deferred-linking hold
	(ts_grain_defer.exit_hold_active) — any other token throws, so every
	non-grain flow is untouched and the feature is self-scoping. The release
	bypasses the G2-exit hold at its call site; the status gates, weighbridge
	requirement and the two-checkpoint chain (G2 → Plant Exited → G1 →
	Campus Exited) are unchanged. The PO link + GRN remain owed and the truck
	stays visible in Stores Receiving → Section G after exit.

	Writes three permlevel-0 control-plane fields via db_set (skips save
	hooks); REST tamper is blocked by TSToken.before_save (Lesson 162/176).
	Role: G2 Gate Operator (IT Head / System Manager break-glass).
	Mutation endpoint → POST only (Lesson 175).
	"""
	if not frappe.db.exists("TS Token", token_name):
		from frappe.utils import escape_html
		frappe.throw(_("Token {0} not found").format(escape_html(token_name)))
	user_roles = set(frappe.get_roles())
	allowed = set(G2_EXIT_ROLES) | {"IT Head", "System Manager"}
	if not (allowed & user_roles):
		frappe.throw(_("Only G2 can release a grain vehicle to exit before the GRN"), frappe.PermissionError)
	# Row-lock against a concurrent release / link_grain_po_and_create_grn, and
	# read EVERY gate field THROUGH the lock: under REPEATABLE READ a get_doc()
	# after the lock still returns the transaction's snapshot, so N concurrent
	# requests would all pass the idempotency gate on the stale flag (audit M-1
	# — 3 of 5 concurrent HTTP releases succeeded against the snapshot read).
	locked_rows = frappe.db.sql(
		"""SELECT entry_type, status, purchase_receipt, ts_pre_grn_exit_approved
		   FROM `tabTS Token` WHERE name=%s FOR UPDATE""",
		(token_name,), as_dict=True,
	)
	if not locked_rows:
		# exists() above is a snapshot read; the locking read sees the latest
		# committed state, so a concurrent hard-delete lands here (audit L1).
		from frappe.utils import escape_html
		frappe.throw(_("Token {0} not found").format(escape_html(token_name)))
	locked = locked_rows[0]
	if locked.entry_type != "Material":
		frappe.throw(_("Pre-GRN exit release is only valid for Material tokens (not Gate Pass)."))
	from trustbit_ethanol.ts_gate_entry.ts_grain_defer import exit_hold_active
	if not exit_hold_active(frappe._dict(name=token_name, purchase_receipt=locked.purchase_receipt)):
		frappe.throw(_(
			"Token {0} is not held at G2 Exit by the grain PO-link hold — "
			"a pre-GRN exit release does not apply."
		).format(token_name))
	if locked.status in _EXITED_STATUSES:
		frappe.throw(_("Token {0} has already exited (status '{1}').").format(token_name, locked.status))
	if locked.status != "Tare Weighed":
		frappe.throw(_(
			"Token {0} is at '{1}' — a grain vehicle can only be released after "
			"Tare weighing (expected 'Tare Weighed')."
		).format(token_name, locked.status))
	if cint(locked.ts_pre_grn_exit_approved):
		frappe.throw(_("Exit is already released for token {0}.").format(token_name))
	tok = frappe.get_doc("TS Token", token_name)
	tok.db_set({
		"ts_pre_grn_exit_approved": 1,
		"ts_pre_grn_exit_approved_by": frappe.session.user,
		"ts_pre_grn_exit_approved_at": now_datetime(),
	})
	return {"ok": True, "token": token_name, "released": True}


def _sales_out_setting(field, allowed, default):
	"""A Sales-truck setting on TS Settings (read from tabSingles, as
	_po_route_by_cost_center). Blank, unknown or a read error = the default."""
	try:
		val = frappe.db.sql(
			"SELECT value FROM `tabSingles` WHERE doctype = 'TS Settings' AND field = %s LIMIT 1", field)
		val = (val[0][0] or "") if val else ""
	except Exception:
		frappe.clear_messages()
		val = ""
	return val if val in allowed else default


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def sales_out_invoice_search(doctype, txt, searchfield, start, page_len, filters):
	"""Picker for "Link Sales Invoice & Exit": submitted invoices that are not a
	credit note, have Update Stock off and are not yet linked or delivered."""
	frappe.only_for(MARK_EXIT_MATERIAL_ROLES)
	return frappe.db.sql("""SELECT si.name, si.customer_name, si.posting_date, si.total_qty
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1 AND si.is_return = 0 AND si.update_stock = 0
		AND (si.name LIKE %(txt)s OR si.customer_name LIKE %(txt)s)
		AND NOT EXISTS (SELECT 1 FROM `tabTS Gate Entry` ge
			WHERE ge.sales_invoice = si.name AND ge.docstatus = 1 AND ge.stock_direction = 'Stock OUT')
		AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` dni
			JOIN `tabDelivery Note` dn ON dn.name = dni.parent
			WHERE dni.against_sales_invoice = si.name AND dn.docstatus = 1)
		AND NOT EXISTS (SELECT 1 FROM `tabSales Invoice Item` sii
			WHERE sii.parent = si.name AND IFNULL(sii.delivery_note, '') != '')
		ORDER BY si.creation DESC
		LIMIT %(start)s, %(page_len)s""",
		{"txt": "%{0}%".format(txt or ""), "start": cint(start), "page_len": cint(page_len) or 20})
