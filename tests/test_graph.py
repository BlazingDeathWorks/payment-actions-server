import asyncio
import csv
import sqlite3
from datetime import date

import pytest

import decider
import graph
import load
from matcher import InvoiceState

TODAY = date(2026, 12, 12)
HOLD = {"INV-1009", "INV-1014", "INV-1047", "INV-1053", "INV-1091"}
ESCALATE = {"INV-1022", "INV-1031", "INV-1066", "INV-1075", "INV-1097", "INV-1102", "INV-1109"}


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "payables.db"
    load.build(path).close()
    return path


def state(**kw) -> InvoiceState:
    base = dict(invoice_id="INV-X", vendor_id="V1", vendor_name="Acme", invoice_amount=10.0,
                due_date="2026-12-20", mismatches=[], details=[], bank_changed=False,
                lookalike_vendor=False, ai_note=None)
    base.update(kw)
    return InvoiceState(**base)


# --- rules.md, unit by unit ------------------------------------------------------

def test_clean_invoice_is_paid_on_due_date():
    d = decider.decide(state(), TODAY)
    assert (d.action, d.tool, d.arguments["pay_date"]) == ("pay", "schedule_payment", "2026-12-20")


def test_past_due_invoice_is_paid_today():
    assert decider.decide(state(due_date="2026-11-30"), TODAY).arguments["pay_date"] == "2026-12-12"


def test_hold_beats_escalate():
    d = decider.decide(state(mismatches=["amount_over_po", "bank_details_mismatch"],
                             details=["over PO", "bank differs"], lookalike_vendor=False), TODAY)
    assert (d.action, d.arguments["reason_code"]) == ("hold", "bank_mismatch")
    assert d.reason.startswith("Hold: Bank differs; over PO.")
    assert "phone number on file" in d.reason


def test_bank_change_request_holds():
    d = decider.decide(state(mismatches=["bank_change_requested"], details=["asked"], bank_changed=True), TODAY)
    assert (d.action, d.arguments["reason_code"]) == ("hold", "bank_change_requested")


def test_lookalike_escalates():
    d = decider.decide(state(mismatches=["lookalike_vendor"], details=["looks like X"], lookalike_vendor=True), TODAY)
    assert (d.action, d.tool) == ("escalate", "send_to_approval")


@pytest.mark.parametrize("code", ["vendor_not_active", "received_qty_mismatch", "bank_details_not_on_file"])
def test_gaps_escalate(code):
    assert decider.decide(state(mismatches=[code], details=["x"]), TODAY).action == "escalate"


def test_ai_note_goes_to_approver_but_not_decision_log():
    d = decider.decide(state(mismatches=["amount_over_po"], details=["over"], ai_note="recommend reject."), TODAY)
    assert "AI note: recommend reject." in d.arguments["reason"]
    assert "AI note" not in d.reason


# --- the whole graph over MCP -----------------------------------------------------

def run_graph(db_path):
    return asyncio.run(graph.run(db_path, reviewer=None, today=TODAY, log=lambda _: None))


def test_graph_has_two_nodes():
    nodes = set(graph.build_graph().get_graph().nodes) - {"__start__", "__end__"}
    assert nodes == {"match", "decide"}


def test_graph_decides_all_120_with_one_call_each(db_path, tmp_path):
    final = run_graph(db_path)
    decisions = final["decisions"]
    by_action = {}
    for iid, d in decisions.items():
        by_action.setdefault(d["action"], set()).add(iid)

    assert len(decisions) == 120
    assert by_action["hold"] == HOLD
    assert by_action["escalate"] == ESCALATE
    assert len(by_action["pay"]) == 108
    assert all(d["payment_status"] == decider.EXPECTED_STATUS[d["action"]] for d in decisions.values())

    with sqlite3.connect(db_path) as conn:
        per_invoice = dict(conn.execute("SELECT invoice_id, COUNT(*) FROM actions GROUP BY invoice_id"))
    assert len(per_invoice) == 120 and set(per_invoice.values()) == {1}

    log = tmp_path / "log.csv"
    assert graph.write_log(decisions, log) == 120
    rows = list(csv.DictReader(open(log)))
    assert list(rows[0]) == list(graph.LOG_COLUMNS) and len(rows) == 120
    r1014 = next(r for r in rows if r["invoice_id"] == "INV-1014")
    assert r1014["action"] == "hold" and "lookalike_vendor" in r1014["mismatches"]
    for r in rows:  # no bank numbers in the log
        assert "4478230915" not in r["reason"] and "031101279" not in r["reason"]


def test_second_run_finds_nothing_open(db_path):
    run_graph(db_path)
    assert run_graph(db_path)["decisions"] == {}


def test_decider_has_no_route_but_mcp():
    src = open(decider.__file__).read()
    assert "sqlite3" not in src and "import server" not in src and "httpx" not in src
