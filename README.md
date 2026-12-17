# INFO7375 Capstone Core · LLM Serving ("Design Claude")

This project serves Qwen3.5-2B (Q4_K_M GGUF) with llama.cpp and a FastAPI gateway.
Start with the [Git Bash setup for Windows](RUNBOOK.md#0-set-up-each-git-bash-terminal).
If the weights are already in `models/`, go straight to the [local checks](RUNBOOK.md#21-run-the-automated-checks).

> **Project status** — See [RUNBOOK §2](RUNBOOK.md#2-test-the-local-fastapi-gateway) for the authenticated gateway.
> The local version requires a signed access token, accepts one new user message per request,
> and stores complete turns in DynamoDB Local by verified owner and conversation ID.
> Docker Desktop runs both Redis and DynamoDB Local. The gateway meters requests,
> input tokens and generated tokens per owner. By default it admits one active
> request per owner and four across all owners sharing the same Redis namespace.
> The local gateway screens incoming messages and outgoing response chunks by default.
> See the [Scenario D comparison](measurements/local-safety/RESULTS.md) and [local test instructions](RUNBOOK.md#24-test-prompt-injection-and-safety-filters).
> The [local A, B, C, E and F measurements](measurements/local-break/RESULTS.md) include request outcomes,
> sampled model queues and limits of the local simulations. See [RUNBOOK §2.5](RUNBOOK.md#25-run-local-fault-experiments) to reproduce them.
> See the [local B and F retest](measurements/local-bf-20261216/RESULTS.md) for long-prompt admission,
> dedicated generation workers, and per-request thinking budgets. [Run these trials](RUNBOOK.md#retest-b-and-f-locally).
> [Full Docker instructions](RUNBOOK.md#23-run-all-four-services-in-docker) cover the tested four-container setup.
> [Runtime settings](RUNBOOK.md#26-configure-the-gateway-environment) select either local services or Cognito, DynamoDB and TLS Redis.
> The [CDK stack](cdk/stack.py) and AWS adapters have passed [offline checks](measurements/cdk/RESULTS.md).
> See [RUNBOOK §3](RUNBOOK.md#3-deploy-to-aws) for the model bucket, CloudFront URL,
> Cognito setup and verification steps. The [AWS smoke test](measurements/aws-smoke/RESULTS.md)
> verified Cognito machine authentication, JSON chat and SSE follow-up through CloudFront.
> The [AWS benchmark](measurements/aws-throughput/RESULTS.md) compares the single-request
> and four-request results with both local runs and examines rate-limit rejections.
> The [AWS fault experiments](measurements/aws-break/RESULTS.md) cover course scenarios A–F,
> including ALB timeouts, scale-out delay and the impact of thinking on visible replies.

From the project root with `.design` active, run `python -m pytest -q` for the 60 core cases,
`python -m pytest -q -m "not core"` for the other 219, or `python -m pytest -q --full` for all 279.
These [local regression tests](RUNBOOK.md#pytest-regression-tests) use Docker Redis and offline CDK synthesis.

## Architecture

```
Client ---- OAuth 2.0 ---- Cognito User Pool
   |
   | HTTPS 443 + access token
   v
CloudFront (*.cloudfront.net)
   |
   | VPC origin, HTTP :80
   v
Private ALB --> Gateway :8000 ----------> DynamoDB (conversation history)
                   |    |---------------> ElastiCache Redis (TLS, quotas and admission)
                   |
                   v
             Internal ALB :8080
                   |
                   v
             llama-server :8080 <--- shared volume <--- ModelFetcher <--- S3 GGUF
```

The stack exposes the API through the default CloudFront HTTPS domain in `ChatBaseUrl`.
Both ALBs and ECS tasks run in private subnets. No domain registration or ACM certificate
input is required. CloudFront forwards bearer tokens and disables caching for the API.
The model bucket stays outside the stack. See the [design](ARCHITECTURE.md) for the
security groups, service credentials and CloudWatch dashboard.

## Request path

1. Send a bearer access token with the `chat/send` scope. The gateway derives the owner
   from verified claims and ignores a client-supplied `user_id`.
2. Submit one new message. Omit `conversation_id` on the first turn. Use the returned
   ID to continue a conversation belonging to the same owner.
3. The gateway checks request rate, screens input, loads history, budgets tokens and
   reserves capacity through Redis before generation.
4. The model streams to the gateway for both JSON and SSE requests. Output is screened
   before delivery. Only complete, accepted turns are committed to DynamoDB.

```http
POST /v1/chat HTTP/1.1
Authorization: Bearer <access_token>
Content-Type: application/json

{"messages":[{"role":"user","content":"hi"}],"max_tokens":200,"stream":false}
```

A JSON response includes `text`, `conversation_id` and timing and usage data.
With `"stream": true`, the gateway sends server-sent events with `delta` chunks
and one terminal `done` or `error` event. Only `/health` is public without a token.
AWS disables debug routes.

## The one formula for this week

```
slots_needed          = arrival_rate x seconds_per_request
max_sustainable_rate  = slots / seconds_per_request
```

Apply the Week 4 connection pool rule to generation time. One request holds
one slot for its entire generation. On the CPU deployment, busy slots share
the same vCPUs, so adding slots can increase per-request latency. Measure
latency and aggregate throughput with [measure_throughput.py](scripts/measure_throughput.py).

## Comparison with Week 4

| Property | Week 4 Microservices | Capstone LLM Serving |
|---|---|---|
| Scarce resource | DB connections in a shared pool | Decode slots and vCPUs in llama-server |
| Cost of one request | ~10-100 ms of a connection | ~5-30 s of a slot (measure yours) |
| Example load test rates | 100/s collapse, 20/s containment | ~2/s collapse, ~0.3/s containment |
| Unit of rate limiting | Requests | Tokens (one request can be 50 or 5,000) |
| Primary instrument | Internal ALB latency per service | Slots busy vs queued, TTFT p99 |
| Timeout risk | Long timeouts hold connections | ALB idle timeout cuts silent responses |
| Cold start | Seconds (small image) | Model download + load before healthy |
| Failure that stays up but is wrong | Payment 402s | Safety filter bypass |

The bundled course files use [0.5 requests/s for collapse](load-test/load-test.yml#L19)
and [0.05 requests/s for containment](load-test/load-test-containment.yml#L19).
Use those rates when reproducing the recorded AWS experiments.

## Repo layout

```
cdk/                     CDK app, configuration, HTTPS, Cognito, data, services and monitoring
services/gateway/        FastAPI gateway, authorization, history, limits and safety
services/inference/      llama.cpp image and entrypoint
services/model_fetcher/  init container, S3 to task volume
scripts/seed.py          upload a local model to the external S3 bucket
scripts/measure_throughput.py  single-slot vs full-load tokens/s, Little's Law
scripts/break_scenarios.py  original course scenarios A–F and traffic generators for B, C and D
load-test/               original Artillery workloads and prompts.csv
scripts/break_local*.py  local adapters for the course failure scenarios
scripts/break_aws*.py    authenticated CloudFront experiments and metrics
compose.local.yml        authenticated four-container local application
tests/                   gateway, AWS adapter and CDK regression tests
measurements/            local and AWS experiment reports and data
RUNBOOK.md               Git Bash setup, offline checks, AWS deployment and teardown
```
