"""Scenario E: start a second local inference process under bounded load.

Both replicas share hardware and an already downloaded GGUF. This measures
process readiness and traffic handoff, excluding cloud provisioning/downloads.
"""
import asyncio
import ctypes
import os
import secrets
import socket
import subprocess
import time

import httpx

from run_local import HOST, ROOT, stop

WINDOW_S, SCALE_AT_S, RPS, MAX_PENDING = 60, 30, 1.5, 12
MODEL = ROOT / "models" / "Qwen3.5-2B-Q4_K_M.gguf"
CHAT = "/v1/chat/completions"


def _check_memory():
    """Avoid starting another model if the Windows host is nearly out of memory."""
    if os.name == "nt":
        class Memory(ctypes.Structure):
            _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("physical", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("limit", ctypes.c_uint64), ("headroom", ctypes.c_uint64),
                        ("unused", ctypes.c_uint64 * 3)]

        mem = Memory()
        mem.size = ctypes.sizeof(mem)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            if mem.available < 512 * 1024**2 or mem.headroom < MODEL.stat().st_size + 1024**3:
                raise RuntimeError("Insufficient memory for a second local model")


async def _sample(client, replica, elapsed, samples):
    try:
        response = await client.get("/metrics", timeout=2)
        response.raise_for_status()
        values = {line.split()[0]: int(float(line.split()[-1]))
                  for line in response.text.splitlines()
                  if line.startswith(("llamacpp:requests_processing ", "llamacpp:requests_deferred "))}
        samples.append(dict(at_s=elapsed(), replica=replica,
                            busy=values["llamacpp:requests_processing"],
                            queued=values["llamacpp:requests_deferred"]))
    except (httpx.HTTPError, KeyError, ValueError):
        samples.append(dict(at_s=elapsed(), replica=replica, error="metrics_unavailable"))


async def run(teacher, key, prompts):
    """Requires the primary 4-slot local stack started by run_local.stack."""
    if not key or not prompts or HOST != "127.0.0.1" or not MODEL.is_file():
        raise ValueError("A private loopback model, test key and prompt list are required")
    second_key = secrets.token_urlsafe(32)
    child = None
    started = healthy = ready = None
    pending = {1: 0, 2: 0}
    records, samples = [], []

    def server(port, secret):
        return httpx.AsyncClient(base_url=f"http://{HOST}:{port}", timeout=45, trust_env=False,
                                 headers={"Authorization": f"Bearer {secret}"})

    async with server(8080, key) as first:
        # Only add a backend once it is healthy and enforces authentication.
        live = {1: first}
        start = time.monotonic()

        def elapsed():
            return round(time.monotonic() - start, 4)

        async def scale():
            nonlocal child, started, healthy, ready
            await asyncio.sleep(max(0, SCALE_AT_S - elapsed()))
            _check_memory()
            with socket.socket() as sock:
                sock.bind((HOST, 0))
                port = sock.getsockname()[1]
            started = elapsed()
            child = subprocess.Popen([
                "llama-server", "--model", str(MODEL), "--host", HOST, "--no-webui",
                "--port", str(port), "--parallel", "4", "--ctx-size", "8192",
                "--threads", "4", "--metrics", "--jinja", "--temp", "0.7",
                "--top-p", "0.8", "--top-k", "20", "--min-p", "0.0",
            ], cwd=ROOT, env=dict(os.environ, LLAMA_API_KEY=second_key),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            async with httpx.AsyncClient(base_url=f"http://{HOST}:{port}", timeout=1, trust_env=False) as probe:
                async with asyncio.timeout(30):
                    while True:
                        if child.poll() is not None:
                            raise RuntimeError("Second llama-server exited during startup")
                        try:
                            if (await probe.get("/health", timeout=0.25)).status_code == 200:
                                healthy = elapsed()
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.1)
                if (await probe.post(CHAT, json={})).status_code != 401:
                    raise RuntimeError("Second model did not enforce authentication")
            live[2] = server(port, second_key)
            ready = elapsed()

        async def chat(i, replica):
            record = dict(index=i, replica=replica, sent_s=elapsed())
            records.append(record)
            try:
                body = {"messages": [{"role": "user", "content": prompts[i % len(prompts)]}],
                        "max_tokens": 200, "stream": False, "temperature": 0.7,
                        "chat_template_kwargs": {"enable_thinking": False}}
                response = await live[replica].post(CHAT, json=body)
                record["status"] = response.status_code
                if response.status_code == 200:
                    data = response.json()
                    record["tokens"] = data["usage"]["completion_tokens"]
                    record["ok"] = bool(data["choices"][0]["message"]["content"].strip()
                                        and record["tokens"] > 0)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                record["error"] = type(exc).__name__
            finally:
                pending[replica] -= 1
                record["done_s"] = elapsed()

        async def monitor():
            while elapsed() < WINDOW_S or sum(pending.values()):
                await asyncio.gather(*(_sample(c, n, elapsed, samples) for n, c in live.items()))
                await asyncio.sleep(0.5)

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(scale())
                group.create_task(monitor())
                for i in range(int(WINDOW_S * RPS)):
                    await asyncio.sleep(max(0, i / RPS - elapsed()))
                    if sum(pending.values()) >= MAX_PENDING:
                        records.append(dict(index=i, skipped_s=elapsed(), error="driver_cap"))
                        continue
                    replica = min(live, key=pending.get)
                    pending[replica] += 1
                    group.create_task(chat(i, replica))
        finally:
            if child is not None:
                stop(child)
            if 2 in live:
                await live[2].aclose()

    second_ok = [r for r in records if r.get("replica") == 2 and r.get("ok")]
    first_done = min((r["done_s"] for r in second_ok), default=None)
    return dict(title=teacher.SCENARIOS["E"]["title"], model_source="cached_local_gguf",
                path="loopback_inference_only", routing="least_outstanding", shared_hardware=True,
                offered_rps=RPS, window_s=WINDOW_S, max_pending=MAX_PENDING, max_tokens=200,
                started_s=started, healthy_s=healthy, ready_s=ready,
                startup_to_healthy_s=round(healthy - started, 4),
                startup_to_first_success_s=round(first_done - started, 4) if first_done else None,
                completed_by_replica={str(n): sum(1 for r in records if r.get("replica") == n
                                                 and r.get("ok")) for n in (1, 2)},
                skipped=sum(r.get("error") == "driver_cap" for r in records),
                records=records, samples=samples)
