#!/usr/bin/env python3
"""The invoice bot: a two-node LangGraph graph.

  match  (matcher.py)  read-only; writes per-invoice state keyed by invoice_id
  decide (decider.py)  reads that state; one MCP call per invoice: pay, hold or escalate

Rules live in rules.md. Usage:

  python3 graph.py --rebuild          # reload the CSVs, then decide every invoice
  python3 graph.py                    # decide the invoices that are still open
  python3 graph.py --invoice INV-1001 # run one invoice, whatever its status (repeatable)
  options: --db PATH  --log PATH  --no-ai  --max-ai-calls N

Every decision is appended to the decision log (decision_log.py) with the run's ID.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

import decision_log
import load
from decider import EXPECTED_STATUS, execute
from matcher import InvoiceState, match_invoices
from reviewer import OpenRouterReviewer, load_env_file

ROOT = Path(__file__).resolve().parent


class GraphState(TypedDict, total=False):
    db_path: str
    today: str
    run_id: str
    only: list[str]                         # run just these, whatever their status
    invoices: dict[str, InvoiceState]       # written by match, keyed by invoice_id
    decisions: dict[str, dict[str, Any]]    # written by decide, keyed by invoice_id


def build_graph(reviewer=None, log=print, on_decision=None):
    def match_node(state: GraphState) -> GraphState:
        return {"invoices": match_invoices(state["db_path"], reviewer, state.get("only"), log=log)}

    async def decide_node(state: GraphState) -> GraphState:
        today = date.fromisoformat(state["today"])
        return {"decisions": await execute(state["invoices"], state["db_path"], today, log=log,
                                           run_id=state["run_id"], on_decision=on_decision)}

    g = StateGraph(GraphState)
    g.add_node("match", match_node)
    g.add_node("decide", decide_node)
    g.add_edge(START, "match")
    g.add_edge("match", "decide")
    g.add_edge("decide", END)
    return g.compile()


async def run(db_path: Path | str, reviewer=None, today: date | None = None, log=print,
              only: list[str] | None = None, log_path: Path | str | None = None,
              run_id: str | None = None) -> GraphState:
    """Run the graph. With log_path, each decision is appended there as it is made."""
    on_decision = (lambda d: decision_log.append(d, log_path)) if log_path else None
    graph = build_graph(reviewer, log, on_decision)
    return await graph.ainvoke({"db_path": str(Path(db_path).resolve()),
                                "today": (today or date.today()).isoformat(),
                                "run_id": run_id or decision_log.new_run_id(),
                                "only": only or []})


def run_invoice(invoice: dict[str, Any], db_path: Path | str, log_path: Path | str) -> str:
    """Run one invoice through the graph and return the run ID.

    Always leaves a line in the log: if the run breaks before a decision is
    logged, a "failed" line says so.
    """
    run_id = decision_log.new_run_id()
    iid, error = invoice["invoice_id"], "the invoice was not found"
    try:
        asyncio.run(run(db_path, log=lambda _: None, only=[iid], log_path=log_path, run_id=run_id))
    except Exception as e:
        error = type(e).__name__
    if not any(r["run_id"] == run_id for r in decision_log.read(log_path)):
        decision_log.append({
            **{k: invoice.get(k) for k in ("invoice_id", "vendor_id", "vendor_name", "invoice_amount")},
            "action": "failed", "run_id": run_id, "timestamp": decision_log.now(),
            "reason": f"Failed: the run broke before a decision was logged ({error}). "
                      "Check this invoice's status before acting.",
        }, log_path)
    return run_id


def main() -> None:
    p = argparse.ArgumentParser(description="Run the invoice bot.")
    p.add_argument("--db", default=str(ROOT / "payables.db"))
    p.add_argument("--log", default=str(decision_log.DEFAULT_LOG), help="decision log CSV to append to")
    p.add_argument("--invoice", action="append", help="run only this invoice id (repeatable)")
    p.add_argument("--rebuild", action="store_true", help="rebuild the database from the CSVs first")
    p.add_argument("--no-ai", action="store_true", help="skip AI notes on escalations")
    p.add_argument("--max-ai-calls", type=int, default=20)
    args = p.parse_args()

    db_path = Path(args.db)
    if args.rebuild:
        load.build(db_path).close()
    if not db_path.exists():
        sys.exit(f"{db_path} not found. Run with --rebuild, or: python3 load.py")

    reviewer = None
    if not args.no_ai:
        load_env_file(ROOT / ".env")
        reviewer = OpenRouterReviewer.from_env(args.max_ai_calls)
        if reviewer is None:
            print("OPENROUTER_API_KEY not set: escalations get no AI note.")
        else:
            reviewer.preflight()

    run_id = decision_log.new_run_id()
    state = asyncio.run(run(db_path, reviewer, only=args.invoice, log_path=args.log, run_id=run_id))
    decisions = state.get("decisions", {})
    rows = len(decisions)

    counts: dict[str, int] = {}
    for d in decisions.values():
        counts[d["action"]] = counts.get(d["action"], 0) + 1
    rejected = [d["invoice_id"] for d in decisions.values() if d["server_outcome"] != EXPECTED_STATUS[d["action"]]]
    print(f"\n{rows} invoices decided: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if reviewer is not None:
        print(f"AI notes: {reviewer.calls_made} completed, {reviewer.requests_sent} requests sent")
    if rejected:
        print(f"Payment server did not accept: {', '.join(rejected)}")
    print(f"Run {run_id}: {rows} lines added to {args.log}")


if __name__ == "__main__":
    main()
