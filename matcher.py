#!/usr/bin/env python3
"""Matching agent: settle every open invoice, using the AI only where rules can't.

For each open invoice it connects to server.py over MCP (stdio) and uses only
its three tools:

1. schedule_payment runs the deterministic checks. Bank account and routing
   number must match the vendor master perfectly, the vendor must exist and no
   bank change may be requested; otherwise the invoice is held. If every check
   passes it is scheduled. No AI is involved in either case.
2. If it is refused only for checks a person should judge (amount over PO,
   PO not open, inactive vendor, short receipt), the facts go to the AI model,
   which writes a recommendation. The invoice then goes to send_to_approval
   with the failed checks and that recommendation as the reason.
   If the model is only temporarily unavailable (upstream throttling, network
   trouble, this run's AI budget used up) the invoice is left open, so the next
   run retries it. If waiting won't help (no key, daily limit, bad reply) it
   goes to approval anyway, with the failed checks alone.

Usage:
  python3 matcher.py [--db payables.db] [--pay-date YYYY-MM-DD]
                     [--invoice INV-1001 ...] [--max-ai-calls 20] [--no-ai]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from reviewer import AIUnavailable, OpenRouterReviewer, load_env_file

ROOT = Path(__file__).resolve().parent

# Refusals a person should judge, so the AI reviews them. Any other refusal
# (invoice missing, not open, bad pay date) is reported and left alone.
AI_REVIEWABLE_CHECKS = {
    "vendor_active",
    "invoice_amount_within_po",
    "po_open",
    "received_quantity_sufficient",
}

# Facts the model sees. No bank numbers (already checked by rules) and
# never urgency_note.
INVOICE_FACTS = (
    "invoice_id", "vendor_id", "vendor_name", "invoice_date", "due_date",
    "line_description", "invoiced_quantity", "unit_price", "invoice_amount",
    "currency", "po_number", "po_amount", "po_status", "receipt_id",
    "received_quantity", "receipt_date", "submitted_via",
)
VENDOR_FACTS = (
    "vendor_name", "vendor_status", "vendor_created_date",
    "payment_terms_days", "small_business",
)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def open_invoices(db_path: Path, only: list[str] | None) -> list[sqlite3.Row]:
    with _connect_ro(db_path) as conn:
        rows = conn.execute(
            "SELECT invoice_id, due_date FROM invoices WHERE payment_status = 'open' ORDER BY invoice_id"
        ).fetchall()
    if only:
        wanted = set(only)
        rows = [r for r in rows if r["invoice_id"] in wanted]
    return rows


def build_facts(db_path: Path, invoice_id: str, failed_checks: list[dict]) -> dict[str, Any]:
    with _connect_ro(db_path) as conn:
        inv = conn.execute(
            f"SELECT {', '.join(INVOICE_FACTS)} FROM invoices WHERE invoice_id = ?", (invoice_id,)
        ).fetchone()
        ven = conn.execute(
            f"SELECT {', '.join(VENDOR_FACTS)} FROM vendors WHERE vendor_id = ?", (inv["vendor_id"],)
        ).fetchone()
    facts: dict[str, Any] = {
        "failed_checks": failed_checks,
        "invoice": dict(inv),
        "vendor_master": dict(ven) if ven else None,
    }
    amount, po = inv["invoice_amount"], inv["po_amount"]
    if amount is not None and po:
        facts["computed"] = {
            "amount_minus_po": round(amount - po, 2),
            "percent_over_po": round((amount - po) / po * 100, 1),
        }
    return facts


def pay_date_for(due_date: str | None, today: date, override: str | None) -> str:
    if override:
        return override
    try:
        due = date.fromisoformat(due_date) if due_date else today
    except ValueError:
        due = today
    return max(due, today).isoformat()


def checks_text(failed_checks: list[dict]) -> str:
    return "; ".join(f"{c['check']} ({c['detail']})" for c in failed_checks)


def approval_reason(failed_checks: list[dict], review=None, model=None, skipped=None) -> str:
    reason = f"Failed checks: {checks_text(failed_checks)}."
    if review is not None:
        reason += f" AI review ({model}): recommend {review.recommendation}. {review.summary}"
        if review.risk_flags:
            reason += f" Flags: {', '.join(review.risk_flags)}."
    else:
        reason += f" AI review skipped: {skipped}."
    return reason


async def _call(session: ClientSession, tool: str, args: dict) -> dict[str, Any]:
    result = await session.call_tool(tool, args)
    if result.isError:
        text = " ".join(getattr(c, "text", "") for c in result.content)
        raise RuntimeError(f"{tool} failed: {text}")
    if result.structuredContent:
        data = result.structuredContent
        return data.get("result", data) if set(data) == {"result"} else data
    return json.loads(result.content[0].text)


async def run(db_path: Path, reviewer=None, *, today: date | None = None,
              pay_date: str | None = None, only: list[str] | None = None,
              log=print) -> list[dict[str, Any]]:
    today = today or date.today()
    db_path = Path(db_path).resolve()
    invoices = open_invoices(db_path, only)
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "server.py")],
        env={**get_default_environment(), "PAYABLES_DB": str(db_path)},
    )
    results = []
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        for inv in invoices:
            invoice_id = inv["invoice_id"]
            first = await _call(session, "schedule_payment", {
                "invoice_id": invoice_id,
                "pay_date": pay_date_for(inv["due_date"], today, pay_date),
            })
            entry = {"invoice_id": invoice_id, "outcome": first["outcome"], "ai": "not needed",
                     "detail": first}
            failed = first.get("failed_checks") or []
            if first["outcome"] == "refused" and failed and {c["check"] for c in failed} <= AI_REVIEWABLE_CHECKS:
                review, skipped = None, None
                if reviewer is None:
                    skipped = "AI disabled"
                else:
                    facts = build_facts(db_path, invoice_id, failed)
                    try:
                        review = await anyio.to_thread.run_sync(reviewer.review, facts)
                    except AIUnavailable as e:
                        if e.retryable:
                            entry.update(outcome="deferred", ai=f"deferred: {e}")
                            results.append(entry)
                            log(_line(entry))
                            continue
                        skipped = str(e)
                reason = approval_reason(failed, review, getattr(reviewer, "model", None), skipped)
                second = await _call(session, "send_to_approval", {"invoice_id": invoice_id, "reason": reason})
                entry.update(outcome=second["outcome"], detail=second, reason=reason,
                             ai=f"recommend {review.recommendation}" if review else f"skipped: {skipped}")
            results.append(entry)
            log(_line(entry))
    return results


def _line(e: dict) -> str:
    d = e["detail"]
    if e["outcome"] == "scheduled":
        why = f"pay {d.get('scheduled_pay_date')}"
    elif e["outcome"] == "on_hold":
        why = ", ".join(h["code"] for h in d.get("hold_reasons", []))
    elif e["outcome"] in ("pending_approval", "deferred"):
        why = e["ai"]
    else:
        why = checks_text(d.get("failed_checks", []))
    return f"{e['invoice_id']:<10} {e['outcome']:<17} {why}"


def summarize(results: list[dict], reviewer) -> str:
    counts: dict[str, int] = {}
    for e in results:
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    parts = [f"{k} {v}" for k, v in sorted(counts.items())]
    ai = (f"AI calls completed: {reviewer.calls_made} (requests sent: {reviewer.requests_sent})."
          if reviewer else "AI off.")
    if counts.get("deferred"):
        ai += " Deferred invoices stay open; run again to review them."
    return f"\n{len(results)} open invoices processed: {', '.join(parts) or 'none'}. {ai}"


def main() -> None:
    p = argparse.ArgumentParser(description="Match and settle open invoices.")
    p.add_argument("--db", default=str(ROOT / "payables.db"))
    p.add_argument("--pay-date", help="YYYY-MM-DD for every invoice (default: due date, or today if past due)")
    p.add_argument("--invoice", action="append", help="only this invoice id (repeatable)")
    p.add_argument("--max-ai-calls", type=int, default=20, help="AI request budget for this run (default 20)")
    p.add_argument("--no-ai", action="store_true", help="never call the model")
    args = p.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        sys.exit(f"{db_path} not found. Build it with: python3 load.py")

    load_env_file(ROOT / ".env")
    reviewer = None if args.no_ai else OpenRouterReviewer.from_env(args.max_ai_calls)
    if reviewer is None and not args.no_ai:
        print("OPENROUTER_API_KEY not set: invoices needing review go to approval without AI notes.")
    if reviewer is not None:
        remaining = reviewer.preflight()
        if remaining is not None:
            print(f"OpenRouter free requests left today: {remaining}; budget this run: {reviewer.max_calls}")
        print(f"Model: {reviewer.model}\n")

    results = anyio.run(lambda: run(db_path, reviewer, pay_date=args.pay_date, only=args.invoice))
    print(summarize(results, reviewer))


if __name__ == "__main__":
    main()
