"""The tokenizer's count, including template overhead, determines admission."""
import json

import httpx
import pytest

from app.budget import BudgetExceeded, TokenizerUnavailable, count_output, prepare_prompt

pytestmark = pytest.mark.anyio
BASE = "http://inference.local"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def conversation(turns):
    history = [
        {"role": role, "content": f"{role} {i}"}
        for i in range(turns)
        for role in ("user", "assistant")
    ]
    return [{"role": "system", "content": "system"}] + history + [
        {"role": "user", "content": "中文问题 🌍"},
    ]


@pytest.mark.parametrize("turns,room", [
    (0, 0), (3, 3), (3, 0), (3, 2), pytest.param(70, 15, marks=pytest.mark.core), (70, 48),
])
async def test_exact_fit_keeps_latest_full_turns(turns, room):
    messages = conversation(turns)
    candidates = []

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/apply-template":
            assert body["chat_template_kwargs"] == {"enable_thinking": True}
            candidates.append(body["messages"])
            return httpx.Response(200, json={"prompt": "rendered prompt"})
        assert request.url.path == "/tokenize"
        assert body == {
            "content": "rendered prompt", "parse_special": True, "add_special": False,
        }
        # Variable token counts despite the constant-length mock prompt.
        return httpx.Response(200, json={"tokens": [6] * (12 + len(candidates[-1]))})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        kept, tokens = await prepare_prompt(client, BASE, messages, 40, 54 + 2 * room, True)
    assert kept == messages[:1] + messages[-(2 * room + 1):]
    assert tokens == 14 + 2 * room
    assert messages == conversation(turns)
    for candidate in candidates:
        assert len(candidate) % 2 == 0
        assert candidate == messages[:1] + messages[1 - len(candidate):]
    if turns == room and turns <= 8:
        assert len(candidates) == 1
    assert len(candidates) <= 10


@pytest.mark.core
async def test_oversize_rejects_instead_of_truncating_latest_question():
    def handler(request):
        if request.url.path == "/apply-template":
            return httpx.Response(200, json={"prompt": "current question"})
        return httpx.Response(200, json={"tokens": [3] * 9})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(BudgetExceeded):
            await prepare_prompt(client, BASE, conversation(1), 92, 100, False)


async def test_output_estimate_uses_raw_text_without_special_tokens():
    def handler(request):
        assert json.loads(request.content) == {
            "content": "thinking and answer", "parse_special": False, "add_special": False,
        }
        return httpx.Response(200, json={"tokens": [17, 4, 55]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await count_output(client, BASE, "") == 0
        assert await count_output(client, BASE, "thinking and answer") == 3


@pytest.mark.parametrize("fault", [
    pytest.param("timeout", marks=pytest.mark.core), "bad_json", "missing_prompt", "bad_tokens", "503",
])
async def test_tokenizer_errors_fail_closed(fault):
    def handler(request):
        if fault == "timeout":
            raise httpx.ReadTimeout("timeout")
        if fault == "bad_json":
            return httpx.Response(200, text="invalid")
        if fault == "missing_prompt":
            return httpx.Response(200, json={})
        if request.url.path == "/apply-template":
            return httpx.Response(200, json={"prompt": "prompt"})
        if fault == "bad_tokens":
            return httpx.Response(200, json={"tokens": [None]})
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TokenizerUnavailable):
            await prepare_prompt(client, BASE, conversation(0), 20, 100, False)
