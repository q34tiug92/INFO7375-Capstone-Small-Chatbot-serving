"""End-to-end gateway policies, with model SSE supplied by MockTransport."""
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import httpx
import pytest

import main
from app.budget import thinking_budget
from app.runtime import long_endpoint


@pytest.mark.parametrize("size, enabled, cap, reserve, expected", [
    (16, True, 64, 96, 0), (119, True, 64, 96, 0), (120, True, 64, 96, 16),
    (200, True, 64, 96, 64), (200, False, 64, 96, 0), (200, True, 0, 96, 0),
    (512, True, 64, 96, 64), (200, True, 64, 160, 32), (200, True, 256, 16, 66),
])
def test_total_includes_reasoning_and_template_overhead(size, enabled, cap, reserve, expected):
    assert thinking_budget(size, enabled, cap, reserve) == expected
    if expected:
        assert size - expected - 8 >= reserve


def test_invalid_token_budgets():
    with pytest.raises(ValueError):
        thinking_budget(200, True, -1, 96)
    with pytest.raises(ValueError):
        thinking_budget(200, True, 64, 0)


def test_long_target_must_be_local_and_consistent(monkeypatch):
    primary = "http://127.0.0.1:8080"
    monkeypatch.delenv("LONG_INFERENCE_URL", raising=False)
    assert long_endpoint("local", primary, 0) is None
    with pytest.raises(RuntimeError):
        long_endpoint("local", primary, 1)
    for bad in ("https://example.invalid", primary, "http://127.0.0.1:8081@other"):
        monkeypatch.setenv("LONG_INFERENCE_URL", bad)
        with pytest.raises(RuntimeError):
            long_endpoint("local", primary, 1)
    target = "http://127.0.0.1:8081"
    monkeypatch.setenv("LONG_INFERENCE_URL", target)
    assert long_endpoint("local", primary, 1) == target
    with pytest.raises(RuntimeError):
        long_endpoint("aws", primary, 1)
    with pytest.raises(RuntimeError):
        long_endpoint("local", primary, 0)


