import asyncio
import re
import sqlite3
from datetime import date

import pytest

import decider
import decision_log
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


def test_graph_decides_all_120_with_one_call_each(db_path):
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



def test_batch_run_appends_to_the_log_and_never_overwrites(db_path, tmp_path):
    log = tmp_path / "log.csv"
    quiet = dict(today=TODAY, log=lambda _: None, log_path=log)
    asyncio.run(graph.run(db_path, run_id="RUN-1", **quiet))
    first = log.read_bytes()
    rows = decision_log.read(log)
    assert len(rows) == 120 and {r["run_id"] for r in rows} == {"RUN-1"}
    assert all(r["evidence"] and r["vendor_name"] and r["timestamp"] for r in rows)
    r1014 = next(r for r in rows if r["invoice_id"] == "INV-1014")
    assert r1014["action"] == "hold" and "lookalike_vendor" in r1014["mismatches"]
    assert not re.search(r"\d{9,}", " ".join(r["reason"] + r["evidence"] for r in rows))  # no full bank numbers

    asyncio.run(graph.run(db_path, run_id="RUN-2", **quiet))   # nothing open
    assert log.read_bytes() == first


def test_running_one_invoice_twice_logs_twice_but_schedules_once(db_path, tmp_path):
    log, inv = tmp_path / "log.csv", {"invoice_id": "INV-1001"}
    ids = [graph.run_invoice(inv, db_path, log) for _ in range(2)]
    one, two = decision_log.read(log)
    assert ids == [one["run_id"], two["run_id"]] and ids[0] != ids[1]
    assert "Scheduled for" in one["reason"] and "Already scheduled" in two["reason"]
    with sqlite3.connect(db_path) as conn:
        assert [a for (a,) in conn.execute("SELECT action FROM actions ORDER BY action_id")] == ["scheduled", "refused"]


def test_rerun_cannot_pay_a_held_invoice(db_path, tmp_path):
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE invoices SET payment_status = 'on_hold' WHERE invoice_id = 'INV-1001'")
    graph.run_invoice({"invoice_id": "INV-1001"}, db_path, tmp_path / "log.csv")
    [row] = decision_log.read(tmp_path / "log.csv")
    assert row["payment_status"] == "on_hold" and "payment server refused" in row["reason"]


def test_a_broken_run_still_leaves_a_line(db_path, tmp_path, monkeypatch):
    async def boom(*a, **k):
        raise ConnectionError("server died")
    monkeypatch.setattr(graph, "execute", boom)
    run_id = graph.run_invoice({"invoice_id": "INV-1001", "invoice_amount": 1.0}, db_path, tmp_path / "log.csv")
    [row] = decision_log.read(tmp_path / "log.csv")
    assert (row["run_id"], row["action"]) == (run_id, "failed") and "ConnectionError" in row["reason"]


def test_crash_midway_keeps_the_lines_already_made(db_path, tmp_path, monkeypatch):
    real, calls = decider._call, []

    async def dies_on_third(session, tool, args):
        calls.append(args)
        if len(calls) == 3:
            raise ConnectionError
        return await real(session, tool, args)
    monkeypatch.setattr(decider, "_call", dies_on_third)
    with pytest.raises(BaseException):
        asyncio.run(graph.run(db_path, today=TODAY, log=lambda _: None, log_path=tmp_path / "log.csv"))
    assert len(decision_log.read(tmp_path / "log.csv")) == 2


def test_add_batch_is_all_or_nothing(db_path, tmp_path):
    lines = load.INVOICES_CSV.read_text(encoding="utf-8-sig").splitlines()
    batch = tmp_path / "batch.csv"
    batch.write_text("\n".join([lines[0], lines[1].replace("INV-1001", "INV-2001"), lines[2]]))  # INV-1002 repeats
    with pytest.raises(sqlite3.IntegrityError):
        load.add_batch(db_path, batch)
    batch.write_text("\n".join([lines[0], lines[1].replace("INV-1001", "INV-2001")]))
    load.add_batch(db_path, batch).close()
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone() == (121,)


def test_second_run_finds_nothing_open(db_path):
    run_graph(db_path)
    assert run_graph(db_path)["decisions"] == {}


def test_decider_has_no_route_but_mcp():
    src = open(decider.__file__).read()
    assert "sqlite3" not in src and "import server" not in src and "httpx" not in src
