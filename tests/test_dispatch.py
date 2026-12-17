"""Failure paths that cross the HTTP response / admission boundary."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

import main
from app.admission import LeaseLost
from app.traffic import Usage


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.core
@pytest.mark.parametrize("stream", [False, True])
def test_lost_lease_cancels_upstream_and_does_not_commit(client, token, monkeypatch, stream):
    admission = client.app.state.admission
    monkeypatch.setattr(admission, "limits", replace(admission.limits, lease_ms=1000))
    monkeypatch.setattr(admission, "renew", AsyncMock(side_effect=LeaseLost))
    commit = AsyncMock()
    monkeypatch.setattr(client.app.state.store, "commit_turn", commit)
    closed = []

    async def slow(*args):
        try:
            yield "delta", "part"
            await asyncio.sleep(10)
        finally:
            closed.append(True)

    monkeypatch.setattr(main, "generate", slow)
    response = client.post("/v1/chat", headers={"Authorization": f"Bearer {token()}"},
                           json={"messages": [{"role": "user", "content": "hello"}], "stream": stream})
    assert closed == [True]
    assert client.portal.call(admission.active, "user:alice") == (0, 0)
    commit.assert_not_awaited()
    if stream:
        events = [json.loads(x[5:]) for x in response.text.splitlines() if x.startswith("data:")]
        assert [e["type"] for e in events] == ["delta", "error"]
        assert events[-1]["status"] == 503
    else:
        assert response.status_code == 503
        assert response.json()["error"] == "admission_unavailable"


@pytest.mark.anyio
async def test_model_usage_replaces_provisional_counts_and_includes_cached_prompt():
    usage = Usage(35, 64, started=True, generated="first piece of text")

    def tokenizer(request):
        return httpx.Response(200, json={"tokens": [1, 2, 3]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(tokenizer)) as client:
        await usage.sample(client, "http://inference.local", 1)
        assert usage.output == 3
        usage.observe({"timings": {"prompt_n": 1, "predicted_n": 4}})
        assert usage.prompt == 35
        usage.observe({"usage": {"prompt_tokens": 36, "completion_tokens": 5}})
        await usage.sample(client, "http://inference.local", 1)
        assert (usage.prompt, usage.output, usage.source) == (36, 5, "usage")


def test_model_connection_failure_refunds_unstarted_prompt(client, token, monkeypatch):
    admission = client.app.state.admission
    monkeypatch.setattr(admission, "limits", replace(admission.limits, input_tpm=100))
    payload = {"messages": [{"role": "user", "content": "word " * 60}]}
    headers = {"Authorization": f"Bearer {token()}"}

    async def unavailable(*args):
        raise main.UpstreamError(503, "unreachable")
        yield  # async generator

    with monkeypatch.context() as patch:
        patch.setattr(main, "generate", unavailable)
        assert client.post("/v1/chat", headers=headers, json=payload).status_code == 503
    assert client.post("/v1/chat", headers=headers, json=payload).status_code == 200
