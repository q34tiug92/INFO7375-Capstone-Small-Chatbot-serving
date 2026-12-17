"""Measure the two numbers every spec decision depends on.

  1. Single-slot speed: one request alone. Tokens/s and time to first token.
  2. Full-load speed: SLOTS requests at once. Per-request tokens/s drops
     because all slots share the same vCPUs. Aggregate tokens/s is what the
     server can really deliver.

Then it applies Little's Law to your own numbers:
  slots_needed = arrival_rate x avg_seconds_per_request
  max_sustainable_rate = slots / avg_seconds_per_request

Usage:
  python3 scripts/measure_throughput.py --url http://$ALB_DNS --slots 4
  python3 scripts/measure_aws.py --stack LlmServingStack --output-dir <new-directory>
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import time

import httpx

PROMPT = (
    "Explain in detail how TCP congestion control works, including slow start, "
    "congestion avoidance, fast retransmit and fast recovery."
)


async def one_request(client, url, max_tokens, token=None):
    body = {
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if not token:
        body["user_id"] = "measure"
    start = time.time()
    resp = await client.post(url + "/v1/chat", json=body, headers=headers)
    wall = time.time() - start
    if resp.status_code != 200:
        failure = {"ok": False, "status": resp.status_code, "wall": wall}
        if resp.status_code == 429:
            try:
                reason = resp.json().get("error")
                if reason in ("capacity", "user_busy", "quota"):
                    failure["reason"] = reason
            except (AttributeError, ValueError):
                pass
        return failure
    data = resp.json()
    if data.get("blocked") or not data.get("text", "").strip() or not data.get("output_tokens"):
        return {"ok": False, "status": "incomplete", "wall": wall}
    return {
        "ok": True,
        "wall": wall,
        "tokens": data.get("output_tokens") or 0,
        "ttft_ms": data.get("ttft_ms") or 0,
        "tps": data.get("tokens_per_second") or 0,
    }


def summarize(label, results):
    ok = [r for r in results if r["ok"]]
    failed = len(results) - len(ok)
    if not ok:
        print("{}: all {} requests failed: {}".format(label, len(results), [r.get("status") for r in results]))
        return None
    walls = [r["wall"] for r in ok]
    print("{}:".format(label))
    print("  requests ok / failed      : {} / {}".format(len(ok), failed))
    print("  output tokens (median)    : {:.0f}".format(statistics.median(r["tokens"] for r in ok)))
    print("  TTFT ms (median)          : {:.0f}".format(statistics.median(r["ttft_ms"] for r in ok)))
    print("  tokens/s per request (med): {:.1f}".format(statistics.median(r["tps"] for r in ok)))
    print("  seconds per request (med) : {:.1f}".format(statistics.median(walls)))
    return ok


async def main(argv=None, *, access_tokens=None):
    parser = argparse.ArgumentParser(description=__doc__)
    default_url = "http://" + os.environ["ALB_DNS"] if os.environ.get("ALB_DNS") else "http://localhost:8000"
    parser.add_argument("--url", default=default_url)
    parser.add_argument("--slots", type=int, required=True, help="the inference_slots value you deployed")
    parser.add_argument("--max-tokens", type=int, default=200)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--local-jwt", action="store_true",
                        help="Use a different local machine identity for each slot (loopback only)")
    args = parser.parse_args(argv)

    if args.slots < 1 or args.repeats < 1:
        parser.error("slots and repeats must be positive")
    tokens = [None] * args.slots
    if access_tokens is not None:
        if args.local_jwt or not args.url.startswith("https://"):
            parser.error("Cloud access tokens require HTTPS and cannot be mixed with --local-jwt")
        if len(access_tokens) != args.slots or not all(access_tokens) or len(set(access_tokens)) != args.slots:
            parser.error("Need one distinct machine token per slot")
        tokens = list(access_tokens)
    elif args.local_jwt:
        if args.url.rstrip("/") not in ("http://127.0.0.1:8000", "http://localhost:8000"):
            parser.error("--local-jwt requires the local gateway on port 8000")
        path = Path(__file__).resolve().parents[1] / ".local" / "tokens.json"
        issued = json.loads(path.read_text(encoding="utf-8"))
        names = ["bot"] + [f"bot{i}" for i in range(2, args.slots + 1)]
        if not all(name in issued for name in names):
            parser.error("Need one local machine client per slot")
        tokens = [issued[name] for name in names]
        args.url = args.url.rstrip("/")

    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0),
                                 trust_env=not args.local_jwt and access_tokens is None) as client:
        print("Target: {}  slots: {}  max_tokens: {}\n".format(args.url, args.slots, args.max_tokens))

        print("Warming up (first request may include model page-in)...")
        warmup = await one_request(client, args.url, 16, tokens[0])

        single = []
        for _ in range(args.repeats):
            single.append(await one_request(client, args.url, args.max_tokens, tokens[0]))
        single_ok = summarize("Phase 1 - one request at a time", single)

        print()
        start = time.time()
        full = await asyncio.gather(
            *[one_request(client, args.url, args.max_tokens, token) for token in tokens]
        )
        elapsed = time.time() - start
        full_ok = summarize("Phase 2 - {} requests at once (all slots busy)".format(args.slots), full)

    if len(single_ok or []) != args.repeats or len(full_ok or []) != args.slots:
        raise SystemExit("Incomplete samples. No capacity estimate.")

    total_tokens = sum(r["tokens"] for r in full_ok)
    aggregate = total_tokens / elapsed
    single_tps = statistics.median(r["tps"] for r in single_ok)
    t_full = statistics.median(r["wall"] for r in full_ok)

    print("\nAggregate tokens/s at full load : {:.1f}".format(aggregate))
    print("Single-slot tokens/s            : {:.1f}".format(single_tps))
    print("Scaling efficiency              : {:.0f}% of perfect ({} slots x single)".format(
        100 * aggregate / max(single_tps * args.slots, 0.001), args.slots))

    print("\nLittle's Law with YOUR numbers (seconds per request at full load = {:.1f}s):".format(t_full))
    print("  max sustainable arrival rate with {} slots: {:.2f} requests/s".format(args.slots, args.slots / t_full))
    print("  {:>14}  {:>14}".format("arrivals/s", "slots needed"))
    for rate in (0.1, 0.25, 0.5, 1.0, 2.0, 5.0):
        print("  {:>14.2f}  {:>14.1f}".format(rate, rate * t_full))
    print("\nCaveat: 'slots needed' assumes each slot keeps the full-load speed.")
    print("Adding slots on the same vCPUs makes every request slower, so the")
    print("real number is higher. Re-run with a different inference_slots to see.")
    # Keep unrounded samples for comparisons without including credentials or text.
    return {"warmup": warmup, "single": single, "full": full, "elapsed": elapsed}


if __name__ == "__main__":
    asyncio.run(main())
