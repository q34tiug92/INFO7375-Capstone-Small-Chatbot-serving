"""Exercise the course schedules and sanitized break results entirely offline."""
import asyncio
import csv
import json
from types import SimpleNamespace

import httpx
import pytest

import break_aws_load as lab


BASE = "https://dexample.cloudfront.net"
TOKENS = [f"fixture-token-{i}" for i in range(6)]


@pytest.fixture
def replay(monkeypatch):
    delays = []

    async def schedule(delay):
        delays.append(delay)

    # Observe the requested offsets without sleeping or changing the event loop clock.
    monkeypatch.setattr(lab, "asyncio", SimpleNamespace(sleep=schedule, gather=asyncio.gather))
    monkeypatch.setattr(lab, "time", SimpleNamespace(monotonic=lambda: 100))

    async def send(handler, phase="low", base=BASE, tokens=TOKENS, **kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False,
                                     follow_redirects=True) as client:
            rows = await lab.load(client, base, tokens, phase, origin=100, **kwargs)
        return rows, delays

    return send


@pytest.mark.parametrize("phase,count,spacing", [("low", 12, 20), ("high", 30, 2)])
def test_course_yaml_schedule_and_csv_rotation(replay, phase, count, spacing):
    with (lab.COURSE / "prompts.csv").open(encoding="utf-8-sig", newline="") as f:
        items = [row["prompt"] for row in csv.DictReader(f)]
    assert len(items) == 10
    calls = []

    def handle(request):
        i = len(calls)
        assert str(request.url) == BASE + "/v1/chat" and request.method == "POST"
        assert request.extensions["timeout"]["read"] == 180
        assert request.headers["Authorization"] == "Bearer " + TOKENS[i % 5]
        assert json.loads(request.content) == {
            "messages": [{"role": "user", "content": items[i % len(items)]}],
            "stream": False, "max_tokens": 200, "user_id": "artillery",
        }
        calls.append(i)
        return httpx.Response(200, json={"text": "private response", "output_tokens": 200})

    rows, delays = asyncio.run(replay(handle, phase, offset=3))
    assert len(calls) == count
    assert delays == [3 + i * spacing for i in range(count)]
    assert [row["slot"] for row in rows] == [i % 5 + 1 for i in range(count)]
    assert lab.summary(rows)["delivered"] == count
    serialized = json.dumps(rows)
    assert all(value not in serialized for value in [*items, *TOKENS, "private response", BASE])


def test_summary_separates_rejections_from_delivered_timings():
    def success(wall, ttft):
        response = httpx.Response(200, json={
            "text": "answer", "output_tokens": 200, "input_tokens": 15, "thinking_tokens": 12,
            "ttft_ms": ttft, "tokens_per_second": 10, "conversation_id": "private",
        })
        return lab.record(response, 1, wall, 2)

    rows = [success(4, 200), success(2, 100)]
    assert rows[0] == {
        "sent": 1, "wall": 4, "slot": 2, "status": 200, "result": "ok", "tokens": 200,
        "input_tokens": 15, "thinking_tokens": 12, "ttft_ms": 200, "tps": 10, "retry_after": None,
    }
    quota = httpx.Response(429, json={"error": "quota", "bucket": "input"},
                           headers={"Retry-After": "15"})
    rows.append(lab.record(quota, 3, 0.075, 3))
    assert rows[-1]["retry_after"] == 15 and rows[-1]["bucket"] == "input"
    rows.append(lab.record(httpx.Response(504, text="<html>private</html>"), 4, 15, 4))
    assert lab.summary(rows) == {
        "sent": 4, "delivered": 2, "outcomes": {"ok": 2, "quota": 1, "http_504": 1},
        "wall_p50_ms": 2000, "wall_p95_ms": 4000, "ttft_p50_ms": 100, "ttft_p99_ms": 200,
        "tps_p50": 10, "rejection_p95_ms": 75, "output_tokens_delivered": 400,
    }
    assert "private" not in json.dumps(rows)


@pytest.mark.parametrize("status,payload,expected", [
    (502, {"error": "upstream", "detail": "inference returned no answer"}, "no_answer"),
    (502, {"error": "upstream", "detail": "private"}, "http_502"),
    (200, {"text": "  ", "ttft_ms": "private", "output_tokens": 200}, "incomplete"),
    (200, {"text": "private", "blocked": True}, "blocked"),
    (400, {"error": "blocked"}, "blocked"),
    (422, {"error": "context_limit"}, "context_limit"),
    (429, {"error": "user_busy"}, "user_busy"),
    (429, {"error": "capacity"}, "capacity"),
])
def test_classify_non_deliveries_including_thinking_exhaustion(status, payload, expected):
    row = lab.record(httpx.Response(status, json=payload), 0, 10, 1)
    assert row["result"] == expected and "private" not in json.dumps(row)
    stats = lab.summary([row])
    assert stats["delivered"] == stats["output_tokens_delivered"] == 0
    assert stats["wall_p95_ms"] is None and stats["ttft_p99_ms"] is None


def test_no_redirect_or_retry_and_transport_errors_redacted(replay):
    calls = []

    def handle(request):
        assert str(request.url) == BASE + "/v1/chat"
        calls.append(request.url)
        if len(calls) == 1:
            return httpx.Response(307, headers={"Location": "https://other.invalid"})
        if len(calls) == 2:
            raise httpx.ReadTimeout("private")
        raise httpx.ConnectError("private")

    rows, delays = asyncio.run(replay(handle, count=3, interval=1.5))
    assert len(calls) == 3 and delays == [0, 1.5, 3]
    assert [r["result"] for r in rows] == ["http_307", "timeout", "transport_error"]
    assert "private" not in json.dumps(rows)


@pytest.mark.parametrize("base,tokens", [
    ("http://dexample.cloudfront.net", TOKENS),
    (BASE + ".other.invalid", TOKENS),
    (BASE + "@other.invalid", TOKENS),
    (BASE + "/extra", TOKENS),
    (BASE, TOKENS[:4]),
    (BASE, [TOKENS[0]] * 5),
])
def test_invalid_target_or_identities_rejected_before_sending(replay, base, tokens):
    with pytest.raises(ValueError):
        asyncio.run(replay(lambda request: pytest.fail("Unexpected request"), base=base, tokens=tokens))
