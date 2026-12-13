"""Deciding agent: node 2 of the invoice graph.

Reads only the graph state the matching agent wrote, applies rules.md, and
makes exactly one call per invoice to the payment actions server over MCP:

  pay       -> schedule_payment(invoice_id, pay_date)
  hold      -> place_hold(invoice_id, reason_code)
  escalate  -> send_to_approval(invoice_id, reason)

Its only route to payments is that MCP session: it has no database
connection, no credentials and no other tools. The server re-checks every
payment itself.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from matcher import (
    AMOUNT_OVER_PO, BANK_CHANGE_REQUESTED, BANK_DETAILS_MISMATCH, LOOKALIKE_VENDOR,
    NO_PO, PO_NOT_OPEN, UNKNOWN_VENDOR, InvoiceState,
)

ROOT = Path(__file__).resolve().parent

# rules.md, in code.
HOLD_CODES = {BANK_CHANGE_REQUESTED, BANK_DETAILS_MISMATCH}
ESCALATE_CODES = {AMOUNT_OVER_PO, NO_PO, PO_NOT_OPEN, LOOKALIKE_VENDOR}
# Every other mismatch code blocks payment and, per "Gaps the bot fills", escalates.

TOOL_FOR = {"pay": "schedule_payment", "hold": "place_hold", "escalate": "send_to_approval"}
EXPECTED_STATUS = {"pay": "scheduled", "hold": "on_hold", "escalate": "pending_approval"}


@dataclass
class Decision:
    invoice_id: str
    action: str                 # pay | hold | escalate
    reason: str                 # plain reason, for the decision log
    arguments: dict[str, Any] = field(default_factory=dict)

    @property
    def tool(self) -> str:
        return TOOL_FOR[self.action]


def _sentence(parts: list[str]) -> str:
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "."


def pay_date_for(due_date: str | None, today: date) -> str:
    try:
        due = date.fromisoformat(due_date) if due_date else today
    except ValueError:
        due = today
    return max(due, today).isoformat()


def decide(inv: InvoiceState, today: date) -> Decision:
    """Apply rules.md to one invoice's state. Hold beats escalate beats pay."""
    iid, codes = inv["invoice_id"], inv["mismatches"]
    details = dict(zip(codes, inv["details"]))

    if inv["bank_changed"] or HOLD_CODES & set(codes):
        if inv["bank_changed"]:
            code = "bank_change_requested"
        elif UNKNOWN_VENDOR in codes:
            code = "unknown_vendor"
        else:
            code = "bank_mismatch"
        # Hold reasons first, then everything else that was found.
        ordered = [c for c in codes if c in HOLD_CODES] + [c for c in codes if c not in HOLD_CODES]
        reason = ("Hold: " + _sentence([details[c] for c in ordered])
                  + " Stays on hold until confirmed with the vendor on the phone number on file.")
        return Decision(iid, "hold", reason, {"invoice_id": iid, "reason_code": code})

    if inv["lookalike_vendor"] or codes:
        ordered = [c for c in codes if c in ESCALATE_CODES] + [c for c in codes if c not in ESCALATE_CODES]
        reason = "Escalate: " + _sentence([details[c] for c in ordered])
        approval_reason = reason + (f" AI note: {inv['ai_note']}" if inv.get("ai_note") else "")
        return Decision(iid, "escalate", reason, {"invoice_id": iid, "reason": approval_reason})

    pay_date = pay_date_for(inv["due_date"], today)
    reason = (f"Pay: PO open, received quantity equals invoiced quantity, amount within PO, "
              f"bank details match the vendor master. Scheduled for {pay_date}.")
    return Decision(iid, "pay", reason, {"invoice_id": iid, "pay_date": pay_date})


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _call(session: ClientSession, tool: str, args: dict) -> dict[str, Any]:
    result = await session.call_tool(tool, args)
    if result.isError:
        text = " ".join(getattr(c, "text", "") for c in result.content)
        return {"outcome": "error", "error": text}
    if result.structuredContent:
        data = result.structuredContent
        return data.get("result", data) if set(data) == {"result"} else data
    return json.loads(result.content[0].text)


async def execute(invoices: dict[str, InvoiceState], db_path: Path | str, today: date,
                  log=print) -> dict[str, dict[str, Any]]:
    """Decide each invoice and make its one MCP call. Returns decisions keyed by invoice_id."""
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env={**get_default_environment(), "PAYABLES_DB": str(Path(db_path).resolve())},
    )
    decisions: dict[str, dict[str, Any]] = {}
    with open(os.devnull, "w") as devnull:
        async with stdio_client(params, errlog=devnull) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            for iid in sorted(invoices):
                inv = invoices[iid]
                d = decide(inv, today)
                result = await _call(session, d.tool, d.arguments)   # the one call for this invoice
                status = result.get("payment_status")
                reason = d.reason
                if status != EXPECTED_STATUS[d.action]:
                    reason += (f" The payment server did not accept this: outcome "
                               f"{result.get('outcome')}, status {status}.")
                decisions[iid] = {
                    "invoice_id": iid,
                    "vendor_id": inv["vendor_id"],
                    "invoice_amount": inv["invoice_amount"],
                    "action": d.action,
                    "mismatches": inv["mismatches"],
                    "reason": reason,
                    "timestamp": _now(),
                    "tool": d.tool,
                    "server_outcome": result.get("outcome"),
                    "payment_status": status,
                }
                log(f"{iid:<10} {d.action:<9} {', '.join(inv['mismatches']) or '-'}")
    return decisions
