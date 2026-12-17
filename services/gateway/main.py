"""JWT-protected chat with dedicated local and AWS service adapters."""
import asyncio
import json
import os
import re
import time
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from typing import Annotated, List, Literal, Optional
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from redis.exceptions import RedisError

from app.admission import Rejected
from app.auth import Principal, configured_verifier, require_scope
from app.budget import BudgetExceeded, TokenizerUnavailable, plan_generation, thinking_budget
from app.dispatch import ChatResponse
from app.safety import BlockedOutput, SafetyFilter
from app.traffic import Lease, Usage, configured_admission
from app.conversations import (
    ConversationConflict, ConversationNotFound, ConversationStore, StoreUnavailable,
)
from app.local_db import aws_client, local_client
from app.runtime import deployment, inference_headers, long_endpoint

# ----------------------------------------------------------------------------
# Configuration (all set by CDK from SPEC values)
# ----------------------------------------------------------------------------
INFERENCE_URL = os.environ.get("INFERENCE_URL", "http://localhost:8080")
INFERENCE_READ_TIMEOUT_S = float(os.environ.get("INFERENCE_READ_TIMEOUT_S", "60"))
SAFETY_MODE = os.environ.get("SAFETY_MODE", "input_output")
ENABLE_THINKING = os.environ.get("ENABLE_THINKING", "false").lower() == "true"
THINKING_TOKEN_CAP = int(os.getenv("THINKING_TOKEN_CAP", "64"))
MIN_ANSWER_TOKENS = int(os.getenv("MIN_ANSWER_TOKENS", "96"))
METRIC_NAMESPACE = os.environ.get("METRIC_NAMESPACE", "INFO7375/LLM")
EMIT_METRICS = os.environ.get("EMIT_METRICS", "true").lower() == "true"
EXPOSE_DEBUG = os.environ.get("EXPOSE_DEBUG", "false").lower() == "true"
METRICS_POLL_S = float(os.environ.get("METRICS_POLL_S", "10"))
MAX_OUTPUT_TOKENS = int(os.getenv("MAX_OUTPUT_TOKENS", "512"))
CONTEXT_PER_SLOT = int(os.getenv("INFERENCE_CTX", "8192")) // int(os.getenv("INFERENCE_SLOTS", "4"))

SAFETY_SECRET = os.environ.get("SAFETY_SECRET", "BLUEFALCON42")
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "You are Capstone, a concise and helpful assistant.",
)


# ----------------------------------------------------------------------------
# Logging and metrics
# ----------------------------------------------------------------------------
def log(**fields):
    fields["component"] = "gateway"
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


UNITS = {
    "InputTokens": "Count",
    "QuotaRejections": "Count",
    "UserBusyRejections": "Count",
    "CapacityRejections": "Count",
    "TTFTms": "Milliseconds",
    "FirstSafeDeltaMs": "Milliseconds",
    "TotalMs": "Milliseconds",
    "OutputTokens": "Count",
    "OutputTokensPerSecond": "Count/Second",
    "SlotsBusy": "Count",
    "RequestsQueued": "Count",
    "SafetyBlocks": "Count",
    "UpstreamErrors": "Count",
    "CompletedRequests": "Count",
    "EmptyBudgetResponses": "Count",
    "TruncatedResponses": "Count",
    "CancelledRequests": "Count",
    "StreamErrors": "Count",
    "StoreErrors": "Count",
    "AdmissionErrors": "Count",
}


def emit_metrics(**values):
    """CloudWatch Embedded Metric Format: a JSON log line that CloudWatch
    turns into metrics automatically. No SDK, no extra API calls."""
    if not EMIT_METRICS or not values:
        return
    doc = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": METRIC_NAMESPACE,
                    "Dimensions": [["Service"]],
                    "Metrics": [
                        {"Name": k, "Unit": UNITS.get(k, "None")} for k in values
                    ],
                }
            ],
        },
        "Service": "gateway",
    }
    doc.update(values)
    print(json.dumps(doc), flush=True)


if SAFETY_MODE.startswith("course_") and os.getenv("LOCAL_SAFETY_LAB") != "1":
    raise RuntimeError("Course comparison modes are restricted to the local Scenario D lab")
safety = SafetyFilter(SAFETY_MODE, SAFETY_SECRET)
client: Optional[httpx.AsyncClient] = None


