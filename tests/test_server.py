import json
import sqlite3

import anyio
import pytest

import load
import server

PAY_DATE = "2026-12-20"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "payables.db"
    load.build(path).close()
    monkeypatch.setenv(server.DB_ENV, str(path))
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def invoice(db, invoice_id):
    return db.execute("SELECT * FROM invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()


def actions(db, invoice_id):
    return db.execute(
        "SELECT action, reason, timestamp FROM actions WHERE invoice_id = ? ORDER BY action_id",
        (invoice_id,),
    ).fetchall()


def snapshot(db):
    vendors = db.execute("SELECT * FROM vendors ORDER BY vendor_id").fetchall()
    protected = db.execute(
        "SELECT invoice_id, invoiced_quantity, unit_price, invoice_amount, po_amount, "
        "received_quantity, remit_bank_account, remit_routing_number FROM invoices ORDER BY invoice_id"
    ).fetchall()
    return [tuple(r) for r in vendors], [tuple(r) for r in protected]


# --- the four requested schedule_payment cases ------------------------------

def test_inv_1009_bank_mismatch_and_change_request_goes_on_hold(db):
    result = server.schedule_payment("INV-1009", PAY_DATE)
    print("\nINV-1009", json.dumps(result, indent=2))

    assert result["outcome"] == "on_hold"
    assert {h["code"] for h in result["hold_reasons"]} == {"bank_mismatch", "bank_change_requested"}
    row = invoice(db, "INV-1009")
    assert row["payment_status"] == "on_hold" and row["scheduled_pay_date"] is None
    [log] = actions(db, "INV-1009")
    assert log["action"] == "on_hold"
    assert "bank_mismatch" in log["reason"] and "bank_change_requested" in log["reason"]


def test_inv_1014_unknown_vendor_goes_on_hold(db):
    result = server.schedule_payment("INV-1014", PAY_DATE)
    print("\nINV-1014", json.dumps(result, indent=2))

    assert result["outcome"] == "on_hold"
    assert [h["code"] for h in result["hold_reasons"]] == ["unknown_vendor"]
    assert invoice(db, "INV-1014")["payment_status"] == "on_hold"
    [log] = actions(db, "INV-1014")
    assert log["action"] == "on_hold" and "unknown_vendor" in log["reason"]


def test_inv_1022_amount_over_po_is_refused(db):
    result = server.schedule_payment("INV-1022", PAY_DATE)
    print("\nINV-1022", json.dumps(result, indent=2))

    assert result["outcome"] == "refused"
    assert [f["check"] for f in result["failed_checks"]] == ["invoice_amount_within_po"]
    row = invoice(db, "INV-1022")
    assert row["payment_status"] == "open" and row["scheduled_pay_date"] is None
    [log] = actions(db, "INV-1022")
    assert log["action"] == "refused" and "invoice_amount_within_po" in log["reason"]


def test_inv_1001_passes_all_checks_and_is_scheduled(db):
    result = server.schedule_payment("INV-1001", PAY_DATE)
    print("\nINV-1001", json.dumps(result, indent=2))

    assert result["outcome"] == "scheduled"
    row = invoice(db, "INV-1001")
    assert row["payment_status"] == "scheduled" and row["scheduled_pay_date"] == PAY_DATE
    [log] = actions(db, "INV-1001")
    assert log["action"] == "scheduled" and log["timestamp"]


# --- other behaviour --------------------------------------------------------

def test_server_offers_exactly_three_tools():
    tools = anyio.run(server.mcp.list_tools)
    assert sorted(t.name for t in tools) == ["place_hold", "schedule_payment", "send_to_approval"]
    for t in tools:
        assert "actions log" in t.description


def test_schedule_payment_through_mcp_layer(db):
    anyio.run(server.mcp.call_tool, "schedule_payment", {"invoice_id": "INV-1001", "pay_date": PAY_DATE})
    assert invoice(db, "INV-1001")["payment_status"] == "scheduled"


def test_schedule_refuses_invoice_that_is_not_open(db):
    server.schedule_payment("INV-1001", PAY_DATE)
    result = server.schedule_payment("INV-1001", "2026-12-24")
    assert result["outcome"] == "refused"
    assert result["failed_checks"][0]["check"] == "status_open"
    assert invoice(db, "INV-1001")["scheduled_pay_date"] == PAY_DATE


def test_schedule_refuses_bad_pay_date(db):
    result = server.schedule_payment("INV-1001", "12/20/2026")
    assert result["outcome"] == "refused"
    assert [f["check"] for f in result["failed_checks"]] == ["pay_date_valid"]
    assert invoice(db, "INV-1001")["payment_status"] == "open"


def test_unknown_invoice_is_refused_and_logged(db):
    result = server.schedule_payment("INV-9999", PAY_DATE)
    assert result["outcome"] == "refused"
    assert actions(db, "INV-9999")[0]["action"] == "refused"


def test_place_hold(db):
    result = server.place_hold("INV-1001", "bank_mismatch")
    assert result["outcome"] == "on_hold"
    assert invoice(db, "INV-1001")["payment_status"] == "on_hold"
    assert actions(db, "INV-1001")[0]["reason"] == "place_hold: bank_mismatch"


def test_place_hold_rejects_other_reason_codes(db):
    result = server.place_hold("INV-1022", "amount_over_po")
    assert result["outcome"] == "refused"
    assert invoice(db, "INV-1022")["payment_status"] == "open"
    assert actions(db, "INV-1022")[0]["action"] == "refused"


def test_send_to_approval_for_amount_over_po(db):
    result = server.send_to_approval("INV-1022", "invoice_amount 1404.63 exceeds po_amount 1230.04")
    assert result["outcome"] == "pending_approval"
    assert invoice(db, "INV-1022")["payment_status"] == "pending_approval"
    assert "exceeds po_amount" in actions(db, "INV-1022")[0]["reason"]


def test_send_to_approval_cannot_release_a_hold(db):
    server.schedule_payment("INV-1014", PAY_DATE)
    result = server.send_to_approval("INV-1014", "vendor looks fine to me")
    assert result["outcome"] == "refused"
    assert invoice(db, "INV-1014")["payment_status"] == "on_hold"


def test_every_call_logs_one_row(db):
    server.schedule_payment("INV-1001", PAY_DATE)
    server.schedule_payment("INV-1022", PAY_DATE)
    server.place_hold("INV-1009", "bank_change_requested")
    server.send_to_approval("INV-1022", "over PO")
    server.place_hold("INV-1001", "not_a_code")
    (n,) = db.execute("SELECT COUNT(*) FROM actions").fetchone()
    assert n == 5


def test_no_tool_changes_vendors_amounts_or_remit_bank_fields(db):
    before = snapshot(db)
    for inv in ("INV-1001", "INV-1009", "INV-1014", "INV-1022"):
        server.schedule_payment(inv, PAY_DATE)
        server.place_hold(inv, "bank_mismatch")
        server.send_to_approval(inv, "review")
    assert snapshot(db) == before


def test_database_rejects_protected_writes(db):
    server.schedule_payment("INV-1001", PAY_DATE)  # so actions has a row to protect
    for sql in (
        "UPDATE vendors SET vendor_status = 'active'",
        "UPDATE invoices SET invoice_amount = 1 WHERE invoice_id = 'INV-1022'",
        "UPDATE invoices SET remit_bank_account = '1' WHERE invoice_id = 'INV-1009'",
        "DELETE FROM actions",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql)
