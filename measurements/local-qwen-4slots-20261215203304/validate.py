"""Local-only follow-up to the unmodified course benchmark.

Run 'python validate.py closed' for 4 continuous clients, or
'python validate.py 1.2 45' for 45 seconds of evenly spaced arrivals.
"""
import asyncio
import json
import math
from pathlib import Path
import statistics
import sys
import time
import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
from measure_throughput import PROMPT

GATEWAY = "http://127.0.0.1:8000"
MODEL = "http://127.0.0.1:8080"
BODY = dict(messages=[dict(role="user", content=PROMPT)], max_tokens=200,
            stream=False, user_id="local-capacity")


async def run(mode, duration):
    rate = None if mode == "closed" else float(mode)
    if rate is not None and not (0 < rate <= 3 and 1 <= duration <= 120):
        raise ValueError("Use a local rate <= 3 req/s and a duration of 1-120 s")
    rows, samples = [], []
    async with httpx.AsyncClient(timeout=90, trust_env=False) as c:
        slots = (await c.get(MODEL + "/slots")).raise_for_status().json()
        if len(slots) != 4 or any(s["is_processing"] for s in slots):
            raise RuntimeError("Expected four idle slots")
        await c.get(GATEWAY + "/health")
        zero = time.perf_counter()
        def elapsed():
            return time.perf_counter() - zero

        async def request(i):
            start = elapsed()
            row = dict(id=i, start_s=round(start, 4), ok=False)
            try:
                r = await c.post(GATEWAY + "/v1/chat", json=BODY)
                row["status"] = r.status_code
                r.raise_for_status()
                d = r.json()
                row.update(ok=bool(d["text"].strip() and not d["blocked"]),
                           tokens=d["output_tokens"], ttft_ms=d["ttft_ms"],
                           decode_tps=d["tokens_per_second"])
            except (httpx.HTTPError, KeyError, ValueError) as e:
                row["failure"] = type(e).__name__
            end = elapsed()
            row.update(end_s=round(end, 4), latency_s=round(end-start, 4))
            rows.append(row)

        async def observe():
            while True:
                r = await c.get(MODEL + "/metrics")
                data = {s.split()[0]:float(s.split()[1]) for s in r.text.splitlines()
                        if s.startswith(("llamacpp:requests_processing ", "llamacpp:requests_deferred "))}
                samples.append(dict(t=round(elapsed(), 3),
                                    busy=data["llamacpp:requests_processing"],
                                    queue=data["llamacpp:requests_deferred"]))
                await asyncio.sleep(0.25)

        async def worker(k):
            for i in range(k, 48, 4):
                await request(i)

        poll = asyncio.create_task(observe())
        cut_short = False
        try:
            if rate is None:
                await asyncio.gather(*(worker(k) for k in range(4)))
            else:
                pending = []
                for i in range(round(rate * duration)):
                    await asyncio.sleep(max(0, i / rate - elapsed()))
                    if len(pending)-len(rows) >= 12:
                        cut_short = True
                        break
                    pending.append(asyncio.create_task(request(i)))
                await asyncio.gather(*pending)
        finally:
            poll.cancel()
            try:
                await poll
            except asyncio.CancelledError:
                pass

        rows.sort(key=lambda r:r["start_s"])
        wall = max(r["end_s"] for r in rows)
        good = [r for r in rows if r["ok"]]
        tokens = sum(r["tokens"] for r in good)
        lat = sorted(r["latency_s"] for r in good)
        summary = dict(mode=mode, planned_s=duration if rate else None, cut_short=cut_short,
                       sent=len(rows), ok=len(good), full_200=sum(r["tokens"]==200 for r in good),
                       wall_s=wall, completed_per_s=round(len(good)/wall, 4),
                       tokens_per_s=round(tokens/wall, 2),
                       p50_s=round(statistics.median(lat), 4) if lat else None,
                       p95_s=lat[math.ceil(.95*len(lat))-1] if lat else None,
                       ttft_p50_ms=statistics.median(r["ttft_ms"] for r in good) if good else None,
                       max_queue=max(s["queue"] for s in samples),
                       max_busy=max(s["busy"] for s in samples))
        if rate:
            summary["drain_after_window_s"] = round(max(0,wall-duration),3) if not cut_short else None
            summary["unfinished_at_window_end"] = sum(r["end_s"]>duration for r in rows) if not cut_short else None
            summary["quarters"] = []
            for i in range(4):
                a,b = i*duration/4,(i+1)*duration/4
                q = [s["queue"] for s in samples if a<=s["t"]<b]
                w = [r["latency_s"] for r in good if a<=r["start_s"]<b]
                summary["quarters"].append(dict(queue_mean=round(statistics.mean(q),2) if q else None,
                                                latency_p50_s=round(statistics.median(w),3) if w else None))
        dest = HERE / ("validate-closed.json" if not rate else f"validate-{rate:g}rps-{duration}s.json")
        dest.write_text(json.dumps(dict(summary=summary,requests=rows,slots=samples),indent=2),encoding="utf-8")
        print(summary, flush=True)
        if len(good) != len(rows):
            raise RuntimeError("One or more requests failed")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], int(sys.argv[2]) if len(sys.argv)>2 else 45))
