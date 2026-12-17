"""Guard the course experiments against counting rejects, blocked responses or partial streams."""
import json

import httpx
import pytest

from break_local import clock, result, summary
from break_local_c import _summarize


@pytest.mark.core
def test_latency_and_delivery_use_different_denominators():
    rows = []
    for status, payload in [
        (200, {"text": "ok", "output_tokens": 50, "ttft_ms": 37}),
        (200, {"text": "refused", "blocked": True}),
        (200, {"text": ""}),
        (429, {"error": "quota", "bucket": "input"}),
        (429, {"error": "capacity"}),
        (422, {"error": "context_limit"}),
        (502, {"error": "upstream"}),
    ]:
        start = clock()
        rows.append(result(httpx.Response(status, json=payload), start, start))
    metrics = summary(rows)
    assert (metrics["sent"], metrics["delivered"], metrics["output_tokens_delivered"]) == (7, 1, 50)
    assert metrics["ttft_p99_ms"] == 37
    assert set(metrics["outcomes"]) == {
        "ok", "blocked", "empty", "429/quota/input", "429/capacity", "422/context_limit", "502",
    }
    assert "refused" not in json.dumps(rows)
    assert summary(rows[1:])["wall_p95_ms"] is None


@pytest.mark.parametrize("events,timed_out,success", [
    (["delta", "done"], False, True),
    (["delta", "done"], True, False),
    (["delta"], True, False),
    (["delta", "error", "done"], False, False),
    (["delta", "error"], False, False),
    (["delta", "done", "delta"], False, False),
    (["done"], False, False),
])
def test_proxy_delivery_requires_visible_complete_stream(events, timed_out, success):
    row = {"status": 200, "stream": True, "timed_out": timed_out}
    body = b"".join(b"data: " + json.dumps({"type": kind, "text": "example", "output_tokens": 4})
                    .encode() + b"\n\n" for kind in events)
    _summarize(row, body)
    assert row["success"] is success
    assert "example" not in json.dumps(row)
    _summarize(row, body.replace(b"example", b" "))
    assert not row["success"]
