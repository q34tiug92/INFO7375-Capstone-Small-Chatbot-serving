"""Real local traffic tests. Run from .design with Docker Desktop running."""
import asyncio
import json
from pathlib import Path
import secrets
import time

import httpx
from redis.asyncio import Redis

from local_services import local_redis
from run_local import stack

PREFIX = "limit-smoke"
LONG = "List the integers 1 to 500 in order with their English names, each on a new line. Start at 1."
SETTINGS = {
    "REDIS_PREFIX": PREFIX, "USER_RPM": "3", "USER_INPUT_TPM": "120",
    "USER_OUTPUT_TPM": "24", "GLOBAL_CONCURRENCY": "4", "USER_CONCURRENCY": "1",
    "MAX_OUTPUT_TOKENS": "512", "LEASE_MS": "4000",
}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def expect_limit(response, reason, bucket=None):
    check(response.status_code == 429, f"Expected 429 {reason}, got {response.status_code}")
    body = response.json()
    check(body["error"] == reason and body.get("bucket") == bucket, "Incorrect rejection")
    check(int(response.headers["Retry-After"]) == body["retry_after"] >= 1, "Bad retry hint")


async def verify(api, redis, upstream):
    tokens = json.loads((Path(__file__).resolve().parents[1] / ".local/tokens.json").read_text())
    headers = {k: {"Authorization": f"Bearer {v}"} for k, v in tokens.items()}

    def body(prompt, size, stream=False):
        return {"messages": [{"role": "user", "content": prompt}], "max_tokens": size, "stream": stream}

    async def send(who, prompt="Reply OK", size=16, stream=False, **extra):
        return await api.post("/v1/chat", json={**body(prompt, size, stream), **extra},
                              headers=headers[who])

    async def wait_slots(count, timeout=10):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            if await redis.zcard(PREFIX + ":global") == count:
                return
            await asyncio.sleep(0.015)
        raise RuntimeError(f"Did not observe {count} active Redis leases")

    async def idle():
        await wait_slots(0)
        for _ in range(80):
            metrics = (await upstream.get("/metrics")).text.splitlines()
            values = {line.split()[0]: float(line.split()[-1]) for line in metrics
                      if line.startswith(("llamacpp:requests_processing ", "llamacpp:requests_deferred "))}
            if len(values) == 2 and not any(values.values()):
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("Model did not return to zero active and queued requests")

    # Four distinct principals. Alice also tries a new chat under a fake body ID.
    tasks = [asyncio.create_task(send("alice", LONG, 192))]
    try:
        await wait_slots(1)
        expect_limit(await send("alice", stream=True, user_id="bob"), "user_busy")
        print("PASS  second Alice request 429 user_busy with three free slots")
        tasks.extend(asyncio.create_task(send(name, LONG, 192)) for name in ("bot", "bot2", "bot3"))
        await wait_slots(4)
        expect_limit(await send("bob", stream=True), "capacity")
        print("PASS  four leases, fifth owner 429 capacity")
        replies = await asyncio.gather(*tasks)
        for reply in replies:
            check(reply.status_code == 200, f"Admitted request failed: {reply.status_code}")
            data = reply.json()
            check(data["usage_source"] == "usage" and data["input_tokens"] > 0, "Missing model usage")
            check(data["output_tokens"] > 0, "No output from the model")
        check(replies[0].json()["output_tokens"] > 24, "Need a longer Alice reply to exercise quota")
        print("PASS  4/4 completed, actual output tokens:", [r.json()["output_tokens"] for r in replies])
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    await idle()

    # No identity change by using a new session or a spoofed body field.
    expect_limit(await send("alice", user_id="bob"), "quota", "output")
    expect_limit(await send("alice"), "quota", "rpm")
    check((await send("bob")).status_code == 200, "Bob lost his independent quota")
    print("PASS  Alice 429 quota/output then 429 quota/rpm, Bob 200 on released capacity")

    # Drop a live stream after receiving one piece; check the model, not only Redis.
    async with api.stream("POST", "/v1/chat", json=body(LONG, 512, True), headers=headers["bot4"]) as r:
        check(r.status_code == 200, "Stream was not admitted")
        async for line in r.aiter_lines():
            if line.startswith("data:") and json.loads(line[5:])["type"] == "delta":
                break
        else:
            raise RuntimeError("No delta before disconnect")
    await idle()
    print("PASS  SSE disconnect: Redis leases, active model slots and queued requests all zero")
    # A fresh prompt costs about 95 tokens, within the full bucket but over
    # the balance left from the disconnected 56-token prompt.
    expect_limit(await send("bot4", "word " * 65), "quota", "input")
    print("PASS  429 quota/input for the owner of the cancelled stream")

    unfinished = asyncio.create_task(send("bob", LONG, 512))
    try:
        await wait_slots(1)
        await asyncio.sleep(0.15)
        check(not unfinished.done(), "JSON request finished before cancellation")
    finally:
        unfinished.cancel()
        await asyncio.gather(unfinished, return_exceptions=True)
    await idle()
    print("PASS  JSON disconnect: Redis leases, active model slots and queued requests all zero")


async def exercise(url, key):
    async with (
        httpx.AsyncClient(base_url="http://127.0.0.1:8000", trust_env=False, timeout=120) as api,
        httpx.AsyncClient(base_url="http://127.0.0.1:8080", trust_env=False,
                          headers={"Authorization": f"Bearer {key}"}) as model,
        Redis.from_url(url, decode_responses=True) as redis,
    ):
        await verify(api, redis, model)


def main():
    key = secrets.token_urlsafe(32)
    with local_redis() as url, stack(redis_url=url, inference_key=key, settings=SETTINGS):
        asyncio.run(exercise(url, key))


if __name__ == "__main__":
    main()
