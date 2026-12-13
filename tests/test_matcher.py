import json
import sqlite3
from datetime import date

import anyio
import httpx
import pytest

import load
import matcher
import server
from reviewer import AIUnavailable, OpenRouterReviewer, Review, parse_review

TODAY = date(2026, 12, 12)
HELD = {"INV-1009", "INV-1014", "INV-1047", "INV-1053", "INV-1091"}
NEEDS_REVIEW = {"INV-1022", "INV-1031", "INV-1066", "INV-1075", "INV-1097", "INV-1102", "INV-1109"}


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "payables.db"
    load.build(path).close()
    return path


class FakeReviewer:
    model = "fake-model"

    def __init__(self, fail=None, retryable=False):
        self.calls_made = 0
        self.seen = []
        self.fail, self.retryable = fail, retryable

    def review(self, facts):
        self.calls_made += 1
        self.seen.append(facts)
        if self.fail:
            raise AIUnavailable(self.fail, self.retryable)
        return Review("request_info", "Amount differs from PO; confirm a change order.", ["over PO"])


def run(db_path, reviewer, **kw):
    return anyio.run(lambda: matcher.run(db_path, reviewer, today=TODAY, log=lambda _: None, **kw))


def by_outcome(results):
    out = {}
    for e in results:
        out.setdefault(e["outcome"], set()).add(e["invoice_id"])
    return out


# --- end to end over MCP ------------------------------------------------------

def test_ai_is_called_only_for_invoices_rules_cannot_settle(db_path):
    reviewer = FakeReviewer()
    results = run(db_path, reviewer)
    groups = by_outcome(results)

    assert groups["on_hold"] == HELD
    assert groups["pending_approval"] == NEEDS_REVIEW
    assert len(groups["scheduled"]) == 120 - len(HELD) - len(NEEDS_REVIEW)
    assert reviewer.calls_made == len(NEEDS_REVIEW)
    assert {f["invoice"]["invoice_id"] for f in reviewer.seen} == NEEDS_REVIEW


def test_ai_note_is_logged_as_the_approval_reason(db_path):
    run(db_path, FakeReviewer(), only=["INV-1022"])
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT action, reason FROM actions WHERE invoice_id = 'INV-1022' ORDER BY action_id"
        ).fetchall()
    assert [a for a, _ in rows] == ["refused", "pending_approval"]
    reason = rows[1][1]
    assert "invoice_amount_within_po" in reason
    assert "AI review (fake-model): recommend request_info" in reason


def test_model_never_sees_bank_numbers_or_urgency_notes(db_path):
    reviewer = FakeReviewer()
    run(db_path, reviewer)
    blob = json.dumps(reviewer.seen)
    for word in ("urgency", "remit_", "bank_account", "routing", "Urgent"):
        assert word not in blob


def test_ai_permanently_unavailable_still_sends_to_approval(db_path):
    results = run(db_path, FakeReviewer(fail="OpenRouter daily rate limit reached"), only=["INV-1022", "INV-1001"])
    groups = by_outcome(results)
    assert groups == {"pending_approval": {"INV-1022"}, "scheduled": {"INV-1001"}}
    reason = next(e for e in results if e["invoice_id"] == "INV-1022")["reason"]
    assert reason.endswith("AI review skipped: OpenRouter daily rate limit reached.")


def test_ai_temporarily_unavailable_defers_until_next_run(db_path):
    busy = FakeReviewer(fail="model temporarily rate-limited upstream", retryable=True)
    results = run(db_path, busy, only=["INV-1022", "INV-1001"])
    assert by_outcome(results) == {"deferred": {"INV-1022"}, "scheduled": {"INV-1001"}}
    with sqlite3.connect(db_path) as conn:
        (status,) = conn.execute("SELECT payment_status FROM invoices WHERE invoice_id = 'INV-1022'").fetchone()
    assert status == "open"

    results = run(db_path, FakeReviewer(), only=["INV-1022", "INV-1001"])  # next run: model is back
    assert by_outcome(results) == {"pending_approval": {"INV-1022"}}


def test_no_reviewer_configured(db_path):
    results = run(db_path, None, only=["INV-1097"])
    assert results[0]["outcome"] == "pending_approval"
    assert "AI review skipped: AI disabled" in results[0]["reason"]


def test_second_run_has_nothing_left_to_do(db_path):
    run(db_path, FakeReviewer())
    reviewer = FakeReviewer()
    assert run(db_path, reviewer) == []
    assert reviewer.calls_made == 0


def test_pay_date_is_due_date_or_today_if_past_due():
    assert matcher.pay_date_for("2026-12-26", TODAY, None) == "2026-12-26"
    assert matcher.pay_date_for("2026-11-30", TODAY, None) == "2026-12-12"
    assert matcher.pay_date_for("2026-11-30", TODAY, "2026-12-15") == "2026-12-15"


