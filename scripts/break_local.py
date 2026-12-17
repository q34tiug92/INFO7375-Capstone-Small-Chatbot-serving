"""Reproduce the instructor's break experiments on loopback only, using the normal JWT gateway."""
import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import csv
from datetime import datetime, timezone
from functools import partial
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import time
from types import SimpleNamespace

import httpx
import yaml

from local_services import local_redis
from run_local import ROOT, stack

COURSE = ROOT.parent / "capstone-llm-serving-new"
SCRIPT = COURSE / "scripts" / "break_scenarios.py"
CHAT = "http://127.0.0.1:8000/v1/chat"
MODEL = "http://127.0.0.1:8080"
REPORTS = ROOT / "measurements" / "local-break"
clock = time.perf_counter


def load_course():
    spec = importlib.util.spec_from_file_location("teacher_break", SCRIPT)
    teacher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(teacher)
    with (COURSE / "load-test/prompts.csv").open(encoding="utf-8-sig", newline="") as f:
        prompts = [row["prompt"] for row in csv.DictReader(f)]
    phases = {}
    for name in ("load-test-containment.yml", "load-test.yml"):
        doc = yaml.safe_load((COURSE / "load-test" / name).read_text(encoding="utf-8"))
        phase, = doc["config"]["phases"]
        body = doc["scenarios"][0]["flow"][0]["post"]["json"]
        if body["max_tokens"] != 200 or body["stream"]:
            raise ValueError("Check the course workload before running")
        phases[phase["name"]] = phase
    return teacher, prompts, phases


def percentile(values, p):
    ordered = sorted(x for x in values if x is not None)
    return ordered[math.ceil(p * len(ordered) / 100) - 1] if ordered else None


def summary(records):
    delivered = [r for r in records if r["result"] == "ok"]
    def pct(field, p, source=delivered):
        return percentile([r.get(field) for r in source], p)
    return {
        "sent": len(records), "delivered": len(delivered),
        "outcomes": dict(Counter(r["result"] for r in records)),
        "wall_p50_ms": pct("wall_ms", 50), "wall_p95_ms": pct("wall_ms", 95),
        "ttft_p50_ms": pct("ttft_ms", 50), "ttft_p99_ms": pct("ttft_ms", 99),
        "tps_p50": pct("tokens_per_second", 50),
        "rejection_p95_ms": pct("wall_ms", 95, [r for r in records if r["status"] == 429]),
        "output_tokens_delivered": sum(r["output_tokens"] for r in delivered),
    }


def result(response, start, origin):
    data = response.json()
    status = response.status_code
    outcome = str(status)
    if status == 200:
        outcome = "blocked" if data.get("blocked") else "ok" if data.get("text", "").strip() else "empty"
    elif status in (422, 429):
        outcome += "/" + data.get("error", "validation")
        if data.get("bucket"):
            outcome += "/" + data["bucket"]
    return {
        "start_s": round(start - origin, 3), "wall_ms": round((clock() - start) * 1000, 1),
        "status": status, "result": outcome, "retry_after": response.headers.get("Retry-After"),
        **{k: data.get(k) for k in ("input_tokens", "output_tokens", "thinking_tokens",
                                    "tokens_per_second", "ttft_ms", "usage_source", "finish_reason",
                                    "reasoning_budget_tokens", "truncated")},
    }


def get_log():
    fields = ("status", "input_tokens", "output_tokens", "thinking_tokens", "ttft_ms",
              "total_ms", "first_safe_delta_ms", "stream", "usage_source", "prompt_class",
              "inference_pool", "reasoning_budget_tokens", "finish_reason", "delivered", "truncated")
    rows = []
    for line in (ROOT / ".local/8000.log").read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith('{"event": "request_complete"'):
            row = json.loads(line)
            rows.append({k: row.get(k) for k in fields})
    return rows


def cpu_time(process):
    """Windows process CPU seconds, not machine utilization. No extra dependency."""
    if os.name == "nt":
        import ctypes as ct
        stamps = [ct.c_ulonglong() for _ in range(4)]
        if ct.windll.kernel32.GetProcessTimes(ct.c_void_p(int(process._handle)),
                                              *(ct.byref(x) for x in stamps)):
            return (stamps[2].value + stamps[3].value) / 1e7
    return None