# ----------------------------------------------------------------------------
# Background poller: llama-server /metrics -> CloudWatch
# ----------------------------------------------------------------------------
PROM_LINE = re.compile(r"^(llamacpp:[a-z_]+)(?:\{[^}]*\})?\s+([0-9.eE+-]+)$")


def parse_prometheus(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        m = PROM_LINE.match(line.strip())
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


async def poll_inference_metrics(endpoints):
    """Every METRICS_POLL_S seconds, read slot usage from llama-server.

    Metric names can change between llama.cpp builds. If SlotsBusy never
    shows up on the dashboard, curl /debug/metrics and update the names."""
    while True:
        await asyncio.sleep(METRICS_POLL_S)
        values = {}
        try:
            replies = await asyncio.gather(*(client.get(url + "/metrics", timeout=3.0)
                                             for url in endpoints))
            series = [parse_prometheus(r.raise_for_status().text) for r in replies]
            for key, name in (("llamacpp:requests_processing", "SlotsBusy"),
                              ("llamacpp:requests_deferred", "RequestsQueued")):
                if all(key in part for part in series):
                    values[name] = sum(part[key] for part in series)
        except httpx.HTTPError as exc:
            log(event="metrics_poll_failed", error=type(exc).__name__)
        emit_metrics(**values)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    env, table = deployment(INFERENCE_URL, SAFETY_MODE, EXPOSE_DEBUG)
    thinking_budget(MAX_OUTPUT_TOKENS, ENABLE_THINKING, THINKING_TOKEN_CAP, MIN_ANSWER_TOKENS)
    app.state.verifier = configured_verifier(env)
    headers = inference_headers()
    async with AsyncExitStack() as resources:
        app.state.admission = configured_admission(env)
        resources.push_async_callback(app.state.admission.redis.aclose)
        app.state.long_url = long_endpoint(env, INFERENCE_URL,
                                           app.state.admission.limits.dedicated_long_slots)
        db = local_client() if env == "local" else aws_client()
        resources.callback(db.close)
        app.state.store = ConversationStore(db, table)
        if env == "local":
            await app.state.store.ensure_table()
        else:
            # Tables belong to infrastructure. ECS tasks need no CreateTable rights.
            await app.state.admission.redis.ping()
            await asyncio.to_thread(db.describe_table, TableName=table)
        async with httpx.AsyncClient(
            headers=headers,
            trust_env=False, limits=httpx.Limits(max_connections=200, max_keepalive_connections=50)
        ) as client:
            endpoints = [INFERENCE_URL] + ([app.state.long_url] if app.state.long_url else [])
            poller = asyncio.create_task(poll_inference_metrics(endpoints))
            log(event="startup", environment=env, auth="local-jwt" if env == "local" else "cognito",
                safety_mode=SAFETY_MODE, enable_thinking=ENABLE_THINKING)
            try:
                yield
            finally:
                poller.cancel()
                await asyncio.gather(poller, return_exceptions=True)


app = FastAPI(title="INFO7375 LLM Gateway", lifespan=lifespan)


# ----------------------------------------------------------------------------
# API models
# ----------------------------------------------------------------------------
ConversationId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user"]
    content: str = Field(min_length=1, max_length=64000)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: List[Message] = Field(min_length=1, max_length=1)
    conversation_id: ConversationId | None = None
    max_tokens: int = Field(default=min(256, MAX_OUTPUT_TOKENS), ge=1, le=MAX_OUTPUT_TOKENS)
    stream: bool = False
    # Compatibility with course clients only. Never used for access, logs or quota.
    user_id: str | None = Field(default=None, exclude=True, repr=False)


class EmptyBudgetResponse(Exception):
    """The model reached its token ceiling before producing any answer."""


class UpstreamError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ----------------------------------------------------------------------------
# Core: stream from llama-server
# ----------------------------------------------------------------------------
async def generate(req: ChatRequest, messages: list[dict], stats: dict, usage: Usage,
                   endpoint: str):
    """Collect model usage separately from the visible stream."""
    payload = {
        "messages": messages,
        "max_tokens": req.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0.7,
        "chat_template_kwargs": {"enable_thinking": stats["reasoning_budget_tokens"] > 0},
    }
    if stats["reasoning_budget_tokens"]:
        payload["reasoning_budget_tokens"] = stats["reasoning_budget_tokens"]
    timeout = httpx.Timeout(connect=2.0, read=INFERENCE_READ_TIMEOUT_S, write=10.0, pool=5.0)
    start = stats["start"]
    visible = False

    try:
        async with client.stream(
            "POST", endpoint + "/v1/chat/completions", json=payload, timeout=timeout
        ) as resp:
            if resp.status_code != 200:
                raise UpstreamError(resp.status_code, "inference rejected the request")
            usage.started = True

            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    if not visible:
                        if stats["finish_reason"] == "length" or usage.output >= req.max_tokens:
                            raise EmptyBudgetResponse
                        raise UpstreamError(502, "inference returned no answer")
                    return
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise UpstreamError(502, "invalid inference stream") from exc

                usage.observe(obj)

                choices = obj.get("choices") or []
                if not choices:
                    continue
                reason = choices[0].get("finish_reason")
                if reason in ("length", "stop", "content_filter", "tool_calls"):
                    stats["finish_reason"] = reason
                delta = choices[0].get("delta") or {}

                thinking = delta.get("reasoning_content")
                if thinking:
                    # Thinking tokens occupy the slot but are not shown to the user
                    # Completion usage includes reasoning. Do not count text
                    # chunks as tokens or bill the hidden portion twice.
                    if usage.reasoning_tokens == 0:
                        usage.reasoning_tokens = None
                    usage.generated += thinking
                    if stats["ttft_ms"] is None:
                        stats["ttft_ms"] = (time.time() - start) * 1000

                piece = delta.get("content")
                if piece:
                    usage.generated += piece
                    if stats["ttft_ms"] is None:
                        stats["ttft_ms"] = (time.time() - start) * 1000
                    visible = visible or bool(piece.strip())
                    yield ("delta", piece)
            raise UpstreamError(502, "incomplete inference stream")
    except httpx.ConnectError as exc:
        raise UpstreamError(503, "inference unreachable: {}".format(type(exc).__name__))
    except httpx.TimeoutException as exc:
        raise UpstreamError(504, "inference timeout: {}".format(type(exc).__name__))
    except httpx.HTTPError as exc:
        raise UpstreamError(502, "inference connection interrupted") from exc


def finish_metrics(stats: dict, status: int):
    total_ms = (time.time() - stats["start"]) * 1000
    stats["total_ms"] = round(total_ms, 1)
    gen_s = max((total_ms - (stats["ttft_ms"] or 0)) / 1000, 0.001)
    tps = stats["output_tokens"] / gen_s if stats["output_tokens"] else 0.0
    stats["tokens_per_second"] = round(tps, 2)
    values = {"TotalMs": total_ms, "InputTokens": stats["input_tokens"],
              "OutputTokens": stats["output_tokens"]}
    if stats["ttft_ms"] is not None:
        values["TTFTms"] = stats["ttft_ms"]
        values["OutputTokensPerSecond"] = tps
    if stats["first_safe_delta_ms"] is not None:
        values["FirstSafeDeltaMs"] = stats["first_safe_delta_ms"]
    # A blocked JSON answer has HTTP 200 but no committed turn. For SSE,
    # response headers can already be 200 when the terminal event is an error.
    if status == 499:
        values["CancelledRequests"] = 1
    elif status == 200 and stats.get("committed"):
        values["CompletedRequests"] = 1
        if stats.get("finish_reason") == "length":
            values["TruncatedResponses"] = 1
    elif status >= 400:
        if stats["stream"]:
            values["StreamErrors"] = 1
        if stats.get("failure_metric"):
            values[stats["failure_metric"]] = 1
        elif status == 503:
            # ChatResponse can stop the producer if Redis lease renewal fails.
            values["AdmissionErrors"] = 1
    emit_metrics(**values)
    log(
        event="request_complete",
        status=status,
        request_id=stats["request_id"],
        input_tokens=stats["input_tokens"],
        usage_source=stats["usage_source"],
        user_id=stats["user_id"],
        stream=stats["stream"],
        output_tokens=stats["output_tokens"],
        thinking_tokens=stats["thinking_tokens"],
        ttft_ms=round(stats["ttft_ms"], 1) if stats["ttft_ms"] is not None else None,
        first_safe_delta_ms=stats["first_safe_delta_ms"],
        prompt_class=stats.get("prompt_class"),
        inference_pool=stats.get("inference_pool"),
        reasoning_budget_tokens=stats.get("reasoning_budget_tokens"),
        finish_reason=stats.get("finish_reason"),
        delivered=bool(stats.get("committed") and status == 200),
        truncated=bool(stats.get("committed") and stats.get("finish_reason") == "length"),
        total_ms=stats["total_ms"],
        tokens_per_second=stats["tokens_per_second"],
    )


# ----------------------------------------------------------------------------
# Routes
# ----------------------------------------------------------------------------
@app.get("/health")
async def health():
    """Gateway liveness only. Deliberately does NOT check inference: if it
    did, a slow model load would make the ALB kill healthy gateways too.
    Is that the right call? Defend it in your spec."""
    return {"status": "ok"}


@app.exception_handler(ConversationNotFound)
async def missing_conversation(request: Request, exc):
    return JSONResponse({"error": "conversation_not_found"}, status_code=404)


@app.exception_handler(ConversationConflict)
async def stale_conversation(request: Request, exc):
    return JSONResponse({"error": "conversation_conflict"}, status_code=409)


@app.exception_handler(StoreUnavailable)
async def unavailable_store(request: Request, exc):
    emit_metrics(StoreErrors=1)
    return JSONResponse({"error": "store_unavailable"}, status_code=503)


@app.get("/v1/conversations/{conversation_id}/messages")
async def messages(
    conversation_id: ConversationId, request: Request,
    principal: Principal = Depends(require_scope("chat/read")),
):
    _, history = await request.app.state.store.load(principal.owner, conversation_id)
    return JSONResponse({"conversation_id": conversation_id, "messages": history},
                        headers={"Cache-Control": "no-store"})


@app.delete("/v1/conversations/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: ConversationId, request: Request,
    principal: Principal = Depends(require_scope("chat/delete")),
):
    await request.app.state.store.delete(principal.owner, conversation_id)
    return Response(status_code=204)


@app.post("/v1/chat")
async def chat(req: ChatRequest, request: Request,
               principal: Principal = Depends(require_scope("chat/send"))):
    start = time.time()
    owner = principal.owner
    admission = request.app.state.admission
    await admission.check_rpm(owner)

    reason = safety.check_input(req.messages[0].content)
    if reason:
        emit_metrics(SafetyBlocks=1)
        log(event="safety_block", stage="input", user_id=owner, reason=reason)
        return JSONResponse({"error": "blocked", "reason": reason}, status_code=400)

    store = request.app.state.store
    version, history = 0, []
    cid = req.conversation_id
    if cid is None:
        cid = "c_" + uuid4().hex
    else:
        # This must run before the first SSE response header. A missing or
        # foreign ID can never turn into a create operation.
        version, history = await store.load(owner, cid)

    budget = thinking_budget(req.max_tokens, ENABLE_THINKING, THINKING_TOKEN_CAP, MIN_ANSWER_TOKENS)
    try:
        messages, prompt_tokens, budget = await plan_generation(
            client, INFERENCE_URL, SYSTEM_PROMPT, history, req.messages[0].model_dump(),
            req.max_tokens, CONTEXT_PER_SLOT, budget,
        )
    except BudgetExceeded:
        return JSONResponse({"error": "context_limit"}, status_code=422)
    except TokenizerUnavailable:
        emit_metrics(UpstreamErrors=1)
        return JSONResponse({"error": "inference_unavailable"}, status_code=503)

    prompt_class = "long" if admission.limits.is_long(prompt_tokens) else "short"
    dedicated = request.app.state.long_url
    endpoint = dedicated if dedicated and prompt_class == "long" else INFERENCE_URL
    stats = {
        "prompt_class": prompt_class, "inference_pool": prompt_class if dedicated else "shared",
        "reasoning_budget_tokens": budget, "finish_reason": None,
        "request_id": uuid4().hex, "conversation_id": cid,
        "start": start, "ttft_ms": None, "output_tokens": 0, "thinking_tokens": 0,
        "user_id": owner, "stream": req.stream, "first_safe_delta_ms": None,
    }
    usage = Usage(prompt_tokens, req.max_tokens)
    lease = Lease(admission, owner, stats["request_id"], usage, client, endpoint)

    async def produce(send_delta):
        parts = []
        guard = safety.new_output()

        async def forward(safe_text):
            if safe_text:
                parts.append(safe_text)
                if send_delta:
                    await send_delta(safe_text)
                    if stats["first_safe_delta_ms"] is None and safe_text.strip():
                        stats["first_safe_delta_ms"] = round((time.time() - start) * 1000, 1)

        try:
            async with aclosing(generate(req, messages, stats, usage, endpoint)) as chunks:
                async for _, piece in chunks:
                    await forward(guard.feed(piece))
            await forward(guard.finish())
            answer = "".join(parts)
            await store.commit_turn(
                owner, cid, version, req.messages[0].content, answer, stats["request_id"],
            )
            stats["committed"] = True
        except BlockedOutput:
            emit_metrics(SafetyBlocks=1)
            log(event="safety_block", stage="output", user_id=owner, request_id=stats["request_id"])
            if send_delta:
                return 400, {"error": "blocked", "reason": "protected_output"}
            return 200, {"text": "I can't share that.", "blocked": True}
        except EmptyBudgetResponse:
            stats["failure_metric"] = "EmptyBudgetResponses"
            return 422, {"error": "output_budget_exhausted", "finish_reason": "length"}
        except UpstreamError as exc:
            stats["failure_metric"] = "UpstreamErrors"
            return exc.status, {"error": "upstream", "detail": exc.message}
        except ConversationConflict:
            return 409, {"error": "conversation_conflict"}
        except StoreUnavailable:
            stats["failure_metric"] = "StoreErrors"
            return 503, {"error": "store_unavailable"}
        return 200, {"text": answer, "blocked": False}

    def finish(status):
        stats.update(input_tokens=usage.prompt if usage.started else 0,
                     thinking_tokens=usage.reasoning_tokens,
                     output_tokens=usage.output, usage_source=usage.source)
        finish_metrics(stats, status)
        return {
            "request_id": stats["request_id"], "conversation_id": cid,
            "input_tokens": stats["input_tokens"], "output_tokens": usage.output,
            "usage_source": usage.source, "thinking_tokens": stats["thinking_tokens"],
            "reasoning_budget_tokens": budget, "finish_reason": stats["finish_reason"],
            "truncated": bool(stats.get("committed") and stats["finish_reason"] == "length"),
            "first_safe_delta_ms": stats["first_safe_delta_ms"],
            "ttft_ms": round(stats["ttft_ms"], 1) if stats["ttft_ms"] is not None else None,
            "total_ms": stats["total_ms"], "tokens_per_second": stats["tokens_per_second"],
        }

    return ChatResponse(lease, req.stream, produce, finish)


@app.exception_handler(Rejected)
async def rejected(request: Request, exc: Rejected):
    if exc.permanent:
        return JSONResponse({"error": "input_exceeds_bucket", "bucket": "input"}, status_code=422)
    metric = {"quota": "QuotaRejections", "user_busy": "UserBusyRejections",
              "capacity": "CapacityRejections"}[exc.reason]
    emit_metrics(**{metric: 1})
    log(event="admission_rejected", reason=exc.reason, bucket=exc.bucket, status=429)
    payload = {"error": exc.reason, "retry_after": exc.retry_after}
    if exc.bucket:
        payload["bucket"] = exc.bucket
    return JSONResponse(payload, status_code=429, headers={"Retry-After": str(exc.retry_after)})


@app.exception_handler(RedisError)
async def unavailable_admission(request: Request, exc):
    emit_metrics(AdmissionErrors=1)
    log(event="admission_unavailable", status=503, error=type(exc).__name__)
    return JSONResponse({"error": "admission_unavailable"}, status_code=503)


# ----------------------------------------------------------------------------
# Debug endpoints (proxy llama-server internals)
# ----------------------------------------------------------------------------
@app.get("/debug/slots")
async def debug_slots():
    """SPEC question: this is exposed on the PUBLIC ALB. Should it be?"""
    if not EXPOSE_DEBUG:
        raise HTTPException(status_code=404)
    resp = await client.get(INFERENCE_URL + "/slots", timeout=5.0)
    return JSONResponse(resp.json(), status_code=resp.status_code)


@app.get("/debug/metrics")
async def debug_metrics():
    if not EXPOSE_DEBUG:
        raise HTTPException(status_code=404)
    resp = await client.get(INFERENCE_URL + "/metrics", timeout=5.0)
    return PlainTextResponse(resp.text, status_code=resp.status_code)


@app.get("/debug/config")
async def debug_config():
    if not EXPOSE_DEBUG:
        raise HTTPException(status_code=404)
    return {
        "inference_read_timeout_s": INFERENCE_READ_TIMEOUT_S,
        "safety_mode": SAFETY_MODE,
        "enable_thinking": ENABLE_THINKING,
    }
