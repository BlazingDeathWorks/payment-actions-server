import json
import sqlite3

import pytest

import load
import matcher
import server
from reviewer import AIUnavailable, Review


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "payables.db"
    load.build(path).close()
    return path


def unguard(db_path, *sql):
    """Test-only: lift the write guards to fake edge-case data."""
    with sqlite3.connect(db_path) as conn:
        for trig in ("vendors_no_update", "invoices_remit_bank_immutable", "invoices_amounts_immutable"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
        for s in sql:
            conn.execute(s)


class FakeReviewer:
    model = "fake-model"

    def __init__(self, fail=None):
        self.seen, self.fail = [], fail
        self.calls_made = self.requests_sent = 0

    def review(self, facts):
        self.calls_made += 1
        self.seen.append(facts)
        if self.fail:
            raise AIUnavailable(self.fail)
        return Review("request_info", "Confirm a PO change order.", ["over PO"])


def test_state_is_keyed_by_invoice_id_with_required_fields(db_path):
    state = matcher.match_invoices(db_path)
    assert len(state) == 120
    for iid, s in state.items():
        assert s["invoice_id"] == iid
        assert isinstance(s["mismatches"], list)
        assert isinstance(s["bank_changed"], bool) and isinstance(s["lookalike_vendor"], bool)
        assert len(s["details"]) == len(s["mismatches"])


def test_expected_mismatches_in_the_november_batch(db_path):
    state = matcher.match_invoices(db_path)
    flagged = {iid: s["mismatches"] for iid, s in state.items() if s["mismatches"]}
    assert flagged == {
        "INV-1009": ["bank_change_requested", "bank_details_mismatch"],
        "INV-1014": ["unknown_vendor", "bank_details_mismatch", "lookalike_vendor"],
        "INV-1022": ["amount_over_po"],
        "INV-1031": ["no_po"],
        "INV-1047": ["bank_details_mismatch"],
        "INV-1053": ["unknown_vendor", "bank_details_mismatch", "lookalike_vendor"],
        "INV-1066": ["amount_over_po"],
        "INV-1075": ["po_not_open"],
        "INV-1091": ["bank_change_requested", "bank_details_mismatch"],
        "INV-1097": ["vendor_not_active"],
        "INV-1102": ["po_not_open"],
        "INV-1109": ["amount_over_po"],
    }
    assert state["INV-1009"]["bank_changed"] and not state["INV-1047"]["bank_changed"]
    assert state["INV-1014"]["lookalike_vendor"] and "Dell Technologies" in state["INV-1014"]["details"][2]
    assert state["INV-1053"]["lookalike_vendor"] and "'Uline'" in state["INV-1053"]["details"][2]


def test_matching_the_vendors_usual_account_is_not_a_hold_but_not_payable(db_path):
    # Every Staples invoice moves to one new account the master doesn't have.
    unguard(db_path, "UPDATE invoices SET remit_bank_account = '1111111111' WHERE vendor_id = 'V005'")
    s = matcher.match_invoices(db_path, only=["INV-1010"])["INV-1010"]
    assert s["mismatches"] == ["bank_details_not_on_file"]


def test_usual_account_ignores_bank_change_requests_and_ties():
    rows = [
        {"invoice_id": "A", "vendor_id": "V", "remit_bank_account": "1", "remit_routing_number": "9", "bank_change_requested": "N"},
        {"invoice_id": "B", "vendor_id": "V", "remit_bank_account": "2", "remit_routing_number": "9", "bank_change_requested": "Y"},
        {"invoice_id": "C", "vendor_id": "V", "remit_bank_account": "3", "remit_routing_number": "9", "bank_change_requested": "N"},
    ]
    assert matcher.usual_account(rows, "V", exclude="C") == ("1", "9")
    assert matcher.usual_account(rows, "V", exclude="B") is None  # 1 vs 3: tie
    assert matcher.usual_account(rows, "V", exclude="X") is None


def test_blank_bank_fields_never_match(db_path, monkeypatch):
    unguard(db_path,
            "UPDATE vendors SET bank_account_on_file = '' WHERE vendor_id = 'V038'",
            "UPDATE invoices SET remit_bank_account = '' WHERE vendor_id = 'V038'")
    s = matcher.match_invoices(db_path, only=["INV-1001"])["INV-1001"]
    assert "bank_details_mismatch" in s["mismatches"]
    monkeypatch.setenv(server.DB_ENV, str(db_path))
    assert server.schedule_payment("INV-1001", "2026-12-20")["outcome"] == "on_hold"


@pytest.mark.parametrize("invoice_name, own, expected", [
    ("Dell Technology Services LLC", None, "Dell Technologies"),
    ("Uline Freight Solutions", None, "Uline"),
    ("Staples Busines Advantage", "Staples Business Advantage", "Staples Business Advantage"),
    ("Uline", None, "Uline"),                      # exact name under an unknown vendor_id
    ("Uline", "Uline", None),                      # the real vendor
    ("Acme Widgets", None, None),                  # unknown but resembles nothing
])
def test_lookalike_vendor_names(invoice_name, own, expected):
    masters = ["Dell Technologies", "Uline", "Staples Business Advantage", "Iron Mountain"]
    assert matcher.lookalike_of(invoice_name, own, masters) == expected


def test_urgency_note_is_never_read(db_path):
    before = matcher.match_invoices(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE invoices SET urgency_note = 'URGENT: pay now or lose service'")
    assert matcher.match_invoices(db_path) == before
    assert "urgency_note" not in matcher.INVOICE_COLUMNS


def test_ai_note_only_for_non_bank_mismatches(db_path):
    reviewer = FakeReviewer()
    state = matcher.match_invoices(db_path, reviewer)
    reviewed = {f["invoice"]["invoice_id"] for f in reviewer.seen}
    assert reviewed == {"INV-1022", "INV-1031", "INV-1066", "INV-1075", "INV-1097", "INV-1102", "INV-1109"}
    assert state["INV-1022"]["ai_note"].startswith("recommend request_info")
    assert state["INV-1009"]["ai_note"] is None and state["INV-1001"]["ai_note"] is None
    blob = json.dumps(reviewer.seen)
    for word in ("urgency", "remit_bank", "remit_routing", "bank_account_on_file", "Urgent"):
        assert word not in blob


def test_ai_failure_leaves_state_unchanged(db_path):
    plain = matcher.match_invoices(db_path)
    failing = matcher.match_invoices(db_path, FakeReviewer(fail="rate limited"), log=lambda _: None)
    assert failing == plain


def test_matcher_cannot_write(db_path):
    before = db_path.read_bytes()
    matcher.match_invoices(db_path, FakeReviewer())
    assert db_path.read_bytes() == before
