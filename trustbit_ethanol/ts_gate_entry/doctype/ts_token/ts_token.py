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
# Who may press Mark Exit on a Stock OUT dispatch vehicle (v2.80.0).
MARK_EXIT_MATERIAL_ROLES = (TWO_PASS_G1_ROLE, TWO_PASS_G2_ROLE, "IT Head", "System Manager")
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
	def mark_exit(self):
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
				frappe.throw(_("Only G1 / G2 gate staff can mark a dispatch vehicle as exited."), frappe.PermissionError)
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
			# Stock OUT: create Delivery Note on exit
			if self.stock_direction == "Stock OUT":
				self._create_delivery_note()

			self.status = "Exited"
			self.db_set({
				"g1_exit_time": exit_time,
				"status": "Exited"
			})
			self._update_vehicle_master()
			self._update_transport_master()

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

	def _create_delivery_note(self):
		"""Create Delivery Note for Stock OUT on exit."""
		gate_entry = frappe.db.get_value(
			"TS Gate Entry",
			{"token_number": self.name, "docstatus": 1},
			["name", "sales_invoice"],
			as_dict=True
		)
		if not gate_entry or not gate_entry.sales_invoice:
			frappe.throw("No submitted Gate Entry with Sales Invoice found for this token")

		si = frappe.get_doc("Sales Invoice", gate_entry.sales_invoice)

		# Get weighbridge net weight
		wb_log = frappe.db.get_value(
			"TS Weighbridge Log",
			{"token_number": self.name},
			["gross_weight", "tare_weight", "net_weight"],
			as_dict=True
		)

		# Build DN items from SI items
		dn_items = []
		gate_entry_items = frappe.get_all(
			"TS Gate Entry Item",
			filters={"parent": gate_entry.name},
			fields=["item_code", "item_name", "ordered_qty", "uom"]
		)

		net_weight_kg = flt(wb_log.net_weight) if wb_log and wb_log.net_weight else 0

		for ge_item in gate_entry_items:
			# Proportional weight distribution
			if len(gate_entry_items) == 1:
				weight_kg = net_weight_kg
			else:
				total_ordered = sum(flt(i.ordered_qty) for i in gate_entry_items)
				proportion = flt(ge_item.ordered_qty) / total_ordered if total_ordered else 1
				weight_kg = net_weight_kg * proportion

			item_uom = ge_item.uom or "Kg"
			if item_uom == "Kg":
				qty = weight_kg
			else:
				conversion_factor = self._get_uom_conversion_to_kg(ge_item.item_code, item_uom)
				if conversion_factor and flt(conversion_factor) > 0:
					qty = flt(weight_kg / conversion_factor, 3)
				else:
					qty = weight_kg
					item_uom = "Kg"

			# Find matching SI item for rate and reference
			si_item = frappe.db.get_value(
				"Sales Invoice Item",
				{"parent": si.name, "item_code": ge_item.item_code},
				["name", "rate", "warehouse"],
				as_dict=True
			)

			dn_items.append({
				"item_code": ge_item.item_code,
				"item_name": ge_item.item_name,
				"qty": qty if qty > 0 else flt(ge_item.ordered_qty),
				"uom": item_uom,
				"rate": flt(si_item.rate) if si_item else 0,
				"warehouse": si_item.warehouse if si_item else None,
				"against_sales_invoice": si.name,
				"si_detail": si_item.name if si_item else None,
			})

		settings = frappe.get_single("TS Settings")

		dn = frappe.get_doc({
			"doctype": "Delivery Note",
			"customer": si.customer,
			"customer_name": si.customer_name,
			"posting_date": getdate(),
			"company": si.company,
			"currency": si.currency,
			"selling_price_list": si.selling_price_list,
			"set_warehouse": settings.default_warehouse,
			"items": dn_items,
		})

		dn.flags.ignore_permissions = True
		dn.insert()
		dn.submit()

		self.db_set("delivery_note", dn.name)

		frappe.msgprint(
			f"Delivery Note <b>{dn.name}</b> created and submitted",
			title="Delivery Note Created",
			indicator="green"
		)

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
