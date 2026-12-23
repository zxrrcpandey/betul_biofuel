"""Display-only map of the gate-pass flow, for the Gate Flow Explorer page.

THIS MODULE IS DATA ABOUT THE FLOW, FOR DISPLAY — never an authority.
Enforcement code must NEVER import it: the page renders what the
controllers already enforce, and an import in the other direction would
invert that. test_gate_flow_explorer.py greps the app and fails if any
module outside gate_flow_explorer_api.py imports this one.

Every edge carries a `src` citation (file:line of the enforcing code) so
each drawn arrow traces to ground truth; the test suite asserts the format
and that every cited file exists. Edge `cls` vocabulary:
  physics  — physically impossible to reorder (padlock, red)
  finance  — reorder corrupts stock/GL (padlock, purple)
  policy   — enforced business rule, changed only by code (grey)
  flag     — controlled by the named TS Settings switch (green/dashed)
"""

FLOW_VERSION = "2.51.0"

# ── Flow switches ──────────────────────────────────────────────────────────
# `inflight_statuses`: token statuses whose in-plant count the confirmation
# dialog shows and the server re-verifies at write time.
# ts_flow_v28_enabled is READ-ONLY by decision 30 Aug 2026: its OFF position
# has no recovery path — the "Awaiting Unloading" unstick field
# `unloading_complete` is hidden+read_only with zero writers since
# TS Unloading Entry was hard-deleted in v2.8.0.
FLAGS = {
    "ts_two_pass_gates_enabled": {
        "label": "Two-pass G1/G2 gates",
        "desc": "Adds separate G1 and G2 material-entry steps before gross weighing.",
        "impact_on": "Trucks will need a G2 material entry before the weighbridge accepts them.",
        "impact_off": "Trucks go straight from Gate Entry to the weighbridge again — but trucks currently at "
                      "G1 Entered are stranded (Gate Entry only accepts them at PO Linked / G2 Entered) until "
                      "IT records their G2 material entry or the switch is restored.",
        "warning": "On 30 Apr 2026 this switch was flipped with trucks mid-flow. "
                   "They became invisible to the weighbridge operator's token picker within an hour.",
        "can_toggle": True,
        "inflight_statuses": ["PO Linked", "G1 Entered", "G2 Entered"],
    },
    "ts_flow_v28_enabled": {
        "label": "Direct gross → tare",
        "desc": "Skips the unloading checkpoint between gross and tare weighing.",
        "impact_on": "Tare can be recorded immediately after gross.",
        "impact_off": "Re-inserts the unloading checkpoint — WHICH HAS NO OPERATOR RECOVERY PATH.",
        "warning": "Read-only: switching OFF strands every in-flight RM truck at Gross Weighed. "
                   "The release field is hidden with zero writers since TS Unloading Entry was deleted in v2.8.0.",
        "can_toggle": False,
        "inflight_statuses": ["Gross Weighed"],
    },
    "ts_grain_defer_enabled": {
        "label": "Grain PO-link hold",
        "desc": "Grain trucks may enter without a PO but cannot exit until one is linked, or Stores releases.",
        "impact_on": "Grain trucks enter PO-free; the hold applies at the exit gate.",
        "impact_off": "Grain trucks require a PO at Gate Entry again — and EVERY hold currently active is "
                      "RELEASED IMMEDIATELY: held grain trucks can exit with no PO linked and no GRN.",
        "warning": "Switching OFF does not preserve existing holds — exit_hold_active() returns False the "
                   "moment the switch is off, bypassing the Stores release approval entirely.",
        "can_toggle": True,
        # Counted by the REAL hold predicate (deferred GE, no GRN), not by token
        # status — live-data audit 30 Aug: 4 of 6 genuinely-held trucks sat at
        # PO Linked, outside any status list, while 176 status-counted trucks
        # were mostly not held at all.
        "inflight_kind": "grain_hold",
        "inflight_label": "grain trucks currently HELD (PO not linked, no GRN)",
        "inflight_statuses": ["Tare Weighed", "GRN Created"],
    },
    "block_grn_on_inspection_pending": {
        "label": "Inspection blocks GRN",
        "desc": "Non-RM: GRN waits for inspection approval. REJECTED material is always blocked, with or without this switch.",
        "impact_on": "Non-RM GRNs wait until Material Inspection is approved.",
        "impact_off": "Pending inspections stop blocking Non-RM GRNs (Rejected still always blocks).",
        "warning": "",
        "can_toggle": True,
        "inflight_statuses": ["PO Linked", "Gross Weighed", "Tare Weighed"],
    },
    "ts_qc_gate_enabled": {
        "label": "QC gate on Purchase Invoice",
        "desc": "Purchase Invoice requires an approved Quality Inspection first. Applies at billing, not at the gate.",
        "impact_on": "Purchase Invoices will require QC approval before submission.",
        "impact_off": "Purchase Invoices stop requiring QC approval.",
        "warning": "",
        "can_toggle": True,
        # This gate acts at BILLING, long after exit — truck counts would show 0
        # and defeat the typed-count friction, so it counts draft PIs instead.
        "inflight_kind": "draft_pi",
        "inflight_label": "draft Purchase Invoices affected",
        "inflight_statuses": ["GRN Created"],
    },
    "ts_qc_v29_enabled": {
        "label": "Deduction Sheet gate on Purchase Invoice",
        "desc": "Grain Purchase Invoices are blocked until the Deduction Sheet is submitted.",
        "impact_on": "Grain Purchase Invoices will require a submitted Deduction Sheet.",
        "impact_off": "Purchase Invoices stop requiring the Deduction Sheet.",
        "warning": "",
        "can_toggle": True,
        "inflight_kind": "draft_pi",
        "inflight_label": "draft Purchase Invoices (the DS gate affects the grain ones among these)",
        "inflight_statuses": ["GRN Created"],
    },
    "ts_rst_enforcement_enabled": {
        "label": "RST number at gross",
        "desc": "Gross weight cannot be saved without a unique, digits-only RST number.",
        "impact_on": "Weighbridge operators must enter an RST slip number with every first gross weight.",
        "impact_off": "RST becomes optional again at the weighbridge.",
        "warning": "",
        "can_toggle": True,
        "inflight_statuses": ["PO Linked", "G2 Entered"],
    },
}

