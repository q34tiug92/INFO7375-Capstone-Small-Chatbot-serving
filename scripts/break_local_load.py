"""A and F have no traffic generator in break_scenarios.py. Replay the course CSV."""
import json

from break_local import CHAT, clock, summary, get_log


async def direct(lab, text, size, origin):
    """Bounded queue control. Use the private model, never change gateway admission."""
    start = clock()
    first = None
    tokens = {}
    body = {"messages": [{"role": "system", "content": "You are Capstone, a concise and helpful assistant."},
                         {"role": "user", "content": text}],
            "max_tokens": size, "stream": True, "stream_options": {"include_usage": True},
            "temperature": 0.7, "chat_template_kwargs": {"enable_thinking": False}}
    done = False
    async with lab.model.stream("POST", "/v1/chat/completions", json=body) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            if line[5:].strip() == "[DONE]":
                done = True
                break
            event = json.loads(line[5:])
            if event.get("usage"):
                tokens = event["usage"]
            for choice in event.get("choices", []):
                if first is None and (choice.get("delta", {}).get("content") or "").strip():
                    first = clock()
    end = clock()
    n = tokens.get("completion_tokens")
    return {"start_s": round(start - origin, 3), "wall_ms": round((end - start) * 1000, 1),
            "status": response.status_code, "result": "ok" if done and first and n else "incomplete",
            "ttft_ms": round((first - start)*1000, 1) if first else None,
            "tokens_per_second": round(n / (end - first), 2) if first and n else None,
            "input_tokens": tokens.get("prompt_tokens"), "output_tokens": n}


async def measure(lab, count, rps, private=False):
    async def raw(text, size, owner, origin):
        return await direct(lab, text, size, origin)
    boundary = len(get_log())
    async with lab.measure() as metrics:
        rows = await lab.short_load(count, 1 / rps, clock(), send=raw if private else None)
    out = {"path": "model" if private else "gateway", "rps": rps, "size": 200,
           "summary": summary(rows), "model": metrics, "records": rows,
           "gateway_completions": get_log()[boundary:]}
    print(out["path"], rps, out["summary"], "queue max", metrics["queued_max"], flush=True)
    return out


async def stream_check(lab, prompt, size):
    """Record visible output timing separately from the first hidden reasoning token."""
    events, visible = [], []
    first = None
    start = clock()
    body = {"messages": [{"role": "user", "content": prompt}], "max_tokens": size, "stream": True}
    async with lab.api.stream("POST", CHAT, headers=lab.headers[5], json=body) as response:
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                item = json.loads(line[5:])
                if item["type"] == "delta":
                    if first is None and item["text"].strip():
                        first = clock()
                    visible.append(item["text"])
                else:
                    events.append(item["type"])
    end = clock()
    count = 0
    if visible:
        tokens = await lab.model.post("/tokenize", json={"content": "".join(visible),
                                     "add_special": False, "parse_special": False})
        tokens.raise_for_status()
        count = len(tokens.json()["tokens"])
    return {"max_tokens": size, "status": response.status_code, "terminals": events,
            "delivered": bool(first and events == ["done"] and response.status_code == 200),
            "visible_retokenized": count, "wall_ms": round((end - start) * 1000, 1),
            "first_text_ms": round((first - start)*1000, 1) if first else None}


async def run(variant, lab):
    # The higher cap is a diagnostic only and never changes ordinary gateway defaults.
    if variant == "F-budget":
        return {"probes": await probe_set(lab, (1536,))}
    count, interval = lab.containment or (12, 2)
    low = await measure(lab, count, 1 / interval)
    if variant.startswith("A"):
        raw = await measure(lab, 30, 1.5, private=True)
        gateway = await measure(lab, 30, 1.5)
        return {"low": low, "raw_high": raw, "high": gateway}
    return {"low": low, "probes": await probe_set(lab, (200, 512))}


async def probe_set(lab, sizes):
    probes = []
    for size in sizes:
        for index in (0, 1, 2):
            boundary = len(get_log())
            entry = await stream_check(lab, lab.prompts[index], size)
            entry["prompt_index"] = index
            entry["completions"] = get_log()[boundary:]
            probes.append(entry)
    return probes