class Lab:
    def __init__(self, key, redis_url, process, prompts, long_process=None, containment=None):
        self.redis_url, self.key, self.process, self.prompts = redis_url, key, process, prompts
        self.long_process = long_process
        self.containment = containment
        tokens = json.loads((ROOT / ".local/tokens.json").read_text(encoding="utf-8"))
        self.headers = [{"Authorization": f"Bearer {tokens[name]}"} for name in
                        ("bot", "bot2", "bot3", "bot4", "alice", "bob")]
        self.api = httpx.AsyncClient(trust_env=False, timeout=180)
        self.model = httpx.AsyncClient(base_url=MODEL, trust_env=False, timeout=180,
                                       headers={"Authorization": f"Bearer {key}"})

    async def chat(self, text, size, owner, origin):
        start = clock()
        response = await self.api.post(CHAT, headers=self.headers[owner], json={
            "messages": [{"role": "user", "content": text}], "max_tokens": size,
            "stream": False, "user_id": "artillery",
        })
        return result(response, start, origin)

    async def short_load(self, count, interval, origin, delay=0, size=200, send=None):
        async def one(i):
            await asyncio.sleep(max(0, origin + delay + i * interval - clock()))
            return await (send or self.chat)(self.prompts[i % len(self.prompts)], size, i % 5, origin)
        return await asyncio.gather(*(one(i) for i in range(count)))

    @asynccontextmanager
    async def measure(self):
        data = {}
        series = []
        endpoints = [MODEL] + (["http://127.0.0.1:8081"] if self.long_process else [])
        async def read_metrics(url):
            response = await self.model.get(url + "/metrics", timeout=10)
            response.raise_for_status()
            counts = {k: int(float(v)) for k, v in re.findall(
                r"^llamacpp:(requests_processing|requests_deferred) ([0-9.eE+-]+)",
                response.text, re.M)}
            return counts["requests_processing"], counts["requests_deferred"]

        async def sample():
            while True:
                pools = await asyncio.gather(*(read_metrics(url) for url in endpoints))
                busy, queued = zip(*pools)
                series.append((round(clock() - start, 3), sum(busy), sum(queued)))
                if self.long_process:
                    for label, (active, waiting) in zip(("short", "long"), pools):
                        data[label + "_busy_max"] = max(active, data.get(label + "_busy_max", 0))
                        data[label + "_queued_max"] = max(waiting, data.get(label + "_queued_max", 0))
                await asyncio.sleep(0.2)

        cpu = cpu_time(self.process)
        long_cpu = cpu_time(self.long_process) if self.long_process else None
        start = clock()
        poll = asyncio.create_task(sample())
        try:
            yield data
        finally:
            poll.cancel()
            try:
                await poll
            except asyncio.CancelledError:
                pass
            elapsed = clock() - start
            data.update(elapsed_s=round(elapsed, 3), samples=len(series),
                        busy_max=max(x[1] for x in series), queued_max=max(x[2] for x in series),
                        queued_samples=sum(x[2] > 0 for x in series),
                        busy_slot_seconds=round(sum((b[0]-a[0])*a[1] for a,b in zip(series, series[1:])), 2))
            if cpu is not None:
                total = cpu_time(self.process) - cpu
                if long_cpu is not None:
                    total += cpu_time(self.long_process) - long_cpu
                data["cpu_seconds"] = round(total, 3)
            data["samples_s_busy_queued"] = series


async def scenario_b(teacher, lab, cached):
    """Use run_b unaltered, intercept only its local transport for authentication and timing."""
    longs, prompts = [], []
    teacher.base_url = lambda: CHAT.removesuffix("/v1/chat")

    async def authenticate(request):
        if str(request.url) != CHAT:
            raise RuntimeError("Only the local gateway is allowed")
        payload = json.loads(request.content)
        assert not payload["stream"] and payload["max_tokens"] == 64
        prompts.append(payload["messages"][0]["content"])
        request.headers.update(lab.headers[-1])
        request.extensions["begin"] = clock()

    async def audit(response):
        await response.aread()
        longs.append(result(response, response.request.extensions["begin"], origin))

    teacher.httpx = SimpleNamespace(Timeout=httpx.Timeout, HTTPError=httpx.HTTPError,
        AsyncClient=partial(httpx.AsyncClient, trust_env=False,
                            event_hooks={"request": [authenticate], "response": [audit]}))

    async def inject():
        await asyncio.sleep(max(0, origin + 30 - clock()))
        await teacher.run_b(same_prompt=cached)

    count, interval = lab.containment or (90, 1)
    async with lab.measure() as metrics:
        origin = clock()
        shorts, _ = await asyncio.gather(lab.short_load(count, interval, origin, delay=0.16), inject())
    if len(longs) != 6 or len(set(prompts)) != (1 if cached else 6):
        raise RuntimeError("Unexpected teacher workload")
    # Exercise two different rejections separately from the mixed load.
    overflow = await lab.chat("word " * 5000, 64, 5, origin)
    probes = []
    for _ in range(8):
        probe = await lab.chat(prompts[-1], 64, 5, origin)
        probes.append(probe)
        if probe["status"] != 200:
            break
    # Two distinct long owners plus a short one, independent of the course statistics.
    overlap = await asyncio.gather(lab.chat(prompts[0], 64, 0, origin),
                                   lab.chat(prompts[1], 64, 1, origin),
                                   lab.chat(lab.prompts[0], 64, 2, origin))
    return {"short_before": summary([r for r in shorts if r["start_s"] < 30]),
            "short_mixed": summary([r for r in shorts if 30 <= r["start_s"] < 90]),
            "short_after": summary([r for r in shorts if r["start_s"] >= 90]),
            "long": summary(longs), "long_records": longs, "short_records": shorts,
            "model": metrics, "overflow": overflow, "quota_probes": probes,
            "overlap_long_long_short": overlap}


