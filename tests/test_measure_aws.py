"""Exercise the real course benchmark with local transports only."""
import asyncio
import json

import httpx
import pytest

import measure_aws
import measure_throughput as course


URL = "https://dexample.cloudfront.net"


def test_course_rounds_preserve_timing_inputs_and_hide_credentials(monkeypatch, tmp_path):
    calls = []
    busy = set()
    peak = 0

    async def api(request):
        nonlocal peak
        assert str(request.url).startswith(URL + "/")
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        assert request.url.path == "/v1/chat"
        body = json.loads(request.content)
        assert body["messages"] == [{"role": "user", "content": course.PROMPT}]
        assert body["stream"] is False and "user_id" not in body
        who = request.headers["Authorization"]
        assert who not in busy
        calls.append((who, body["max_tokens"]))
        busy.add(who)
        peak = max(peak, len(busy))
        await asyncio.sleep(0.001)
        busy.remove(who)
        return httpx.Response(200, json={"text": "response", "output_tokens": body["max_tokens"],
                                         "ttft_ms": 1, "tokens_per_second": 10})

    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(transport=httpx.MockTransport(api), **kw))
    tokens = [f"fixture-token-{i}" for i in range(4)]
    monkeypatch.setattr(measure_aws, "get_tokens", lambda: tokens)
    folder = tmp_path / "measure"
    asyncio.run(measure_aws.benchmark(URL, (), folder, 3, 0))
    assert peak == 4
    assert len(calls) == 24
    for i in range(3):
        group = calls[8*i:8*i+8]
        assert [count for _, count in group] == [16] + [200]*7
        assert all(token == f"Bearer {tokens[i]}" for token, _ in group[:4])
        assert len({token for token, _ in group[4:]}) == 4
        result = json.loads((folder / f"samples-{i+1}.json").read_text(encoding="utf-8"))
        assert len(result["single"]) == 3 and len(result["full"]) == 4
        assert result["elapsed"] >= max(r["wall"] for r in result["full"])
    for p in folder.iterdir():
        output = p.read_text(encoding="utf-8")
        assert "fixture-token-" not in output and URL not in output


@pytest.mark.parametrize("url,tokens", [("http://example.com", ["a", "b"]), (URL, ["a", "a"]), (URL, ["a"])])
def test_reject_invalid_cloud_credentials_before_sending(url, tokens):
    with pytest.raises(SystemExit):
        asyncio.run(course.main(["--url", url, "--slots", "2"], access_tokens=tokens))


def test_paced_reports_rejections(monkeypatch):
    async def api(request):
        return httpx.Response(429, json={"error": "user_busy", "retry_after": 1})

    http_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: http_client(transport=httpx.MockTransport(api), **kw))
    result = asyncio.run(measure_aws.paced(URL, ["a", "b", "c", "d"], 200, 5))
    assert [x["slot"] for x in result["rows"]] == [1, 2, 3, 4, 1]
    assert all(not x["ok"] and x["status"] == 429 and x["reason"] == "user_busy" for x in result["rows"])
    assert result["elapsed"] >= 4 / 200

