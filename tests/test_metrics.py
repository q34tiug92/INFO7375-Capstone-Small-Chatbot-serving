"""CloudWatch EMF counters and dimensions. No AWS or model connections."""
import asyncio
import json
import time

import pytest

import main


def read_emf(capsys):
    reports = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    doc, = [r for r in reports if "_aws" in r]
    spec, = doc["_aws"]["CloudWatchMetrics"]
    assert spec["Namespace"] == main.METRIC_NAMESPACE
    assert spec["Dimensions"] == [["Service"]]
    assert doc["Service"] == "gateway"
    assert all(m["Unit"] == main.UNITS[m["Name"]] for m in spec["Metrics"])
    values = {name: doc[name] for name in (m["Name"] for m in spec["Metrics"])}
    assert doc.keys() == set(values) | {"Service", "_aws"}
    return values


@pytest.mark.parametrize("status,stream,extra,counters", [
    (200, False, {"committed": True}, {"CompletedRequests"}),
    (200, False, {}, set()),  # Blocked JSON response.
    (200, True, {"committed": True}, {"CompletedRequests"}),
    (499, True, {"committed": True}, {"CancelledRequests"}),
    (400, True, {}, {"StreamErrors"}),
    (503, True, {"failure_metric": "StoreErrors"}, {"StoreErrors", "StreamErrors"}),
    (503, False, {"failure_metric": "UpstreamErrors"}, {"UpstreamErrors"}),
    (503, True, {}, {"AdmissionErrors", "StreamErrors"}),
])
def test_response_metrics(monkeypatch, capsys, status, stream, extra, counters):
    monkeypatch.setattr(main, "EMIT_METRICS", True)
    visible = stream and status == 200
    stats = dict(start=time.time() - 1, ttft_ms=20, first_safe_delta_ms=120 if visible else None,
                 input_tokens=48, output_tokens=15, thinking_tokens=None, usage_source="usage",
                 user_id="user:fixture", request_id="request", stream=stream)
    main.finish_metrics({**stats, **extra}, status)
    values = read_emf(capsys)
    assert values["TTFTms"] == 20
    assert ("FirstSafeDeltaMs" in values) == visible
    measurements = {"TotalMs", "InputTokens", "OutputTokens", "TTFTms",
                    "OutputTokensPerSecond", "FirstSafeDeltaMs"}
    assert {k: v for k, v in values.items() if k not in measurements} == dict.fromkeys(counters, 1)


@pytest.mark.parametrize("reason,metric", [
    ("quota", "QuotaRejections"), ("user_busy", "UserBusyRejections"),
    ("capacity", "CapacityRejections"),
])
def test_rejection_metrics(monkeypatch, capsys, reason, metric):
    monkeypatch.setattr(main, "EMIT_METRICS", True)
    response = asyncio.run(main.rejected(None, main.Rejected(reason, "input" if reason == "quota" else "", 1)))
    assert response.status_code == 429
    assert read_emf(capsys) == {metric: 1}
