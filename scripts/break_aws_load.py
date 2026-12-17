"""Replay the course short requests against the authenticated CloudFront endpoint."""
import asyncio
from collections import Counter
import csv
import math
from pathlib import Path
import re
import time

import httpx
import yaml


COURSE = Path(__file__).resolve().parents[2] / "capstone-llm-serving-new" / "load-test"
PHASES = {"low": "load-test-containment.yml", "high": "load-test.yml"}
USERS = 5


def prompts() -> list[str]:
    with (COURSE / "prompts.csv").open(encoding="utf-8-sig", newline="") as f:
        items = [row["prompt"] for row in csv.DictReader(f)]
    if not items or not all(text and text.strip() for text in items):
        raise ValueError("Invalid course prompts")
    return items


def _phase(phase):
    if phase not in PHASES:
        raise ValueError("Expected low or high phase")
    doc = yaml.safe_load((COURSE / PHASES[phase]).read_text(encoding="utf-8"))
    config = doc["config"]
    spec, = config["phases"]
    post = doc["scenarios"][0]["flow"][0]["post"]
    if (config["payload"]["order"] != "sequence" or config["payload"]["path"] != "prompts.csv"
            or post["url"] != "/v1/chat" or post["json"]["max_tokens"] != 200
            or post["json"]["stream"] is not False):
        raise ValueError("Review changes to the course workload before replay")
    # Use the actual YAML values, as the comments describe a different schedule.
    return spec["arrivalCount"], spec["duration"] / spec["arrivalCount"], config["http"]["timeout"]


def record(response, sent, wall, slot) -> dict:
    """Return numeric measurements and allowlisted classifications only."""
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    status = response.status_code
    error = data.get("error")
    result = f"http_{status}"
    if status == 200:
        text = data.get("text")
        if data.get("blocked"):
            result = "blocked"
        else:
            result = "ok" if isinstance(text, str) and text.strip() else "incomplete"
    elif status == 429 and error in ("capacity", "user_busy", "quota"):
        result = error
    elif status == 422 and error in ("context_limit", "input_exceeds_bucket"):
        result = error
    elif status == 400 and error == "blocked":
        result = "blocked"
    elif status == 502 and error == "upstream" and data.get("detail") == "inference returned no answer":
        result = "no_answer"

    def number(key):
        value = data.get(key)
        return value if type(value) in (int, float) and math.isfinite(value) else None

    retry = response.headers.get("Retry-After", "")
    retry_after = int(retry) if re.fullmatch(r"[0-9]{1,9}", retry) else number("retry_after")
    row = dict(sent=sent, wall=wall, status=status, slot=slot, result=result,
               ttft_ms=number("ttft_ms"), tps=number("tokens_per_second"),
               tokens=number("output_tokens"), input_tokens=number("input_tokens"),
               thinking_tokens=number("thinking_tokens"), retry_after=retry_after)
    if data.get("bucket") in ("rpm", "input", "output"):
        row["bucket"] = data["bucket"]
    return row


async def load(client, base, tokens, phase, origin, *, offset=0, count=None, interval=None,
               size=200) -> list[dict]:
    """Schedule arrivals by monotonic time without waiting for earlier requests."""
    if not re.fullmatch(r"https://d[a-z0-9]+\.cloudfront\.net", base):
        raise ValueError("Unexpected CloudFront endpoint")
    identities = tokens[:USERS]
    if (isinstance(identities, str) or len(set(identities)) != USERS
            or not all(isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9._-]+", t) for t in identities)):
        raise ValueError("Five distinct machine tokens required")
    n, spacing, timeout = _phase(phase)
    count = n if count is None else count
    interval = spacing if interval is None else interval
    if count <= 0 or interval <= 0 or not math.isfinite(interval):
        raise ValueError("Invalid arrival schedule")
    items = prompts()

    async def send(i):
        slot = i % USERS
        body = {"messages": [{"role": "user", "content": items[i % len(items)]}],
                "stream": False, "user_id": "artillery", "max_tokens": size}
        headers = {"Authorization": "Bearer " + identities[slot]}
        await asyncio.sleep(max(0, origin + offset + i * interval - time.monotonic()))
        start = time.monotonic()
        try:
            response = await client.post(base + "/v1/chat", json=body, headers=headers,
                                         timeout=timeout, follow_redirects=False)
        except httpx.HTTPError as exc:
            return dict(sent=start - origin, wall=time.monotonic() - start, status=None,
                        slot=slot + 1, result="timeout" if isinstance(exc, httpx.TimeoutException)
                        else "transport_error", ttft_ms=None, tps=None, tokens=None,
                        input_tokens=None, thinking_tokens=None, retry_after=None)
        return record(response, start - origin, time.monotonic() - start, slot + 1)

    return await asyncio.gather(*(send(i) for i in range(count)))


def summary(rows) -> dict:
    """Use the same nearest-rank percentiles and delivery criterion as break_local."""
    delivered = [r for r in rows if r["result"] == "ok"]
    rejected = [r for r in rows if r["status"] == 429]

    def pct(key, p, source=delivered):
        values = sorted(r[key] for r in source if r.get(key) is not None)
        if not values:
            return None
        value = values[math.ceil(p * len(values) / 100) - 1]
        return round(value * 1000, 1) if key == "wall" else value

    return {
        "sent": len(rows), "delivered": len(delivered),
        "outcomes": dict(Counter(r["result"] for r in rows)),
        "wall_p50_ms": pct("wall", 50), "wall_p95_ms": pct("wall", 95),
        "ttft_p50_ms": pct("ttft_ms", 50), "ttft_p99_ms": pct("ttft_ms", 99),
        "tps_p50": pct("tps", 50), "rejection_p95_ms": pct("wall", 95, rejected),
        "output_tokens_delivered": sum(r.get("tokens") or 0 for r in delivered),
    }
