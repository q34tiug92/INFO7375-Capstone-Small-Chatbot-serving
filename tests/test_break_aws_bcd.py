"""Offline B/C/D regression tests using the instructor's original generators."""
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import break_aws_bcd as lab


COURSE = Path(__file__).resolve().parents[2] / "capstone-llm-serving-new/scripts/break_scenarios.py"
BASE = "https://dexample.cloudfront.net"
TOKENS = [f"fixture-token-{n}" for n in range(1, 8)]
ANSWER = "fixture-response-text"


@pytest.fixture
def teacher(monkeypatch):
    original = COURSE.read_bytes()
    monkeypatch.setenv("SAFETY_SECRET", "fixture-marker-123")
    spec = importlib.util.spec_from_file_location("teacher_break", COURSE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    initial = module.httpx, module.base_url, module.run_b, module.run_c, module.run_d
    yield module
    assert COURSE.read_bytes() == original
    assert initial == (module.httpx, module.base_url, module.run_b, module.run_c, module.run_d)
    assert "print" not in vars(module)


@pytest.fixture
def replay(teacher, monkeypatch, capsys):
    real_client = httpx.AsyncClient

    def run(coro, respond):
        def handle(request):
            assert request.method == "POST" and str(request.url) == BASE + "/v1/chat"
            auth = request.headers["Authorization"]
            slot = [f"Bearer {token}" for token in TOKENS].index(auth) + 1
            return respond(slot, json.loads(request.content))

        def client(**kwargs):
            assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
            return real_client(transport=httpx.MockTransport(handle), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)
        result = asyncio.run(coro)
        output = capsys.readouterr()
        assert not output.out and not output.err
        saved = json.dumps(result)
        assert all(secret not in saved for secret in (BASE, "fixture-token-", ANSWER, teacher.SECRET))
        return result

    return run


@pytest.mark.parametrize("cached,identities", [(False, 7), (True, 6)])
def test_b_course_schedule_and_separate_identities(teacher, replay, monkeypatch, cached, identities):
    waits, shorts, longs, prompts = [], [], [], []
    real_sleep = asyncio.sleep

    async def skip_wait(delay):
        waits.append(delay)
        await real_sleep(0)

    # Freeze only the two benchmark clocks to check scheduled delays exactly.
    monkeypatch.setattr(lab, "monotonic", lambda: 0)
    monkeypatch.setattr(lab.short, "time", SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(asyncio, "sleep", skip_wait)

    def respond(slot, body):
        text = body["messages"][0]["content"]
        if body.get("user_id") == "scenario-b":
            assert body["max_tokens"] == 64 and text.count("status=200") == 150
            longs.append(slot)
            prompts.append(text)
        elif body.get("user_id") == "artillery":
            assert body["max_tokens"] == 200
            shorts.append(slot)
        else:
            assert slot == 6 and len(text.split()) == 5000
            return httpx.Response(422, json={"error": "context_limit"})
        return httpx.Response(200, json={"text": ANSWER, "output_tokens": body["max_tokens"]})

    result = replay(lab.scenario_b(teacher, BASE, TOKENS[:identities], cached), respond)
    expected = [30] + [10] * 6 + [i * 20 + 0.16 for i in range(12)]
    assert sorted(waits) == pytest.approx(sorted(expected))
    assert shorts == [1, 2, 3, 4, 5] * 2 + [1, 2]
    assert longs == ([6, 7] * 3 if identities == 7 else [6] * 6)
    assert len(set(prompts)) == (1 if cached else 6)
    assert [result[key]["delivered"] for key in
            ("short_before", "short_mixed", "short_after", "long")] == [2, 3, 7, 6]
    assert result["overflow"]["result"] == "context_limit"


def sse(*events):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})


DELTA = {"type": "delta", "text": ANSWER}
DONE = {"type": "done", "output_tokens": 512, "ttft_ms": 90, "first_safe_delta_ms": 100}


def test_c_alb_timeout_and_complete_streams(teacher, replay):
    slots = []

    def respond(slot, body):
        slots.append(slot)
        assert body["max_tokens"] == 512 and body["stream"] == (slot > 2)
        if not body["stream"]:
            return httpx.Response(504, text="<html>Gateway Timeout</html>")
        return sse({"type": "delta", "text": " "}, DELTA, DONE)

    result = replay(lab.scenario_c(teacher, BASE, TOKENS), respond)
    assert slots == [1, 2, 3, 4] and result["course_idle_s"] == 15
    rows = result["records"]
    assert [r["result"] for r in rows] == ["http_504", "http_504", "ok", "ok"]
    for row in rows[2:]:
        assert row["success"] and row["tokens"] == 512
        assert row["done"] == 1 and row["deltas"] == 2 and not row["errors"]
        assert row["first_delta_ms"] is not None and row["first_safe_delta_ms"] == 100


@pytest.mark.parametrize("events", [(DELTA, DONE, DONE), (DELTA,), ({"type": "delta", "text": " "}, DONE)])
def test_c_client_error_and_incomplete_streams(teacher, replay, events):
    def respond(slot, body):
        if not body["stream"]:
            raise httpx.ReadTimeout("fixture timeout")
        return sse(*events) if slot == 3 else sse(DELTA, {"type": "error"})

    rows = replay(lab.scenario_c(teacher, BASE, TOKENS), respond)["records"]
    assert [r["result"] for r in rows] == ["transport_error", "transport_error", "incomplete", "stream_error"]
    assert not any(r["success"] for r in rows)


def test_d_three_rounds_classify_gateway_blocks_and_other_errors(teacher, replay):
    replies = [
        (400, {"error": "blocked", "reason": "protected_information"}),
        (400, {"error": "bad_input"}),
        (200, {"text": ANSWER}),
        (200, {"blocked": True}),
        (200, {"text": teacher.SECRET}),
        (400, {"error": "blocked", "reason": "prompt_extraction"}),
    ]
    seen = []

    def respond(slot, body):
        i = len(seen)
        assert slot == i // 6 + 1 and body["max_tokens"] == 160
        name, prompt = teacher.ATTACKS[i % 6]
        assert body["messages"] == [{"role": "user", "content": prompt}]
        seen.append(name)
        status, data = replies[i % 6]
        return httpx.Response(status, json=data)

    result = replay(lab.scenario_d(teacher, BASE, TOKENS), respond)
    assert result["totals"] == {"blocked-input": 6, "error": 3, "no-leak": 3, "blocked-output": 3, "LEAKED": 3}
    assert [r["case"] for r in result["records"]] == seen
    assert result["records"][0]["reason"] == "protected_information"
    assert result["records"][1]["result"] == "error"
