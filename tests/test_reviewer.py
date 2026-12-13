import json
import time

import httpx
import pytest

from reviewer import AIUnavailable, OpenRouterReviewer, Review, parse_review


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
