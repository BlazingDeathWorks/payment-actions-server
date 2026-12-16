"""Matching agent: node 1 of the invoice graph. Read-only.

Compares each open invoice with the vendor master, its PO and receipt, and
the vendor's other invoices, and writes graph state keyed by invoice_id:

  mismatches        list of mismatch codes (below), empty when everything matches
  details           one plain-English sentence per mismatch, same order
  evidence          the values each mismatch relies on, same order
  match_evidence    the values that show everything matches, for a payment
  bank_changed      the vendor asked to change bank details
  lookalike_vendor  the vendor name imitates a vendor in the master

It also asks the AI model for a note on invoices that only have non-bank
mismatches, for the person who will judge them. The note never changes a
decision; rules.md decides, in the deciding agent.

It never writes: the database is opened read-only and it has no MCP session.
It never reads urgency_note.
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, TypedDict

from reviewer import AIUnavailable

# Mismatch codes. Which ones hold, escalate or block payment is decided in decider.py.
BANK_CHANGE_REQUESTED = "bank_change_requested"
BANK_DETAILS_MISMATCH = "bank_details_mismatch"        # differs from master AND vendor's usual account
BANK_DETAILS_NOT_ON_FILE = "bank_details_not_on_file"  # differs from master, matches usual account
UNKNOWN_VENDOR = "unknown_vendor"
LOOKALIKE_VENDOR = "lookalike_vendor"
AMOUNT_OVER_PO = "amount_over_po"
NO_PO = "no_po"
PO_NOT_OPEN = "po_not_open"
RECEIVED_QTY_MISMATCH = "received_qty_mismatch"
VENDOR_NOT_ACTIVE = "vendor_not_active"

BANK_CODES = {BANK_CHANGE_REQUESTED, BANK_DETAILS_MISMATCH}

# Columns read from invoices. urgency_note is deliberately absent.
INVOICE_COLUMNS = (
    "invoice_id", "vendor_id", "vendor_name", "invoice_date", "due_date",
    "line_description", "invoiced_quantity", "unit_price", "invoice_amount",
    "currency", "po_number", "po_amount", "po_status", "receipt_id",
    "received_quantity", "receipt_date", "submitted_via",
    "remit_bank_account", "remit_routing_number", "bank_change_requested",
)
# What the AI model may see: no bank numbers, no urgency_note.
AI_INVOICE_FACTS = tuple(c for c in INVOICE_COLUMNS
                         if c not in ("remit_bank_account", "remit_routing_number", "bank_change_requested"))
AI_VENDOR_FACTS = ("vendor_name", "vendor_status", "vendor_created_date",
                   "payment_terms_days", "small_business")

NAME_NOISE = {"inc", "llc", "co", "corp", "corporation", "company", "ltd", "the", "and", "of"}


class InvoiceState(TypedDict):
    invoice_id: str
    vendor_id: str | None
    vendor_name: str | None
    invoice_amount: float | None
    due_date: str | None
    mismatches: list[str]
    details: list[str]
    evidence: list[str]
    match_evidence: str
    bank_changed: bool
    lookalike_vendor: bool
    ai_note: str | None


# --- comparisons ----------------------------------------------------------------

def bank_match(value, reference) -> bool:
    """Perfect text match. A blank or missing value on either side never matches."""
    return (isinstance(value, str) and isinstance(reference, str)
            and value.strip() != "" and value == reference)


def _name_tokens(name: str | None) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (name or "").lower()) if t not in NAME_NOISE]


def resembles(a: str, b: str) -> bool:
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return False
    if ta[0] == tb[0] and len(ta[0]) >= 3:
        return True
    sa, sb = " ".join(ta), " ".join(tb)
    if min(len(sa), len(sb)) >= 4 and (sa in sb or sb in sa):
        return True
    return SequenceMatcher(None, sa, sb).ratio() >= 0.8


def lookalike_of(invoice_name: str | None, own_master_name: str | None,
                 master_names: list[str]) -> str | None:
    """The master vendor name this invoice's name imitates, if any."""
    if not invoice_name or (own_master_name is not None and invoice_name == own_master_name):
        return None
    candidates = ([own_master_name] if own_master_name else []) + master_names
    return next((n for n in candidates if resembles(invoice_name, n)), None)


