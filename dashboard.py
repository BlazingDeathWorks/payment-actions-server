"""Review dashboard: one row per decision, plus a control to run any invoice.

    uv run streamlit run dashboard.py

Everything shown comes from the decision log. The run control sends one
invoice through the two-agent graph (graph.py), whose deciding agent makes one
call to the payment actions server. This page never writes to the database.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pandas as pd
import streamlit as st

import decision_log
from graph import run_invoice

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("PAYABLES_DB", ROOT / "payables.db"))
LOG_PATH = Path(os.environ.get("DECISION_LOG", decision_log.DEFAULT_LOG))

COLUMN_CONFIG = {
    "Invoice": st.column_config.TextColumn(width=80),
    "Supplier": st.column_config.TextColumn(width=130),
    "Amount": st.column_config.NumberColumn(format="%,.2f", width=90),
    "Decision": st.column_config.TextColumn(width=75),
    "Reason": st.column_config.TextColumn(width=500),
    "Evidence": st.column_config.TextColumn(width=280),
    "Time (UTC)": st.column_config.TextColumn(width=150),
    "Run ID": st.column_config.TextColumn(width=230),
}


def load_invoices() -> dict[str, dict]:
    conn = sqlite3.connect(f"file:{DB_PATH.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT invoice_id, vendor_id, vendor_name, invoice_amount, payment_status "
                            "FROM invoices ORDER BY invoice_id").fetchall()
    finally:
        conn.close()
    return {r["invoice_id"]: dict(r) for r in rows}


def display_row(line: dict[str, str]) -> dict:
    """One log line as a reviewer sees it. Pay means it is scheduled; everything else is Hold."""
    action = line["action"]
    reason = line["reason"].split(": ", 1)[-1]
    if action == "pay" and line["payment_status"] == "scheduled":
        decision = "Pay"
    elif action == "failed":
        decision = "Failed"
    else:
        decision = "Hold"
        if action == "pay":
            reason = f"Not paid. {reason}"
        elif action == "escalate":
            reason = f"Needs approval: {reason}"
    return {
        "Invoice": line["invoice_id"],
        "Supplier": line["vendor_name"],
        "Amount": float(line["invoice_amount"]) if line["invoice_amount"] else None,
        "Decision": decision,
        "Reason": reason,
        "Evidence": line["evidence"],
        "Time (UTC)": line["timestamp"],
        "Run ID": line["run_id"],
    }


def show(lines: list[dict[str, str]], **kwargs) -> None:
    st.dataframe(pd.DataFrame([display_row(x) for x in lines]), hide_index=True,
                 row_height=112, column_config=COLUMN_CONFIG, **kwargs)


st.set_page_config(page_title="Invoice decisions", layout="wide")
st.title("Invoice decisions")

if not DB_PATH.exists():
    st.error(f"{DB_PATH} not found. Build it with: uv run python load.py")
    st.stop()

# --- run control ------------------------------------------------------------------
st.subheader("Run an invoice")
invoices = load_invoices()
pick, button = st.columns([4, 1], vertical_alignment="bottom")
chosen = pick.selectbox(
    "Invoice", list(invoices), index=None, placeholder="Choose or type an invoice number",
    format_func=lambda i: f"{i}, {invoices[i]['vendor_name']}, {invoices[i]['invoice_amount']:,.2f} "
                          f"({invoices[i]['payment_status'].replace('_', ' ')})")
if button.button("Run invoice", type="primary", disabled=chosen is None, width="stretch"):
    with st.spinner(f"Running {chosen}"):
        st.session_state["last_run"] = run_invoice(invoices[chosen], DB_PATH, LOG_PATH)
    st.rerun()   # refresh the statuses in the list
st.caption("Running an invoice acts on the payment server: it can schedule, hold or send it for approval. "
           "An invoice that is already scheduled won't be scheduled again.")

# Read back from disk, so what shows here is what was really written.
log = decision_log.read(LOG_PATH)
if run_id := st.session_state.get("last_run"):
    written = [x for x in log if x["run_id"] == run_id]
    if written:
        st.markdown(f"**Line just added to the log** by `{run_id}`")
        show(written, key="last_line")
    else:
        st.error(f"Run {run_id} has no line in the log.")

# --- decisions ----------------------------------------------------------------------
st.subheader("Decisions")
find, only, latest = st.columns([3, 2, 2], vertical_alignment="bottom")
text = find.text_input("Find an invoice or supplier").strip().lower()
decision = only.selectbox("Decision", ["All", "Pay", "Hold", "Failed"])
latest_only = latest.checkbox("Latest decision per invoice only")

lines = list(reversed(log))   # newest first
if latest_only:
    newest: dict[str, dict] = {}
    for x in lines:
        newest.setdefault(x["invoice_id"], x)
    lines = list(newest.values())
lines = [x for x in lines
         if text in f"{x['invoice_id']} {x['vendor_name']}".lower()
         and decision in ("All", display_row(x)["Decision"])]
st.caption(f"{len(lines)} of {len(log)} decisions, newest first")
if lines:
    show(lines, height=640, key="decisions")
else:
    st.info("No decisions match.")