def install_model(monkeypatch, *, text="Complete.", reason="stop", total=92, path_log=None):
    previous = main.client._transport
    payloads = []

    async def handle(request):
        if path_log is not None:
            path_log.append((request.url.port, request.url.path))
        body = json.loads(request.content)
        if request.url.path != "/v1/chat/completions":
            if request.url.path == "/apply-template":
                payloads.append(body)
            return await previous.handle_async_request(request)
        payloads.append(body)
        events = [
            {"choices": [{"delta": {"reasoning_content": "HIDDEN_SAMPLE"}}]},
            {"choices": [{"delta": {"content": text}}]},
            {"choices": [{"delta": {}, "finish_reason": reason}]},
            {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": total}},
        ]
        wire = "".join(f"data: {json.dumps(x)}\n\n" for x in events)
        return httpx.Response(200, text=wire + "data: [DONE]\n\n")

    monkeypatch.setattr(main.client, "_transport", httpx.MockTransport(handle))
    return payloads


def send(client, token, **kwargs):
    prompt = kwargs.pop("prompt", "explain the algorithm")
    body = {"messages": [{"role": "user", "content": prompt}], **kwargs}
    return client.post("/v1/chat", headers={"Authorization": "Bearer " + token()}, json=body)


def events(response):
    return [json.loads(s[5:]) for s in response.text.splitlines() if s.startswith("data:")]


@pytest.mark.parametrize("size,limit", [
    pytest.param(16, 0, marks=pytest.mark.core),
    pytest.param(200, 64, marks=pytest.mark.core),
    (512, 64),
])
def test_effective_template_matches_generation_and_output_accounting(client, token, monkeypatch, size, limit):
    monkeypatch.setattr(main, "ENABLE_THINKING", True)
    payloads = install_model(monkeypatch, total=min(size, 92))
    reply = send(client, token, max_tokens=size)
    assert reply.status_code == 200 and "HIDDEN_SAMPLE" not in reply.text
    data = reply.json()
    assert data["finish_reason"] == "stop" and not data["truncated"]
    assert data["output_tokens"] == min(size, 92) and data["thinking_tokens"] is None
    assert data["reasoning_budget_tokens"] == limit
    prepared, generated = payloads
    assert prepared["messages"] == generated["messages"]
    assert generated["messages"][-1]["content"] == "explain the algorithm"
    assert prepared["chat_template_kwargs"] == generated["chat_template_kwargs"] == {
        "enable_thinking": bool(limit)}
    assert generated.get("reasoning_budget_tokens", 0) == limit
    assert generated["max_tokens"] == size
    history = client.get("/v1/conversations/" + data["conversation_id"] + "/messages",
                         headers={"Authorization": "Bearer " + token()})
    assert "HIDDEN_SAMPLE" not in history.text and "Complete." in history.text


@pytest.mark.core
@pytest.mark.parametrize("stream", [False, True])
def test_empty_length_is_distinct_failure_and_cannot_commit(client, token, monkeypatch, stream):
    monkeypatch.setattr(main, "ENABLE_THINKING", True)
    install_model(monkeypatch, text="", reason="length", total=200)
    commit = AsyncMock()
    monkeypatch.setattr(client.app.state.store, "commit_turn", commit)
    response = send(client, token, max_tokens=200, stream=stream)
    if stream:
        event, = events(response)
        assert event["type"] == "error" and event["status"] == 422
    else:
        assert response.status_code == 422
        event = response.json()
    assert event["error"] == "output_budget_exhausted" and event["finish_reason"] == "length"
    assert "HIDDEN_SAMPLE" not in response.text
    commit.assert_not_awaited()
    assert client.portal.call(client.app.state.admission.active, "user:alice") == (0, 0)


@pytest.mark.parametrize("stream", [False, pytest.param(True, marks=pytest.mark.core)])
def test_length_with_visible_output_marked_truncated(client, token, monkeypatch, stream):
    monkeypatch.setattr(main, "ENABLE_THINKING", True)
    install_model(monkeypatch, text="A short partial", reason="length", total=200)
    response = send(client, token, max_tokens=200, stream=stream)
    assert "HIDDEN_SAMPLE" not in response.text
    data = events(response)[-1] if stream else response.json()
    if stream:
        assert data["type"] == "done"
    assert data["finish_reason"] == "length" and data["truncated"]
    assert data["output_tokens"] == 200


@pytest.mark.core
def test_upstream_empty_stop_is_not_budget_exhaustion(client, token, monkeypatch):
    install_model(monkeypatch, text="", reason="stop", total=1)
    response = send(client, token, max_tokens=200)
    assert response.status_code == 502 and response.json()["error"] == "upstream"


@pytest.mark.core
def test_failed_budget_still_charges_output_without_storing_hidden_text(client, token, monkeypatch):
    admission = client.app.state.admission
    monkeypatch.setattr(admission, "limits", replace(admission.limits, output_tpm=1))
    monkeypatch.setattr(main, "ENABLE_THINKING", True)
    log = []
    monkeypatch.setattr(main, "log", lambda **fields: log.append(fields))
    install_model(monkeypatch, text="", reason="length", total=200)
    assert send(client, token, max_tokens=200).status_code == 422
    reply = send(client, token, max_tokens=200)
    assert reply.status_code == 429 and reply.json()["bucket"] == "output"
    assert "HIDDEN_SAMPLE" not in json.dumps(log)
    complete, = [r for r in log if r["event"] == "request_complete"]
    assert complete["output_tokens"] == 200 and not complete["delivered"]
    assert complete["finish_reason"] == "length" and not complete["truncated"]


@pytest.mark.core
def test_guidance_does_not_displace_a_valid_current_question(client, token, monkeypatch):
    monkeypatch.setattr(main, "ENABLE_THINKING", True)
    monkeypatch.setattr(main, "CONTEXT_PER_SLOT", 224)
    payloads = install_model(monkeypatch)
    response = send(client, token, max_tokens=200)
    assert response.status_code == 200 and response.json()["reasoning_budget_tokens"] == 0
    assert len(payloads) == 3
    assert payloads[0]["chat_template_kwargs"]["enable_thinking"]
    assert not payloads[1]["chat_template_kwargs"]["enable_thinking"]
    assert payloads[1]["messages"] == payloads[2]["messages"]
    assert send(client, token, prompt="word " * 75, max_tokens=200).status_code == 422


@pytest.mark.core
def test_routing_uses_fitted_prompt_and_history(client, token, monkeypatch):
    admission = client.app.state.admission
    monkeypatch.setattr(admission, "limits", replace(admission.limits, dedicated_long_slots=1,
                                                     long_prompt_tokens=32))
    monkeypatch.setattr(client.app.state, "long_url", "http://127.0.0.1:8081")
    paths = []
    install_model(monkeypatch, path_log=paths)
    first = send(client, token, prompt="word " * 12).json()
    assert paths[-1] == (8080, "/v1/chat/completions")
    second = send(client, token, prompt="and one more example please", conversation_id=first["conversation_id"])
    assert second.status_code == 200 and paths[-1] == (8081, "/v1/chat/completions")
    assert send(client, token, prompt="ok").status_code == 200
    assert paths[-1] == (8080, "/v1/chat/completions")