# Legal token statuses that no code writes any more (kept for old rows).
PHANTOM_STATUSES = ["Quality Done", "Graded", "Unloading", "Loading Done", "Dispatch Ready"]

LANES = [
    {
        "key": "stock_in",
        "label": "Stock IN — Raw Material",
        "nodes": [
            # count_mode: "live" (default; tokens sitting at this status now),
            # "today" (terminal statuses — an all-time total labelled "in plant"
            # was ui-audit finding H1), "none" (shared origin — H2 double-count).
            {"status": "Token Generated", "label": "Token Generated", "kind": "live",
             "count_label": "at gate (all directions)"},
            {"status": "G1 Entered", "label": "G1 Entered", "kind": "flag", "flag": "ts_two_pass_gates_enabled"},
            {"status": "G2 Entered", "label": "G2 Entered", "kind": "flag", "flag": "ts_two_pass_gates_enabled"},
            {"status": "PO Linked", "label": "PO Linked", "kind": "live"},
            {"status": "Gross Weighed", "label": "Gross Weighed", "kind": "live"},
            {"status": "Tare Weighed", "label": "Tare Weighed", "kind": "live"},
            {"status": "GRN Created", "label": "GRN Created", "kind": "live"},
            {"status": "Plant Exited", "label": "Plant Exited", "kind": "live",
             "count_label": "awaiting G1 exit"},
            {"status": "Campus Exited", "label": "Campus Exited", "kind": "terminal",
             "count_mode": "today", "count_label": "exited today"},
        ],
        "edges": [
            {"frm": "Token Generated", "to": "PO Linked", "cls": "policy",
             "label": "Gate Entry submit", "src": "ts_gate_entry/doctype/ts_gate_entry/ts_gate_entry.py:183-194,334-356"},
            {"frm": "Token Generated", "to": "G1 Entered", "cls": "flag", "flag": "ts_two_pass_gates_enabled",
             "label": "GE submit (two-pass)", "src": "ts_gate_entry/doctype/ts_gate_entry/ts_gate_entry.py:334-356"},
            {"frm": "G1 Entered", "to": "G2 Entered", "cls": "flag", "flag": "ts_two_pass_gates_enabled",
             "label": "G2 material entry", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:792-816"},
            {"frm": "G2 Entered", "to": "Gross Weighed", "cls": "flag", "flag": "ts_two_pass_gates_enabled",
             "label": "gross gate", "src": "ts_gate_entry/doctype/ts_weighbridge_log/ts_weighbridge_log.py:90-117"},
            {"frm": "PO Linked", "to": "Gross Weighed", "cls": "policy",
             "label": "weighbridge accepts", "src": "ts_gate_entry/doctype/ts_weighbridge_log/ts_weighbridge_log.py:61-80"},
            {"frm": "Gross Weighed", "to": "Tare Weighed", "cls": "physics",
             "label": "net = gross − tare", "src": "ts_gate_entry/doctype/ts_weighbridge_log/ts_weighbridge_log.py:190-197,323-343"},
            {"frm": "Tare Weighed", "to": "GRN Created", "cls": "finance",
             "label": "GRN qty = net kg", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:245-295"},
            {"frm": "Tare Weighed", "to": "Plant Exited", "cls": "policy",
             "label": "pre-GRN release (Stores)", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:971-1034"},
            {"frm": "GRN Created", "to": "Plant Exited", "cls": "flag", "flag": "ts_grain_defer_enabled",
             "label": "G2 exit · grain hold", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:820-928"},
            {"frm": "Plant Exited", "to": "Campus Exited", "cls": "physics",
             "label": "two gates in series", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:902-907"},
        ],
    },
    {
        "key": "stock_out",
        "label": "Stock OUT",
        "nodes": [
            {"status": "Token Generated", "label": "Token Generated", "kind": "live",
             "count_mode": "none", "count_label": "counted in Stock IN lane"},
            {"status": "SI Linked", "label": "SI Linked", "kind": "live"},
            {"status": "Tare Recorded", "label": "Tare Recorded", "kind": "live"},
            {"status": "Gross Recorded", "label": "Gross Recorded", "kind": "live"},
            {"status": "Exited", "label": "Exited", "kind": "terminal",
             "count_mode": "today", "count_label": "exited today"},
        ],
        "edges": [
            {"frm": "Token Generated", "to": "SI Linked", "cls": "policy",
             "label": "Gate Entry (Sales Invoice)", "src": "ts_gate_entry/doctype/ts_gate_entry/ts_gate_entry.py:334-356"},
            {"frm": "SI Linked", "to": "Tare Recorded", "cls": "physics",
             "label": "weigh empty first", "src": "ts_gate_entry/doctype/ts_weighbridge_log/ts_weighbridge_log.py:351-379"},
            {"frm": "Tare Recorded", "to": "Gross Recorded", "cls": "physics",
             "label": "load between weighs", "src": "ts_gate_entry/doctype/ts_weighbridge_log/ts_weighbridge_log.py:323-331,430-440"},
            {"frm": "Gross Recorded", "to": "Exited", "cls": "finance",
             "label": "DN auto-submits weighed net", "src": "ts_gate_entry/doctype/ts_token/ts_token.py:481-514,627-721"},
        ],
    },
]

# Post-Tare order-free cluster (deliberately NOT a lane: no order between chips).
CLUSTER = {
    "label": "Any order after Tare Weighed (v2.8 client decision)",
    "chips": ["GRN / Purchase Receipt", "Quality Inspection", "Deduction Sheet"],
    "converge_label": "Purchase Invoice — the single financial sync point",
    "converge_cls": "finance",
    "gates": ["ts_qc_gate_enabled", "ts_qc_v29_enabled", "block_grn_on_inspection_pending"],
    "src": "ts_gate_entry/ts_pi_qc_gate.py:67,133",
}
