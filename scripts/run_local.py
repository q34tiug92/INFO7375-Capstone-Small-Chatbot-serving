"""Start a temporary local stack, or run one smoke test and stop all children."""
import argparse
from contextlib import ExitStack, contextmanager
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time

import httpx

import local_auth
from local_services import local_dynamodb, local_redis

ROOT = local_auth.ROOT
HOST = "127.0.0.1"


def wait_ready(process, port):
    with httpx.Client(trust_env=False, timeout=1) as client:
        for _ in range(180):
            if process.poll() is not None:
                raise SystemExit(f"Service on {port} exited. Check .local/{port}.log")
            try:
                if client.get(f"http://{HOST}:{port}/health").status_code == 200:
                    return
            except (OSError, httpx.HTTPError):
                pass
            time.sleep(0.5)
    raise SystemExit(f"Service on {port} did not become ready. Check .local/{port}.log")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _inference_pools(env):
    """Split the existing slot and context budgets across local llama servers."""
    slots = int(env["INFERENCE_SLOTS"])
    context = int(env["INFERENCE_CTX"])
    dedicated = int(env.get("DEDICATED_LONG_SLOTS", "0"))
    if not 0 <= dedicated < slots:
        raise ValueError("DEDICATED_LONG_SLOTS must leave at least one regular slot")
    if context <= 0 or context % slots:
        raise ValueError("INFERENCE_CTX must divide evenly among inference slots")
    if env["INFERENCE_URL"] != f"http://{HOST}:8080":
        raise ValueError("INFERENCE_URL must point to the local server on port 8080")
    if dedicated:
        expected = f"http://{HOST}:8081"
        if env.setdefault("LONG_INFERENCE_URL", expected) != expected:
            raise ValueError("LONG_INFERENCE_URL must point to the local server on port 8081")
    elif env.get("LONG_INFERENCE_URL"):
        raise ValueError("LONG_INFERENCE_URL requires DEDICATED_LONG_SLOTS")
    gpu = env.get("SHORT_POOL_GPU", "")
    if gpu and (not dedicated or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*[0-9]", gpu)):
        raise ValueError("SHORT_POOL_GPU needs a split model and one device from llama-server --list-devices")
    per_slot = context // slots
    return [(port, count, count * per_slot, threads)
            for port, count, threads in ((8080, slots - dedicated, 4), (8081, dedicated, 2))
            if count]


def _warm_long_pool(probe, key, per_slot):
    # Preheat the prefill path with a synthetic prefix unrelated to the course logs.
    text = "Local startup check. Reply with OK. " + "word " * min(2800, per_slot - 128)
    start = time.monotonic()
    response = probe.post(
        f"http://{HOST}:8081/v1/chat/completions", timeout=120,
        headers={"Authorization": f"Bearer {key}"},
        json={"messages": [{"role": "user", "content": text}], "max_tokens": 8,
              "stream": False, "chat_template_kwargs": {"enable_thinking": False}},
    )
    response.raise_for_status()
    data = response.json()
    usage = data.get("usage") or {}
    inputs, outputs = usage.get("prompt_tokens"), usage.get("completion_tokens")
    choices = data.get("choices") or []
    content = choices[0]["message"].get("content") if choices else None
    if (not isinstance(content, str) or not content.strip()
            or type(inputs) is not int or inputs < 1 or type(outputs) is not int or outputs < 1):
        raise SystemExit("Long pool warmup failed: expected a visible reply and token counts")
    elapsed = round(time.monotonic() - start, 3)
    print(f"Long pool warmed in {elapsed}s, {inputs} input tokens, {outputs} output tokens", flush=True)
    return {"elapsed_s": elapsed, "input_tokens": inputs, "output_tokens": outputs}


@contextmanager
def stack(*, redis_url=None, inference_key=None, settings=None, on_model_ready=None, on_long_warmup=None):
    model = ROOT / "models" / "Qwen3.5-2B-Q4_K_M.gguf"
    if not model.is_file() or not shutil.which("llama-server"):
        raise SystemExit("Missing GGUF or llama-server. See RUNBOOK.md.")
    env = dict(os.environ, INFERENCE_URL=f"http://{HOST}:8080",
               LOCAL_JWKS_PATH=str(ROOT / ".local" / "public" / "jwks.json"),
               EXPOSE_DEBUG="false",
               EMIT_METRICS="false", ENABLE_THINKING="false",
               INFERENCE_SLOTS="4", INFERENCE_CTX="8192")
    env.update(settings or {})
    env["APP_ENV"] = "local"
    env.pop("LLAMA_API_KEY_FILE", None)
    pools = _inference_pools(env)
    for port in [8000] + [p[0] for p in pools]:
        try:
            with socket.socket() as sock:
                sock.bind((HOST, port))
        except OSError:
            raise SystemExit(f"Port {port} is busy. Existing services have been left alone.") from None

    local_auth.main()
    with ExitStack() as resources:
        def start(port, cmd, cwd=ROOT):
            log = resources.enter_context((ROOT / ".local" / f"{port}.log").open("wb"))
            proc = subprocess.Popen(
                cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            resources.callback(stop, proc)
            wait_ready(proc, port)
            print(f"Ready on {port}", flush=True)
            return proc

        env["DYNAMODB_LOCAL_URL"] = resources.enter_context(local_dynamodb())
        print("DynamoDB Local ready in Docker", flush=True)
        # The raw model port must not offer an unauthenticated shortcut.
        # This process-only secret is unrelated to the caller's access token.
        env["LLAMA_API_KEY"] = inference_key or secrets.token_urlsafe(32)
        with httpx.Client(trust_env=False) as probe:
            for port, slots, context, threads in pools:
                devices = []
                if env.get("SHORT_POOL_GPU"):
                    if port == 8080:
                        devices = ["--device", env["SHORT_POOL_GPU"], "--gpu-layers", "all"]
                    else:
                        cores = os.cpu_count() or 2
                        threads = max(1, min(8, cores // 2))
                        devices = ["--device", "none", "--gpu-layers", "0",
                                   "--threads-batch", str(max(1, min(12, cores // 2)))]
                inference = start(port, [
                    "llama-server", "--model", str(model), "--host", HOST, "--no-webui",
                    "--port", str(port), "--parallel", str(slots), "--ctx-size", str(context),
                    "--threads", str(threads), "--metrics", "--jinja", "--temp", "0.7",
                    "--top-p", "0.8", "--top-k", "20", "--min-p", "0.0", *devices,
                ])
                if probe.post(f"http://{HOST}:{port}/v1/chat/completions", json={}).status_code != 401:
                    raise SystemExit(f"llama-server on {port} did not enforce the private inference key")
                if on_model_ready:
                    on_model_ready(inference)
                if (port == 8081 and context // slots >= 1024
                        and env.get("LONG_POOL_WARMUP", "true").lower() != "false"):
                    warmup = _warm_long_pool(probe, env["LLAMA_API_KEY"], context // slots)
                    if on_long_warmup:
                        on_long_warmup(warmup)
        env["REDIS_URL"] = redis_url or resources.enter_context(local_redis())
        print("Redis ready in Docker", flush=True)
        yield start(8000, [sys.executable, "-B", "-m", "uvicorn", "main:app",
                           "--app-dir", "services/gateway", "--host", HOST, "--port", "8000"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--test", action="store_true", help="run live isolation checks and exit")
    parser.add_argument("--split-long", action="store_true",
                        help="give one of four 4096-token slots its own preheated server")
    parser.add_argument("--thinking", action="store_true", help="enable budgeted thinking in the gateway")
    parser.add_argument("--short-gpu", help="with --split-long, pin short requests to this GPU and long ones to CPU")
    args = parser.parse_args()
    settings = {}
    if args.split_long:
        settings.update(INFERENCE_CTX="16384", DEDICATED_LONG_SLOTS="1")
    if args.thinking:
        settings["ENABLE_THINKING"] = "true"
    if args.short_gpu:
        if not args.split_long:
            parser.error("--short-gpu requires --split-long")
        settings["SHORT_POOL_GPU"] = args.short_gpu
    with stack(settings=settings) as gateway:
        if args.test:
            result = subprocess.run([sys.executable, "-B", "scripts/test_local_isolation.py"], cwd=ROOT)
            return result.returncode
        print("Gateway http://127.0.0.1:8000. Ctrl+C stops the stack and clears in-memory history.",
              flush=True)
        return gateway.wait()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