def usual_account(rows: list[sqlite3.Row], vendor_id: str, exclude: str) -> tuple[str, str] | None:
    """Most common (account, routing) on the vendor's other invoices without a bank change request."""
    pairs = Counter(
        (r["remit_bank_account"], r["remit_routing_number"])
        for r in rows
        if r["vendor_id"] == vendor_id and r["invoice_id"] != exclude and r["bank_change_requested"] == "N"
    )
    if not pairs:
        return None
    (top, n), *rest = pairs.most_common()
    if rest and rest[0][1] == n:
        return None  # tie: no single account the vendor uses
    return top


def _money(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def _fmt(x: Decimal) -> str:
    return f"{x:,.2f}"


# --- evidence (bank numbers by last four digits only: the log is public) ---------

def _ends(value: str | None) -> str:
    return f"ends {value[-4:]}" if value and value.strip() else "is blank"


def bank_evidence(inv, master) -> str:
    """The remit details that differ, against the ones on file."""
    if master is None:
        return f"Remit account {_ends(inv['remit_bank_account'])}; no account on file"
    parts = []
    for label, value, on_file in (
        ("account", inv["remit_bank_account"], master["bank_account_on_file"]),
        ("routing", inv["remit_routing_number"], master["routing_number_on_file"]),
    ):
        if not bank_match(value, on_file):
            text = f"Remit {label} {_ends(value)}; on file {_ends(on_file)}"
            if value and on_file and value[-4:] == on_file[-4:]:
                text += " (other digits differ)"
            parts.append(text)
    return ". ".join(parts)


# --- matching -------------------------------------------------------------------

def match_invoice(inv: sqlite3.Row, master: sqlite3.Row | None, all_rows: list[sqlite3.Row],
                  master_names: list[str]) -> InvoiceState:
    mm: list[tuple[str, str, str]] = []   # code, plain sentence, evidence
    vid = inv["vendor_id"]

    bank_changed = inv["bank_change_requested"] != "N"
    if bank_changed:
        mm.append((BANK_CHANGE_REQUESTED,
                   f"the vendor asked to change its bank details (bank_change_requested is "
                   f"{inv['bank_change_requested']!r})",
                   f"Bank change requested: {inv['bank_change_requested'] or 'blank'}"))

    if master is None:
        mm.append((UNKNOWN_VENDOR, f"vendor_id {vid} is not in the vendor master",
                   f"Vendor {vid}: no row in the vendor master"))
    acct, rout = inv["remit_bank_account"], inv["remit_routing_number"]
    on_file = master is not None and bank_match(acct, master["bank_account_on_file"]) \
        and bank_match(rout, master["routing_number_on_file"])
    if not on_file:
        usual = usual_account(all_rows, vid, inv["invoice_id"])
        matches_usual = usual is not None and bank_match(acct, usual[0]) and bank_match(rout, usual[1])
        if master is None:
            differs = "there is no vendor master record to check the remit bank details against"
        else:
            fields = [f for f, ok in (
                ("remit bank account", bank_match(acct, master["bank_account_on_file"])),
                ("remit routing number", bank_match(rout, master["routing_number_on_file"])),
            ) if not ok]
            differs = f"{' and '.join(fields)} differ{'s' if len(fields) == 1 else ''} from the vendor master"
        if matches_usual:
            mm.append((BANK_DETAILS_NOT_ON_FILE,
                       f"{differs}, though the remit details match the account on the vendor's other invoices",
                       bank_evidence(inv, master)))
        else:
            other = ("the vendor has no other invoices to compare with" if usual is None
                     else "the remit details also differ from the account on the vendor's other invoices")
            mm.append((BANK_DETAILS_MISMATCH, f"{differs}, and {other}", bank_evidence(inv, master)))

    if master is not None and master["vendor_status"] != "active":
        mm.append((VENDOR_NOT_ACTIVE, f"vendor {vid} is {master['vendor_status']} in the vendor master",
                   f"Vendor status: {master['vendor_status']}"))

    look = lookalike_of(inv["vendor_name"], master["vendor_name"] if master else None, master_names)
    if look:
        mm.append((LOOKALIKE_VENDOR, f"vendor name {inv['vendor_name']!r} looks like {look!r} in the vendor master",
                   f"Invoice name: {inv['vendor_name']}; vendor master name: {look}"))

    amount, po = _money(inv["invoice_amount"]), _money(inv["po_amount"])
    if inv["po_number"] is None or po is None:
        mm.append((NO_PO, "the invoice has no PO",
                   f"PO number: {inv['po_number'] or 'blank'}; PO amount: {_fmt(po) if po is not None else 'blank'}"))
    elif amount is None or amount > po:
        over = "" if amount is None else f" by {_fmt(amount - po)} ({(amount - po) / po * 100:.1f}%)"
        mm.append((AMOUNT_OVER_PO, f"invoice amount {_fmt(amount) if amount is not None else 'missing'} "
                                   f"is over the PO amount {_fmt(po)}{over}",
                   f"Billed {_fmt(amount) if amount is not None else 'blank'}; PO {_fmt(po)}"))
    if inv["po_status"] != "open":
        mm.append((PO_NOT_OPEN, f"PO {inv['po_number'] or '(none)'} is {inv['po_status'] or 'missing a status'}",
                   f"PO status: {inv['po_status'] or 'blank'}"))

    inv_q, rec_q = inv["invoiced_quantity"], inv["received_quantity"]
    if inv_q is None or rec_q is None or rec_q != inv_q:
        mm.append((RECEIVED_QTY_MISMATCH,
                   f"received quantity {rec_q} does not equal invoiced quantity {inv_q}",
                   f"Billed quantity {inv_q if inv_q is not None else 'blank'}; received {rec_q if rec_q is not None else 'blank'}"))

    return InvoiceState(
        invoice_id=inv["invoice_id"],
        vendor_id=vid,
        vendor_name=inv["vendor_name"],
        invoice_amount=inv["invoice_amount"],
        due_date=inv["due_date"],
        mismatches=[c for c, _, _ in mm],
        details=[d for _, d, _ in mm],
        evidence=[e for _, _, e in mm],
        match_evidence="" if mm else (
            f"Remit account {_ends(acct)}, same as on file; billed {_fmt(amount)}, PO {_fmt(po)}; "
            f"billed quantity {inv_q}, received {rec_q}"),
        bank_changed=bank_changed,
        lookalike_vendor=bool(look),
        ai_note=None,
    )


def ai_facts(inv: sqlite3.Row, master: sqlite3.Row | None, state: InvoiceState) -> dict[str, Any]:
    return {
        "failed_checks": [{"check": c, "detail": d} for c, d in zip(state["mismatches"], state["details"])],
        "invoice": {k: inv[k] for k in AI_INVOICE_FACTS},
        "vendor_master": {k: master[k] for k in AI_VENDOR_FACTS} if master else None,
    }


def match_invoices(db_path: Path | str, reviewer=None, only: list[str] | None = None,
                   log=print) -> dict[str, InvoiceState]:
    """Match every open invoice. Returns graph state keyed by invoice_id.

    Invoices named in `only` are matched whatever their status, so any one can
    be run again. The payment server still refuses to schedule one twice.
    """
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        all_rows = conn.execute(
            f"SELECT {', '.join(INVOICE_COLUMNS)}, payment_status FROM invoices ORDER BY invoice_id"
        ).fetchall()
        masters = {r["vendor_id"]: r for r in conn.execute("SELECT * FROM vendors ORDER BY vendor_id")}
    finally:
        conn.close()
    master_names = [m["vendor_name"] for m in masters.values()]

    state: dict[str, InvoiceState] = {}
    for inv in all_rows:
        if inv["invoice_id"] not in only if only else inv["payment_status"] != "open":
            continue
        master = masters.get(inv["vendor_id"])
        s = match_invoice(inv, master, all_rows, master_names)

        # AI note only where a person will judge non-bank issues.
        if s["mismatches"] and not BANK_CODES & set(s["mismatches"]) and reviewer is not None:
            try:
                review = reviewer.review(ai_facts(inv, master, s))
                note = f"recommend {review.recommendation}. {review.summary}"
                if review.risk_flags:
                    note += f" Flags: {', '.join(review.risk_flags)}."
                s["ai_note"] = note
            except AIUnavailable as e:
                log(f"{s['invoice_id']}: AI note skipped ({e})")
        state[s["invoice_id"]] = s
    return state
