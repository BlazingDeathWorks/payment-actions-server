#!/usr/bin/env python3
"""The invoice bot: a two-node LangGraph graph.

  match  (matcher.py)  read-only; writes per-invoice state keyed by invoice_id
  decide (decider.py)  reads that state; one MCP call per invoice: pay, hold or escalate

Rules live in rules.md. Usage:

  python3 graph.py --rebuild          # reload the CSVs, then decide every invoice
  python3 graph.py                    # decide the invoices that are still open
  options: --db PATH  --log PATH  --no-ai  --max-ai-calls N
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from datetime import date
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

import load
from decider import execute
from matcher import InvoiceState, match_invoices
from reviewer import OpenRouterReviewer, load_env_file

ROOT = Path(__file__).resolve().parent
DEFAULT_LOG = ROOT / "logs" / "decision_log_nov2026.csv"
LOG_COLUMNS = ("invoice_id", "vendor_id", "invoice_amount", "action", "mismatches", "reason", "timestamp")


class GraphState(TypedDict, total=False):
    db_path: str
    today: str
    invoices: dict[str, InvoiceState]       # written by match, keyed by invoice_id
    decisions: dict[str, dict[str, Any]]    # written by decide, keyed by invoice_id


def build_graph(reviewer=None, log=print):
    def match_node(state: GraphState) -> GraphState:
        return {"invoices": match_invoices(state["db_path"], reviewer, log=log)}

    async def decide_node(state: GraphState) -> GraphState:
        today = date.fromisoformat(state["today"])
        return {"decisions": await execute(state["invoices"], state["db_path"], today, log=log)}

    g = StateGraph(GraphState)
    g.add_node("match", match_node)
    g.add_node("decide", decide_node)
    g.add_edge(START, "match")
    g.add_edge("match", "decide")
    g.add_edge("decide", END)
    return g.compile()


async def run(db_path: Path | str, reviewer=None, today: date | None = None, log=print) -> GraphState:
    graph = build_graph(reviewer, log)
    return await graph.ainvoke({"db_path": str(Path(db_path).resolve()),
                                "today": (today or date.today()).isoformat()})


def write_log(decisions: dict[str, dict[str, Any]], path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_COLUMNS)
        w.writeheader()
        for iid in sorted(decisions):
            d = decisions[iid]
            amount = d["invoice_amount"]
            w.writerow({
                "invoice_id": iid,
                "vendor_id": d["vendor_id"],
                "invoice_amount": "" if amount is None else f"{amount:.2f}",
                "action": d["action"],
                "mismatches": ";".join(d["mismatches"]),
                "reason": d["reason"],
                "timestamp": d["timestamp"],
            })
    return len(decisions)


def main() -> None:
    p = argparse.ArgumentParser(description="Run the invoice bot.")
    p.add_argument("--db", default=str(ROOT / "payables.db"))
    p.add_argument("--log", default=str(DEFAULT_LOG), help="decision log CSV to write")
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

    state = asyncio.run(run(db_path, reviewer))
    decisions = state.get("decisions", {})
    rows = write_log(decisions, Path(args.log))

    counts: dict[str, int] = {}
    for d in decisions.values():
        counts[d["action"]] = counts.get(d["action"], 0) + 1
    rejected = [d["invoice_id"] for d in decisions.values() if "did not accept" in d["reason"]]
    print(f"\n{rows} invoices decided: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if reviewer is not None:
        print(f"AI notes: {reviewer.calls_made} completed, {reviewer.requests_sent} requests sent")
    if rejected:
        print(f"Payment server did not accept: {', '.join(rejected)}")
    print(f"Decision log: {args.log} ({rows} rows)")


if __name__ == "__main__":
    main()
