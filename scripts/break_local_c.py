"""Run the instructor's scenario C through a loopback-only idle-timeout proxy."""
import asyncio
from functools import partial
import json
import secrets
import socket
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from redis.asyncio import Redis
from starlette.requests import Request
from starlette.responses import Response
import uvicorn


async def _state(redis, model):
    metrics = await model.get("/metrics")
    metrics.raise_for_status()
    counts = {line.split()[0]: int(float(line.split()[-1]))
              for line in metrics.text.splitlines()
              if line.startswith(("llamacpp:requests_processing ", "llamacpp:requests_deferred "))}
    return {"leases": await redis.zcard("break-lab:global"),
            "busy": counts["llamacpp:requests_processing"],
            "queued": counts["llamacpp:requests_deferred"]}


def _summarize(row, body):
    """Retain only counts and timing. Never save the answer or credentials."""
    row["success"] = False
    if row["status"] != 200:
        return
    if row["stream"]:
        # A read timeout can leave an incomplete final event. It is a failed
        # stream, even if the HTTP status was 200 and earlier deltas were valid.
        events = []
        for line in body.splitlines():
            if line.startswith(b"data:"):
                try:
                    events.append(json.loads(line[5:]))
                except ValueError:
                    row["malformed_sse"] = True
                    break
        terminals = [e for e in events if e.get("type") in ("done", "error")]
        row["deltas"] = sum(e.get("type") == "delta" for e in events)
        row["terminal_count"] = len(terminals)
        row["terminal"] = terminals[-1]["type"] if terminals else None
        visible = any(e.get("type") == "delta" and (e.get("text") or "").strip() for e in events)
        if (row["timed_out"] or row.get("malformed_sse") or not visible or row["terminal"] != "done"
                or len(terminals) != 1 or terminals[-1] is not events[-1]):
            return
        data = terminals[0]
    elif not row["timed_out"]:
        data = json.loads(body)
        if data.get("blocked") or not data.get("text", "").strip():
            return
    else:
        return
    row["output_tokens"] = data.get("output_tokens")
    row["success"] = bool(row["output_tokens"])


async def _relay(gateway, body, send, row):
    """Reset the read timeout on each upstream read, not on each application event."""
    start = last = perf_counter()
    gap = 0
    chunks = []
    started = False
    row.update(timed_out=False, first_body_ms=None)
    try:
        timeout = httpx.Timeout(30, read=row["idle_s"])
        async with gateway.stream("POST", "/v1/chat", json=body, timeout=timeout) as resp:
            row["status"] = resp.status_code
            last = perf_counter()
            gap = last - start
            await send({"type": "http.response.start", "status": resp.status_code,
                        "headers": [(b"content-type", resp.headers["content-type"].encode())]})
            started = True
            async for chunk in resp.aiter_bytes():
                now = perf_counter()
                if not chunks:
                    row["first_body_ms"] = round((now - start) * 1000, 1)
                gap = max(gap, now - last)
                last = now
                chunks.append(chunk)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
    except httpx.ReadTimeout:
        row["timed_out"] = True
        # Once 200 headers have gone out we can only end the stream without a done.
        if not started:
            row["status"] = 504
            await send({"type": "http.response.start", "status": 504, "headers": []})
    end = perf_counter()
    row["elapsed_ms"] = round((end - start) * 1000, 1)
    row["max_idle_ms"] = round(max(gap, end - last) * 1000, 1)
    await send({"type": "http.response.body", "body": b""})
    _summarize(row, b"".join(chunks))
    return end


async def _trial(teacher, gateway, redis, model, idle):
    records, gate = [], asyncio.Lock()
    nonce = secrets.token_urlsafe(24)

    async def sample():
        await asyncio.sleep(min(0.5, idle / 2))
        return await _state(redis, model)

    async def proxy(scope, receive, send):
        req = Request(scope, receive)
        if (req.method != "POST" or req.url.path != "/v1/chat"
                or req.headers.get("x-local-trial") != nonce):
            return await Response(status_code=404)(scope, receive, send)
        body = await req.json()
        # Send the reply first. Hold the next request until cleanup is observed.
        async with gate:
            row = {"idle_s": idle, "stream": body["stream"], "max_tokens": body["max_tokens"]}
            probe = asyncio.create_task(sample())
            try:
                end = await _relay(gateway, body, send, row)
            finally:
                if not probe.done():
                    probe.cancel()
                await asyncio.gather(probe, return_exceptions=True)
            row["active_sample"] = None if probe.cancelled() else probe.result()
            while True:
                state = await _state(redis, model)
                if not any(state.values()) or perf_counter() - end > 5:
                    break
                await asyncio.sleep(0.04)
            row["after"] = state
            row["released_ms"] = round((perf_counter() - end) * 1000, 1) if not any(state.values()) else None
            records.append(row)

    config = uvicorn.Config(proxy, lifespan="off", access_log=False, log_level="error", log_config=None)
    server = uvicorn.Server(config)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Local idle-timeout proxy did not start")
                await asyncio.sleep(0.01)
            local_httpx = SimpleNamespace(
                Timeout=httpx.Timeout, AsyncClient=partial(httpx.AsyncClient, trust_env=False,
                                                          headers={"x-local-trial": nonce}))
            with patch.object(teacher, "base_url", lambda: url), patch.object(teacher, "httpx", local_httpx):
                print(f"Loopback proxy, idle timeout {idle}s", flush=True)
                await teacher.run_c()
        finally:
            server.should_exit = True
            await task  # Also wait for the final probe after the last response.
    if [r["stream"] for r in records] != [False, False, True, True]:
        raise RuntimeError("Incomplete scenario C trial")
    return records


async def run(teacher, api_headers, redis_url, key):
    """Compare the course's idle limit with a tighter local limit for fast GPUs."""
    async with (
        httpx.AsyncClient(base_url="http://127.0.0.1:8000", trust_env=False, headers=api_headers) as gateway,
        httpx.AsyncClient(base_url="http://127.0.0.1:8080", trust_env=False,
                          headers={"Authorization": f"Bearer {key}"}) as model,
        Redis.from_url(redis_url) as redis,
    ):
        idle = int(teacher.SCENARIOS["C"]["context"]["alb_idle_timeout_s"])
        rows = await _trial(teacher, gateway, redis, model, idle)
        normal = [r["elapsed_ms"] for r in rows if not r["stream"] and r["success"]]
        if normal:
            fast = round(min(1.5, min(normal) / 2000), 3)
            rows += await _trial(teacher, gateway, redis, model, fast)
        return {"proxy": "loopback HTTP read idle", "course_idle_s": idle, "records": rows}