# --- perfect bank match --------------------------------------------------------

def test_blank_bank_fields_never_match(db_path, monkeypatch):
    with sqlite3.connect(db_path) as conn:  # test-only: lift the guards to fake blank data
        conn.execute("DROP TRIGGER vendors_no_update")
        conn.execute("DROP TRIGGER invoices_remit_bank_immutable")
        conn.execute("UPDATE vendors SET bank_account_on_file = '' WHERE vendor_id = 'V038'")
        conn.execute("UPDATE invoices SET remit_bank_account = '' WHERE invoice_id = 'INV-1001'")
    monkeypatch.setenv(server.DB_ENV, str(db_path))
    result = server.schedule_payment("INV-1001", "2026-12-20")
    assert result["outcome"] == "on_hold"
    assert [h["code"] for h in result["hold_reasons"]] == ["bank_mismatch"]


# --- OpenRouter client, no network ------------------------------------------------

def make_reviewer(handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenRouterReviewer("test-key", client=client, sleep=lambda s: None, **kw)


def chat_reply(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_reviewer_parses_fenced_json():
    def handler(request):
        body = json.loads(request.content)
        assert body["model"] == "google/gemma-4-31b-it:free"
        return chat_reply('```json\n{"recommendation": "Reject", "summary": "PO was cancelled.", "risk_flags": ["cancelled PO"]}\n```')

    review = make_reviewer(handler).review({"x": 1})
    assert review == Review("reject", "PO was cancelled.", ["cancelled PO"])


def test_reviewer_stops_calling_after_daily_limit():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"code": 429}}, headers={"X-RateLimit-Reset": "99999999999999"})

    reviewer = make_reviewer(handler)
    for _ in range(3):
        with pytest.raises(AIUnavailable, match="daily rate limit") as e:
            reviewer.review({})
        assert not e.value.retryable
    assert len(calls) == 1


def upstream_429():
    return httpx.Response(429, json={"error": {"code": 429, "message": "Provider returned error", "metadata": {
        "provider_name": "Google AI Studio", "limit_source": "upstream_provider_shared_pool"}}})


def test_reviewer_backs_off_on_upstream_throttling():
    responses = [upstream_429(), upstream_429(),
                 chat_reply('{"recommendation": "approve", "summary": "ok"}')]
    waits = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0)))
    reviewer = OpenRouterReviewer("k", client=client, sleep=waits.append)
    assert reviewer.review({}).recommendation == "approve"
    assert [w for w in waits if w >= 10] == [10, 30]
    assert (reviewer.calls_made, reviewer.requests_sent) == (1, 3)


def test_reviewer_pauses_when_upstream_stays_busy():
    calls = []
    reviewer = make_reviewer(lambda r: calls.append(r) or upstream_429())
    with pytest.raises(AIUnavailable, match="upstream") as e:
        reviewer.review({})
    assert e.value.retryable
    with pytest.raises(AIUnavailable, match="upstream"):
        reviewer.review({})
    assert len(calls) == 3 and reviewer.calls_made == 0


def test_reviewer_waits_out_per_minute_limit_once():
    import time
    responses = [
        httpx.Response(429, headers={"X-RateLimit-Reset": str(int((time.time() + 20) * 1000))}),
        chat_reply('{"recommendation": "approve", "summary": "Small overage."}'),
    ]
    waits = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0)))
    reviewer = OpenRouterReviewer("k", client=client, sleep=waits.append)
    assert reviewer.review({}).recommendation == "approve"
    assert (reviewer.calls_made, reviewer.requests_sent) == (1, 2)
    assert any(15 < w <= 21 for w in waits)


def test_reviewer_respects_call_budget():
    reviewer = make_reviewer(lambda r: chat_reply('{"recommendation": "approve", "summary": "ok"}'), max_calls=2)
    reviewer.review({})
    reviewer.review({})
    with pytest.raises(AIUnavailable, match="budget"):
        reviewer.review({})
    assert reviewer.calls_made == 2


def test_reviewer_spaces_calls_for_per_minute_limit():
    waits, now = [], [0.0]
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: chat_reply('{"recommendation": "approve", "summary": "ok"}')))
    reviewer = OpenRouterReviewer("k", client=client, sleep=waits.append, clock=lambda: now[0])
    reviewer.review({})
    now[0] = 1.0
    reviewer.review({})
    assert waits == [pytest.approx(2.1)]


@pytest.mark.parametrize("bad", [
    "not json",
    '{"recommendation": "pay it now", "summary": "urgent"}',
    '{"recommendation": "approve"}',
])
def test_bad_model_output_is_rejected(bad):
    with pytest.raises(AIUnavailable):
        parse_review(bad)
