"""Redis configuration and accounting for a single inference request."""
import asyncio
from dataclasses import dataclass
import os
import re
from urllib.parse import urlsplit

import httpx
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from .admission import Admission, Limits
from .budget import TokenizerUnavailable, count_output


def _redis_client(environment: str) -> Redis:
    # Retrying a timed-out charge can double-count an attempt.
    options = dict(decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5,
                   retry=Retry(NoBackoff(), 0))
    if environment == "local":
        url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
        parts = urlsplit(url)
        if parts.scheme != "redis" or parts.hostname not in {"127.0.0.1", "localhost", "redis"} or parts.query:
            raise RuntimeError("REDIS_URL must point to local Redis")
        return Redis.from_url(url, **options)
    if environment != "aws":
        raise RuntimeError("Unknown Redis environment")

    # Admission scripts update user and global keys together. Use a single
    # primary endpoint with cluster mode disabled. Do not allow URL parameters
    # to override TLS settings or embed the password in the endpoint.
    url = os.getenv("REDIS_URL", "")
    match = re.fullmatch(r"rediss://((?:[a-zA-Z0-9-]+\.)+[a-zA-Z]+):6379/0", url)
    if not match or match[1].lower().endswith(".localhost"):
        raise RuntimeError("AWS REDIS_URL must be rediss://<primary DNS name>:6379/0")
    password = os.getenv("REDIS_PASSWORD", "")
    if not password.strip():
        raise RuntimeError("REDIS_PASSWORD is required in AWS mode")
    return Redis(host=match[1], port=6379, db=0, username=os.getenv("REDIS_USERNAME") or None,
                 password=password, ssl=True, ssl_cert_reqs="required", ssl_check_hostname=True,
                 **options)


def configured_admission(environment: str = "local") -> Admission:
    slots = int(os.getenv("INFERENCE_SLOTS", "4"))
    limits = Limits(
        rpm=int(os.getenv("USER_RPM", "30")),
        input_tpm=int(os.getenv("USER_INPUT_TPM", "12000")),
        output_tpm=int(os.getenv("USER_OUTPUT_TPM", "2000")),
        user_limit=int(os.getenv("USER_CONCURRENCY", "1")),
        global_limit=min(slots, int(os.getenv("GLOBAL_CONCURRENCY", str(slots)))),
        lease_ms=int(os.getenv("LEASE_MS", "15000")),
        long_prompt_tokens=int(os.getenv("LONG_PROMPT_TOKENS", "1024")),
        long_limit=int(os.getenv("LONG_CONCURRENCY", "1")),
        short_reserve=int(os.getenv("SHORT_RESERVED_SLOTS", "1")),
        dedicated_long_slots=int(os.getenv("DEDICATED_LONG_SLOTS", "0")),
    )
    if limits.lease_ms < 1000:
        raise ValueError("LEASE_MS must allow at least 1000 ms for renewal")
    return Admission(_redis_client(environment), limits, os.getenv("REDIS_PREFIX", f"info7375:{environment}"))


@dataclass
class Usage:
    prompt: int
    max_tokens: int
    started: bool = False
    generated: str = ""
    output: int = 0
    source: str = "none"
    reasoning_tokens: int | None = 0

    def observe(self, obj: dict):
        usage = obj.get("usage") or {}
        timings = obj.get("timings") or {}
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if reasoning is not None:
            self.reasoning_tokens = max(0, int(reasoning))
        if usage.get("prompt_tokens") is not None:
            # timings.prompt_n alone excludes tokens reused from the KV cache.
            self.prompt = max(0, int(usage["prompt_tokens"]))
        if usage.get("completion_tokens") is not None:
            self.output = max(0, int(usage["completion_tokens"]))
            self.source = "usage"
        elif self.source != "usage" and timings.get("predicted_n") is not None:
            self.output = max(0, int(timings["predicted_n"]))
            self.source = "timings"

    async def sample(self, client: httpx.AsyncClient, base_url: str, timeout: float):
        """Re-tokenize cumulative visible and reasoning text, never count SSE frames."""
        if self.source in ("usage", "timings") or not self.generated:
            return
        text = self.generated
        try:
            count = await asyncio.wait_for(count_output(client, base_url, text), timeout)
            source = "retokenized"
        except (TokenizerUnavailable, asyncio.TimeoutError):
            # No model usage and the tokenizer is down. Use a conservative
            # byte upper bound for this byte-level BPE, capped by max_tokens.
            count = len(text.encode("utf-8"))
            source = "byte_bound"
        if self.source not in ("usage", "timings"):
            self.output = min(self.max_tokens, count)
            self.source = source


@dataclass
class Lease:
    admission: Admission
    owner: str
    request_id: str
    usage: Usage
    client: httpx.AsyncClient
    base_url: str

    async def maintain(self):
        interval = min(1.0, self.admission.limits.lease_ms / 4000)
        sampled = 0
        while True:
            await asyncio.sleep(interval)
            size = len(self.usage.generated)
            if size != sampled:
                await self.usage.sample(self.client, self.base_url, interval)
                sampled = size
            await self.admission.renew(self.owner, self.request_id, self.usage.output)

    async def settle(self):
        await self.usage.sample(self.client, self.base_url, 0.5)
        # Refund a connection failure or a rejection before inference started.
        await self.admission.release(
            self.owner, self.request_id,
            self.usage.prompt if self.usage.started else 0, self.usage.output,
        )