async def exercise(variant, teacher, lab):
    try:
        if variant == "C":
            import break_local_c
            return await break_local_c.run(teacher, lab.headers[0], lab.redis_url, lab.key)
        if variant == "E":
            import break_local_e
            return await break_local_e.run(teacher, lab.key, lab.prompts)
        warm = await lab.chat("Please reply with the word ready.", 16, 0, clock())
        if warm["result"] != "ok" and not (variant in ("F", "F-budget") and warm["status"] == 502):
            raise RuntimeError(f"Gateway warm-up failed: {warm['status']}")
        if variant.startswith("B"):
            # Deliberately use a different prefix so preheating does not prime the log prompt.
            preheat = None
            if variant.endswith("-warm"):
                preheat = await lab.chat("Briefly sum up the following. " + "word " * 2860, 64, 5, clock())
                if preheat["result"] != "ok":
                    raise RuntimeError("Long input preheat failed")
            return {**await scenario_b(teacher, lab, variant.endswith("-cache")), "preheat": preheat}
        from break_local_load import run
        return await run(variant, lab)
    finally:
        await lab.model.aclose()
        await lab.api.aclose()


def run_trial(variant, folder, course_rate=False):
    teacher, prompts, phases = load_course()
    low = phases["containment"]
    containment = (low["arrivalCount"], low["duration"] / low["arrivalCount"]) if course_rate else None
    context = teacher.SCENARIOS[variant[0]]["context"]
    slots = int(context.get("inference_slots", 4)) if variant != "A4" else 4
    ctx = int(context.get("inference_ctx", 8192))
    settings = {
        "INFERENCE_SLOTS": str(slots), "INFERENCE_CTX": str(ctx),
        "GLOBAL_CONCURRENCY": str(slots), "USER_CONCURRENCY": "1",
        "USER_RPM": "30", "USER_OUTPUT_TPM": "6000" if variant == "C" else "2000",
        "USER_INPUT_TPM": "12000", "MAX_OUTPUT_TOKENS": "512", "REDIS_PREFIX": "break-lab",
        "ENABLE_THINKING": context.get("enable_thinking", "false") if variant != "F-off" else "false",
        "SAFETY_MODE": "input_output",
        "LONG_PROMPT_TOKENS": "1024", "LONG_CONCURRENCY": "1", "SHORT_RESERVED_SLOTS": "1",
        "DEDICATED_LONG_SLOTS": "0", "THINKING_TOKEN_CAP": "64", "MIN_ANSWER_TOKENS": "96",
    }
    if variant == "F-budget":
        settings.update(MAX_OUTPUT_TOKENS="1536", USER_OUTPUT_TPM="6000")
    split = variant.startswith(("B-split", "B-hybrid"))
    if split:
        settings["DEDICATED_LONG_SLOTS"] = "1"
        settings["LONG_POOL_WARMUP"] = "false" if variant.endswith("-cold") else "true"
    if variant.startswith("B-hybrid"):
        settings["SHORT_POOL_GPU"] = os.getenv("SHORT_POOL_GPU", "Vulkan0")
    else:
        settings["SHORT_POOL_GPU"] = ""
    print(f"Local trial {variant}, slots={slots} ctx={ctx}", flush=True)
    key, models, warmups = secrets.token_urlsafe(32), [], []
    with local_redis() as url, stack(redis_url=url, inference_key=key, settings=settings,
                                     on_model_ready=models.append, on_long_warmup=warmups.append):
        for index, count in enumerate([slots-1, 1] if split else [slots]):
            log = (ROOT / f".local/{8080 + index}.log").read_text(encoding="utf-8", errors="replace")
            if f"n_slots = {count}, n_ctx_slot = {ctx // slots}," not in log:
                raise RuntimeError("Unexpected llama-server slot configuration")
        lab = Lab(key, url, models[0], prompts, models[1] if split else None, containment)
        data = asyncio.run(exercise(variant, teacher, lab))
    report = {"trial": variant, "completed_utc": datetime.now(timezone.utc).isoformat(),
              "course_sha256": hashlib.sha256(SCRIPT.read_bytes()).hexdigest(),
              "model": "Qwen3.5-2B-Q4_K_M", "settings": settings, "course_phases": phases,
              "data": data, "long_pool_warmups": warmups, "gateway_completions": get_log(),
              "rate_source": "course_yaml" if course_rate else "local"}
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / f"{variant}.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("Saved", path, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trials", nargs="+", choices=["A1", "A4", "B", "B-cache", "B-warm",
                                                     "B-split", "B-split-cache", "B-split-cold",
                                                     "B-hybrid", "B-hybrid-cache",
                                                     "C", "E", "F-off", "F", "F-budget"])
    parser.add_argument("--report-dir", type=Path, default=REPORTS)
    parser.add_argument("--course-rate", action="store_true",
                        help="Use the course containment YAML schedule for B and F instead of local rates")
    args = parser.parse_args()
    if args.course_rate and any(t[0] not in ("B", "F") or t == "F-budget" for t in args.trials):
        parser.error("--course-rate supports B variants, F and F-off")
    for trial in args.trials:
        run_trial(trial, args.report_dir, args.course_rate)
