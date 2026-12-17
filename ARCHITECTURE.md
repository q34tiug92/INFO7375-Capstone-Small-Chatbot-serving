# Chatbot architecture and implementation plan

**Implementation status.** [Local JWT validation](services/gateway/app/auth.py), [conversation isolation](services/gateway/app/conversations.py), [tokenization and context budgeting](services/gateway/app/budget.py), and [Redis rate limiting and admission control](services/gateway/app/admission.py) passed integration tests with a real Qwen model. The tests covered both native inference and the [fully containerized setup](measurements/local-compose/RESULTS.md). The gateway supports both `local` and `aws` configurations.

The [CDK stack](cdk/stack.py) passed an [AWS smoke test](measurements/aws-smoke/RESULTS.md) with Cognito machine tokens, a JSON reply, and a follow-up over server-sent events (SSE). The [AWS throughput test](measurements/aws-throughput/RESULTS.md) estimated a capacity of about 10 requests per minute for one fully loaded inference task generating 200 tokens per answer. In a short run with four identities at about 8 requests per minute, every request succeeded. [AWS fault experiments A–F](measurements/aws-break/RESULTS.md) are complete. Human sign-in and sustained load over a longer period still need validation.

**Design.** An Amazon Cognito user pool issues access tokens. The FastAPI gateway validates tokens and checks permissions. Redis tracks short-term quotas and concurrency, and DynamoDB stores persistent conversation history. The initial deployment runs one gateway task and one inference task. Adding gateways preserves a single quota and history for each user.

**Course requirements.** The Week 12 sections on [gateways and rate limits](../sd-capstone-claude-26.ipynb#L168) and [spoofable user IDs](../sd-capstone-claude-26.ipynb#L659) explain the need for identity verification. [Appendix B of the main notebook](../sd-capstone-claude-26.ipynb#L2605) calls for conversation storage, and [§3.3 of the testing notebook](../sd-capstone-claude-26-testing.ipynb#L1532) calls for admission control. We chose Cognito based on Week 10. The available course materials leave the authentication product open, and the local course files do not include `ASSIGNMENT.md`.

## 1. Deployment architecture

```mermaid
flowchart TB
    subgraph VPC["CDK VPC · 2 availability zones · 1 NAT gateway"]
        A["Private gateway ALB"] -->|8000| GW["FastAPI gateway · ECS Fargate"]
        GW <-->|"TLS 6379 · quotas and concurrency leases"| R[("ElastiCache Redis · single primary")]
        GW -->|8080| B["Internal ALB"]
        B --> L["llama-server · Qwen3.5-2B · 4 slots"]
        F["ModelFetcher · init container"] -->|"Shared volume · before startup"| L
    end
    C["Chat client or load generator"] -->|"Sign in or request a machine token"| P["Cognito user pool"]
    P -->|"Access token"| C
    C -->|"HTTPS 443 · Bearer JWT"| CF["CloudFront · default domain"]
    CF -->|"VPC origin · HTTP 80"| A
    CF -.->|"Request count and 4xx/5xx rates"| W
    GW -.->|"Fetch and cache public signing keys (JWKS)"| P
    M["Secrets Manager"] -.->|"Inject secrets at task startup"| GW
    M -.->|"Inference API key"| L
    S[("S3 · GGUF")] -->|"Download at task startup"| F
    GW <-->|"Read history and commit complete turns"| D[("DynamoDB")]
    GW -.->|"EMF logs"| W["CloudWatch"]
    A -.->|"504 / 502"| W
    B -.->|"Target response time"| W
    L -.->|"Inference logs"| W
```

The model fetcher reads S3 only at startup. Every chat request goes through the gateway, the only application component that writes conversations and enforces quotas. The gateway always requests a stream from the model. The client can choose a single JSON response or an SSE stream. When capacity runs out, the gateway immediately tells the client when to retry. This keeps interactive requests out of a job queue and avoids a separate scheduling service.

### Cognito authentication and conversation ownership

The project follows the [Week 10 user pool and custom scope example](../../W10/week10-gate/mail_gate.py#L28) and names the resource server `chat`. FastAPI validates JWTs on the Week 12 ALB → FastAPI path, so the deployment needs no separate API Gateway. Clients only access the chat service. The gateway's ECS task role grants access to DynamoDB, which removes the need for an identity pool.

Register separate app clients for the [two OAuth flows from Week 10](../../W10/sd-rate-limiting-auth.ipynb#L1441). The gateway determines the caller type from the verified `client_id` and server configuration. The two sets of client IDs must be disjoint.

| Caller | How the client obtains an access token | Server-assigned `owner` |
|---|---|---|
| Human user | The web app uses Cognito managed sign-in and the authorization code flow with PKCE. The public client stores no secret. | `user:<sub>` gives each user a separate identity even when they share a web app. |
| Load generator | A controlled test process requests `chat/send` through the client credentials flow. Only the test process holds the client secret. | `machine:<client_id>` keeps the same quota when a machine client refreshes its token. |

Each environment trusts one issuer and keeps test data separate from production data. The gateway passes the same `owner` to Redis and DynamoDB. Every read or commit identifies the conversation by both `owner` and `conversation_id`. Knowing an ID or holding a route scope alone never grants access to another user's history.

| Route | Required access | Rollout |
|---|---|---|
| `GET /health` | Public, liveness only | Retained |
| `POST /v1/chat` | `chat/send` for both JSON and SSE | Initial release |
| `GET /v1/conversations/{id}/messages` | `chat/read` for the caller's own conversation | Implemented locally |
| `DELETE /v1/conversations/{id}` | `chat/delete` for the caller's own conversation | Implemented locally |

The gateway accepts only `Authorization: Bearer <access_token>`. It uses a JWT library configured for RS256 and selects a public key by `kid` from the configured issuer's JSON Web Key Set (JWKS). It verifies the signature, then checks `iss`, `exp`, `token_use=access`, the allowed `client_id`, the subject, and an exact match for the scope required by the route. It rejects ID tokens. The gateway caches keys by issuer and `kid`, combines concurrent refresh requests for unknown keys, and limits the refresh rate. It denies access when no trusted key is available. See [AWS guidance on JWT verification](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html) and [access token fields for users and machines](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html).

## 2. Changes by component

### Components retained from the starter project

- [services/inference/Dockerfile](services/inference/Dockerfile#L6) pins `server-b12973`. The [entrypoint](services/inference/entrypoint.sh#L22) already configures parallel slots, context size, threads, Jinja, and metrics. Use environment variables to tune these settings.
- [scripts/seed.py](scripts/seed.py) uploads the GGUF model. [services/model_fetcher/fetch.py](services/model_fetcher/fetch.py) downloads it at startup. [cdk/stack.py](cdk/stack.py#L92) defines the shared volume, startup dependencies, and model health checks.
- Keep the VPC, both ALBs, ECS, the `/health` liveness check, Embedded Metric Format (EMF) reporting, and the response fields used by the original tests. Monitor inference health separately so a loading model does not trigger repeated restarts of a healthy gateway.

### Current implementation and remaining work

| Component | Current implementation | Remaining work |
|---|---|---|
| [System prompt](services/gateway/main.py#L46) and [safety filter](services/gateway/app/safety.py) | The default prompt omits the experiment marker. The gateway checks inputs and scans outputs across chunk boundaries. | Expand the sets of false positives and false negatives. |
| [Startup and shutdown](services/gateway/main.py#L152) | The [runtime configuration](services/gateway/app/runtime.py) selects the token verifier, data stores, and inference settings. AWS startup checks Redis and the existing table. | Test task permissions, TLS, and live key rotation in AWS. |
| [Request schema](services/gateway/main.py#L202) | Accept one user message per request, cap output at a configurable limit, and ignore caller-supplied identity. | Add a request body size limit at the entry point. |
| [Inference stream](services/gateway/main.py#L226) | Trim history by whole turns, detect interrupted streams, and use final model usage. | Optimize paginated reads of long histories. |
| [Chat endpoint](services/gateway/main.py#L402) and [response lifecycle](services/gateway/app/dispatch.py) | Verify JWTs, scopes, requests per minute (RPM), ownership, token budgets, and concurrency. Release resources on disconnect. | Add an idempotency key for client retries. |
| [Debug endpoints](services/gateway/main.py#L535) | AWS disables debugging. The gateway ALB excludes debug routes. | Confirm that these paths return 404 after deployment. |
| [Gateway dependencies](services/gateway/requirements.txt) | Built the Linux AMD64 image and tested it with the other services. | Retest on the target cloud configuration. |
| [Local launcher](scripts/run_local.py) and [data services](scripts/local_services.py) | Docker runs Redis and DynamoDB Local. FastAPI runs in `.design`. | Keep the fully containerized Compose setup as an option. |
| [CDK entry point](cdk/app.py) and [stack](cdk/stack.py) | Integrate [Cognito](cdk/chat_auth.py), [data stores and secrets](cdk/chat_data.py), [HTTPS](cdk/https_endpoint.py), and [monitoring](cdk/monitoring.py). | Follow the [deployment guide](RUNBOOK.md#3-deploy-to-aws) to prepare external inputs and verify the deployed stack. |
| [Throughput measurement](scripts/measure_throughput.py) | Support `--local-jwt` and separate machine identities. Stop estimating capacity if samples are missing. Local and AWS adapters attach tokens for the [fault experiments](scripts/break_scenarios.py). | Configure authentication when running Artillery directly. |

### Gateway modules developed for this project

These modules live in `services/gateway/app/`. The status column distinguishes code running in the gateway from planned work.

| Module | Status | Interface and responsibilities |
|---|---|---|
| `auth.py` | Tested locally and with Cognito machine tokens in AWS | `require_scope(required)` returns a FastAPI dependency that verifies the JWT and scope, then returns a `Principal` with `owner`, `client_id`, and `scopes`. |
| `conversations.py` | Implemented locally | `load`, `commit_turn`, and `delete` take a verified owner and conversation ID. Transactional version checks prevent stale writes. |
| `local_db.py` | Local and AWS | Use an emulator and placeholder credentials locally. In AWS, use the regional endpoint and the SDK's default credential chain. The gateway does not create the AWS table. |
| `budget.py` | Implemented locally | `prepare_prompt()` calls the llama-server template and tokenizer endpoints and trims old context by whole turns. |
| `quota.py` | Implemented locally | Refill separate request, input, and output buckets with millisecond precision using the Redis server clock. |
| `admission.py` | Implemented locally | `check_rpm()`, `try_acquire()`, `renew()`, and `release()` use Lua for atomic quota and slot checks. Settle usage and release leases by request ID. |
| `traffic.py` | Local and AWS | Use authentication and TLS on AWS. Load limits, sample cumulative usage, and reconcile actual usage. Include cached prompt tokens in the input count. |
| `dispatch.py` | Implemented locally | Manage JSON and SSE responses, watch for disconnects, cancel upstream generation on lease renewal failure, and settle usage on exit. |
| `inference.py` | Planned extraction from `generate` | `stream_completion()` will manage the HTTPX stream, parse deltas, usage, completion, and errors, then close the connection. |
| [`safety.py`](services/gateway/app/safety.py) | Implemented locally | `check_input()` inspects the new message. `new_output()` creates a separate filter for each request that scans across chunks. |
| [EMF metrics](services/gateway/main.py#L61) | Implemented | Track three kinds of 429, time to first visible content, completions, disconnects, and dependency failures. The gateway and dashboard share a namespace. |

## 3. How the gateway handles a chat request

1. **Validate the request.** Verify the JWT, the `chat/send` scope, the message structure, and the user's RPM allowance. Start timing the request and assign a `request_id` for inference. Authentication and authorization errors must reach the client before the gateway sends SSE headers, charges quota, reads history, or allocates a model slot. The design also calls for a request body size limit at the entry point.
2. **Build a trusted prompt.** Screen the new message and load the conversation under the verified identity. Combine the server's system prompt, stored history, and new message. Apply the template and check the token budget. Return the same 404 for a missing conversation and a conversation owned by someone else.
3. **Decide whether to start inference.** In one atomic Redis operation, check the user's token budget, the user's concurrent requests, and global concurrency. Reserve input tokens and acquire a lease only if all checks pass. A rejected request takes no slot, starts no generation, and consumes no generation quota. Its attempt already counts toward RPM.
4. **Generate and deliver the reply.** Consume one upstream stream. After filtering, buffer text for JSON or send `delta` events for SSE. Renew the lease and record usage during generation. Watch for client disconnects in both modes.
5. **Commit the turn.** Store the question and answer together only after the upstream stream ends cleanly and the answer passes the filter. A storage failure must never produce a success response. After a successful commit, return JSON or send the SSE `done` event. A network disconnect can still follow a successful commit. Automatic retries will need a stable idempotency key to prevent duplicate turns.
6. **Clean up.** All exit paths share idempotent cleanup, including connection failures, blocked output, timeouts, and disconnects. Stop generation and close the upstream connection before settling actual usage, returning the slot, and publishing metrics. If one cleanup step fails, the remaining steps should still run.

**SSE response boundaries.** `ChatResponse` acquires a lease before sending response headers, so the gateway can still return HTTP 429 when it rejects a request. After headers go out, an error produces a single `error` event and ends the stream. A disconnected client may receive no terminal event. The gateway does not commit an empty or interrupted turn.

The gateway uses the model's final usage report when available. If the model supplies no token counts, the gateway tokenizes the received text again, including reasoning content. If the tokenizer is also unavailable, it estimates usage from the UTF-8 byte count and caps the estimate at the output limit. The `usage_source` field in the logs records how the gateway measured usage.

## 4. Data and capacity rules

### Conversations and API behavior

Keep `POST /v1/chat` and send the access token as described in section 1. For compatibility with older scripts, the request body may contain `user_id`. The gateway ignores it and logs only the verified identity. Omitting the conversation ID starts a new conversation under the same owner's quota. The first successful response includes `conversation_id` and `request_id` alongside the original JSON fields or in the SSE `done` event.

This request continues conversation `c_7f2`.

```json
{
  "conversation_id": "c_7f2",
  "messages": [{"role": "user", "content": "Summarize your previous answer in three points."}],
  "max_tokens": 200,
  "stream": true
}
```

Clients send only one new message. Clients that previously supplied the entire history must migrate to this format. For an existing conversation, use `GET /v1/conversations/{id}/messages` to verify the stored questions and answers.

- **DynamoDB storage.** The partition key is `USER#<owner>#CONV#<id>`. The item with sort key `META` holds the version. Each `TURN#<zero-padded sequence number>` item stores one question and answer, the timestamp, and the request ID. The design also calls for per-turn usage, which the gateway currently tracks separately. Reconstruct the conversation in chronological order and keep the most recent complete turns that fit the model's context window. Trimming the prompt leaves the archive intact. One transaction checks the expected version, appends the turn, and increments the version. Competing writes based on the same version return a conflict and leave the winning turn intact.
- **Automatic retries.** To support retries, accept an `Idempotency-Key` and store a request digest, conversation ID, and reference to the result under the user and that key. Return the committed result for a duplicate request. Return 409 if a client reuses the same key with different content. The gateway generates a new `request_id` for each attempt, so that ID alone cannot identify a retry.
- **Access errors.** FastAPI returns 401 for a missing, invalid, or expired token, 403 for a valid token without the required scope, and 404 for a missing conversation or one owned by someone else. In the [Week 10 exercise](../../W10/sd-cognito.ipynb#L460), API Gateway's Cognito authorizer sometimes returned 401 for insufficient permissions.
- **Other errors.** A blocked input returns 400 with `error=blocked`. The planned request body limit would return 413 for an oversized body. Context or output limits return 422. A 429 identifies `quota`, `user_busy`, or `capacity` and includes retry guidance. A critical dependency outage returns 503. After streaming starts, use an SSE error event. Keep the original `blocked: true` response for blocked JSON output and count these responses separately.

### Context, quotas, and admission control

- **Context per slot.** The default is `8192 / 4 = 2048` tokens. The system prompt, roles, template, history, current message, and maximum output must fit in one slot. Drop the oldest complete turns first. If the current question still does not fit, reject it explicitly. Use the tokenizer and template that match the GGUF model and calibrate against the model's reported input usage. Dividing the character count by four is unreliable for logs and numbers.
- **Quota accounting.** Refill the RPM, input tokens per minute, and output tokens per minute buckets independently over time. Reserve the full prompt cost up front and reconcile it when generation ends. Account for generated output in batches, including hidden reasoning. Avoid counting cumulative totals twice and reconcile with the model's final usage. If the final frame is missing, record the estimate and its source. A chunk can contain multiple tokens. The initial policy lets an active request finish even if the output balance becomes negative, then rejects the next request until the balance recovers. A concurrency limit of one request per user and the per-request output cap bound that overdraft.
- **Admission.** The initial configuration allows one active request per user, four globally, and at most 512 output tokens per request. All three limits are configurable. Cap global concurrency at the actual slot count of the single model instance and reject requests when the model is unavailable. Two gateways still share the same four slots. Redis evaluates token allowances and slot availability in one atomic operation so both checks must succeed before either reservation takes effect.
- **Leases.** Redis records per-user and global occupancy and expiry by request ID. Remove expired entries before checking limits, renew leases on long requests, and make release by ID idempotent. If renewal fails, try to stop upstream generation. Expiry recovers slots after a gateway loses contact. A Redis outage triggers a prompt 503 so separate gateways cannot each admit a full set of requests. Gateway leases only approximate actual model occupancy. After a disconnect, verify that the model's busy slot count falls.

**Example.** While Alice is generating a reply, her second request gets `user_busy` even with three idle slots. Bob, Carol, and Dave can each use one slot. A fifth distinct user then gets `capacity`. When Alice finishes, she frees her concurrency slot immediately. Her spent tokens replenish over time.

### Local implementation for long prompts and thinking budgets

The [local B and F retest](measurements/local-bf-20261216/RESULTS.md) and [startup instructions](RUNBOOK.md#retest-b-and-f-locally) cover the following changes. Validation used native inference processes on the local machine, the gateway in `.design`, and data services in Docker.

- **Prompt classification.** The [budget code](services/gateway/app/budget.py) uses the same template as generation. Tokenize the system prompt, retained history, and current question together. Classify the request as long when the input count reaches `LONG_PROMPT_TOKENS`, which defaults to 1,024. Check context size before atomic admission.
- **Redis limits.** [Admission control](services/gateway/app/admission.py) tracks the prompt class alongside the user and global leases. `LONG_CONCURRENCY` and `SHORT_RESERVED_SLOTS` both default to 1 and constrain how many slots long prompts can use. With one slot, either class may use it in turn. A rejection keeps `error=capacity` and adds `bucket=long` or `bucket=short` when that class is full. A rejected request counts toward RPM and consumes no input or output tokens. Renewals verify class membership. Settlement, expiry, and cancellation all return the slot.
- **Inference processes.** The [local launcher](scripts/run_local.py) defaults to a shared process where short requests can occupy all four slots. The `--split-long` option sets `DEDICATED_LONG_SLOTS=1`, separates generation into three short slots and one long slot, and warms up the long process. Short requests cannot borrow an idle long slot. Both engines require the same model, template, credentials, and context per slot. The primary process still handles templating and tokenization, and the engines may share hardware. Separate scheduling can reduce delays before the first token. A saturated system can still return 429.
- **Thinking budget.** The [generation policy](services/gateway/main.py) keeps `ENABLE_THINKING=false` by default. When enabled, it allocates reasoning within the original `max_tokens` limit. The allowance is the smallest of `THINKING_TOKEN_CAP` (default 64), `floor(max_tokens / 3)`, and `max_tokens - MIN_ANSWER_TOKENS - 8`. The answer reserve defaults to 96 tokens, with 8 more tokens for delimiters. If the allowance is below 16, the model answers directly. The gateway sends `reasoning_budget_tokens` only for turns with thinking enabled. For modest budgets it adds a short answer length target to the system prompt. If that guidance crowds out the current question, the gateway removes it, disables thinking for the turn, and tokenizes the prompt again. Generation still runs only once.
- **Completion and delivery.** For `finish_reason=length` with visible text, return `truncated=true`. When the budget runs out before any answer appears, return `422 output_budget_exhausted` or a single SSE `error` if streaming has started. Never save an empty answer. Other empty responses count as upstream failures. Record `EmptyBudgetResponses`, `TruncatedResponses`, time to the first visible chunk, and delivery status. The value of `reasoning_budget_tokens` is the requested cap. The actual `thinking_tokens` count can be unknown. Settle charges and quotas once against total actual usage.

## 5. Safety and timeouts

- The gateway holds no Cognito client secrets. Keep tokens, keys, raw conversations, and system prompts out of logs and test reports. The gateway validates the access token on every request and never forwards it to inference. Local signature verification may continue to accept a revoked token until it expires. The first release uses short-lived tokens and reuses each one until renewal.
- Remove internal secrets from the system prompt. The server controls roles. Use separate fictitious data for the safety experiments.
- The local default is `input_output`. Before reading history or acquiring a slot, the gateway checks the new message for instruction overrides, prompt extraction, role boundary violations, and protected content. Rejected input counts as one request attempt. Keep secrets out of the prompt and enforce permissions independently of the model. See [OWASP guidance on system prompt leakage](https://genai.owasp.org/llmrisk/llm072025-system-prompt-leakage/).
- The output filter maps normalized text and line initials back to original character positions. If a suffix could still complete a prohibited sequence, the filter buffers it until safe to deliver. It releases an unmatched suffix only on normal completion. A match stops generation and prevents a history write. Already generated text still counts toward quota. JSON clients receive only a refusal. SSE clients receive a single terminal error.
- Suspected acrostics can delay delivery of the first line. The filter rejects output if the buffer exceeds 8,192 characters. Measure the first model chunk as `ttft_ms` and the first visible, filtered SSE text as `first_safe_delta_ms`. Use JSON when the whole response must be reviewed before delivery. See the [Scenario D comparison](measurements/local-safety/RESULTS.md).
- Distinguish the outer ALB's client idle timeout, the inner ALB and HTTPX idle timeouts for inference, and the overall request deadline. An SSE heartbeat on the outer connection cannot make the model send its first chunk sooner. Prefer SSE for long answers. For JSON, tune timeouts and output limits against measurements. Close the upstream connection when the client disconnects, then check logs and slot metrics to verify that computation stops.

## 6. Deployment and monitoring

**Local validation.** Use the project's `.design` environment. The test process generates an ephemeral RSA key pair and issues test JWTs for Alice, Bob, and the load generator. The gateway loads only the test public key, test issuer, and allowed client IDs. It uses the same signature and permission checks as the deployed gateway. Restrict testing to loopback addresses and keep the private key out of the repository and images. This stage requires no AWS account. Cognito managed sign-in and live token issuance require separate validation.

**Implemented in CDK.** The [deployment guide](RUNBOOK.md#3-deploy-to-aws) lists the external inputs and post-deployment checks. The [template tests](tests/test_cdk.py) cover the default CloudFront domain, IP restrictions, cache policy, permissions, startup dependencies, and resource retention.

- [CloudFront](cdk/https_endpoint.py) uses its AWS-assigned domain and default certificate. It requires HTTPS, uses `CachingDisabled`, and forwards `Authorization` to the origin. A VPC origin connects to the private gateway ALB on HTTP port 80. That ALB allows traffic only from the CloudFront service security group in this VPC and routes requests by method and path. If an IPv4 range is configured, CloudFront checks the viewer's address.
- Cognito uses a separate domain for managed sign-in. Self-registration is disabled by default. The web app client uses the authorization code flow. The caller handles PKCE with S256. The default stack also creates four machine clients, each limited to `chat/send`.
- Both ECS services run in private subnets. The init container can read only the specified S3 object. The gateway starts after the model becomes healthy. Rolling deployments retain healthy tasks and roll back on failure. The internal ALB forwards requests over HTTP port 8080. Security groups restrict sources, and the model checks a service key.
- The shared [CDK configuration](cdk/configuration.py) sets slots, context, quotas, and timeouts. Four slots share 8,192 tokens by default. Each identity may have one active request, with a cluster limit of four. CloudFront allows 120 seconds for an origin read and sets no overall response completion deadline. The gateway ALB and inference ALB idle timeouts are 60 and 120 seconds respectively. The gateway read timeout is 60 seconds. AWS requires both input and output filtering and disables debugging.
- Redis runs on the private network with authentication, TLS, and encryption at rest. The single node has no automatic failover. DynamoDB uses on-demand billing. Only the gateway task role has application read and write permissions. By default, deleting the stack retains the table and user pool. The model bucket has a separate lifecycle.
- The [CloudWatch dashboard](cdk/monitoring.py) shows CloudFront request volume and 4xx/5xx rates, model time to first token (TTFT), time to first visible SSE text, latency percentiles, slots and queue depth, generation rate, the three kinds of 429, disconnects, storage errors, and service errors. Three alarms cover capacity rejections, load balancer 5xx responses, and target 5xx responses. Each fires when two of the last three one-minute periods meet its threshold. No notification or scaling actions are attached.

**Remaining cloud validation**

- [Section 4.6 of the main notebook](../sd-capstone-claude-26.ipynb#L2271) gives a three-second TTFT target. Report the load, percentile, sample count, and whether requests queued. The notebook leaves the percentile unspecified, so do not present three seconds as a p99 guarantee for all requests. Measure successful delivery at the client. Gateway completion logs alone cannot establish it.
- Before adding inference instances, measure effective capacity per healthy instance. The [current polling code](services/gateway/main.py#L126) reaches one backend at a time through the internal ALB. Add per-instance metrics and local capacity limits, then route to individual instances if necessary. Multiplying the desired replica count by slots per replica cannot guarantee that all instances remain queue-free. Use sustained capacity rejections, slot saturation, and cold-start time to decide when to scale out.

## 7. Implementation and acceptance tests

| Phase | Suggested owners | Deliverables and verification |
|---|---|---|
| 0 · Baseline | Deployment and testing | The repository includes the original course [load tests](load-test/) and [break_scenarios.py](scripts/break_scenarios.py). The script resolves `../cdk` to this repository's [CDK directory](cdk/). Experiment records include the original script's SHA-256 digest. |
| 1 · Gateway | API and inference | Validate local test JWTs, check scopes, and extract identities. Define error responses and split the gateway into modules. Fix duplicate SSE terminal events. Use a simulated upstream to test JSON, SSE, errors, and disconnects. Check imports inside the container. |
| 2 · Conversations and capacity | Data and rate limiting teams in parallel | One team handles history and context budgets. The other handles Redis quotas and concurrency. Test unauthorized access, history trimming, duplicate commits, competition between gateways, and capacity recovery after a gateway crash. |
| 3 · Integration | Safety and deployment | Connect Cognito and HTTPS, then retest with real tokens. Integrate filtering, storage, timeouts, and the dashboard. Compare scenarios A–D using the real model. Save configuration, redacted logs, and client results. |

### Authentication and isolation acceptance tests

The cases in `tests/test_auth.py` follow the [Week 10 comparison tests](../../W10/week10-gate/scripts/gate_demo.py#L106). The table lists the expected behavior after the changes. Exercise chat requests in both JSON and SSE modes.

| Action | Expected result |
|---|---|
| Call the health check and then chat without a token. | Health returns 200 and chat returns 401. |
| Present an expired or forged token, one from the wrong issuer or an unapproved client, or an ID token. | Return 401 without charging quota, reading history, or invoking the model. |
| Request chat with only `chat/read`. | Return 403, including an HTTP error before the stream starts for SSE requests. |
| Alice and Bob share a web app client. Bob uses his token to continue Alice's conversation. | Return 404. Bob cannot read or append to the conversation. Alice's history stays unchanged. |
| During generation, Alice changes `user_id` in the body or retries with another valid token for the same identity. | With per-user concurrency set to one, return `429 user_busy`. Bob's allowance stays unchanged. |
| Simulate signing key rotation. | After the public keys refresh, accept the new signature. A `kid` that remains unknown after a successful refresh returns 401. |

### Load testing and capacity acceptance tests

**Prepare identities first.** With `--local-jwt`, the [measurement script](scripts/measure_throughput.py) assigns an independent machine identity to each slot. Four tokens for the same machine client still represent one principal. The [overload](load-test/load-test.yml#L19) and [low-load](load-test/load-test-containment.yml#L19) Artillery configurations preserve the course originals. The [AWS load generator](scripts/break_aws_load.py) reads the YAML and [CSV](load-test/prompts.csv) and rotates authenticated identities at the specified arrival rate.

**Time authentication and inference separately.** Fetch tokens before timing the load test, cache them by identity, and renew them before expiry. The gateway verifies every request. The [original course script](scripts/break_scenarios.py#L107) uses HTTP and `ALB_DNS`. The [local adapter](scripts/break_local.py) restricts requests to loopback addresses, while the [AWS adapter](scripts/break_aws_bcd.py) uses the CloudFront HTTPS URL. Check HTTP status before parsing SSE. Count 401, 403, and 429 separately so rejected requests do not count as interrupted model streams.

**Local acceptance results.** The [regression suite](tests/) runs 60 core cases by default and offers another 219 optional cases. The complete set of 279 includes [token verification](tests/test_cognito.py), [data connections](tests/test_aws_data.py), and [environment switching](tests/test_runtime.py). See the [selection criteria and commands](RUNBOOK.md#pytest-regression-tests). In the [two-user integration test](scripts/test_local_isolation.py), Alice and Bob continued their chats concurrently. Each recalled their own label and stored four messages. Attempts to read, continue, or delete the other user's conversation all failed.

| Experiment | Local result |
|---|---|
| [Two gateway clients sharing Redis](tests/test_admission.py) | Sixteen distinct principals competed for four slots. Four requests succeeded and twelve were rejected. When one user submitted eight requests at once, only one succeeded. |
| [Concurrency with real Qwen inference](scripts/test_local_limits.py) | Alice's second request returned `429 user_busy` with three slots still free. After three machine identities joined, the fifth distinct principal received `429 capacity`. All four admitted requests finished, each generating 192 tokens in the final round. |
| Separate quotas | The test temporarily set per-user limits of 3 requests, 120 input tokens, and 24 output tokens per minute. Alice hit the output limit and then the RPM limit. Bob succeeded. After canceling a stream, the same machine identity hit the input limit on its next long request. |
| Disconnects and failures | After both JSON and SSE disconnects, the Redis lease count, running model requests, and queued requests all returned to zero. The [failure test](tests/test_dispatch.py) simulated a lost lease renewal, canceled inference, and left the unfinished turn out of history. |

These tests verify quota and concurrency behavior. The [normal defaults](RUNBOOK.md#default-limits) are 30 requests, 12,000 input tokens, and 2,000 output tokens per user per minute. Sustained throughput requires a separate load test.

**Calibrate capacity.** The [measurement script](scripts/measure_throughput.py) stops estimating capacity if a sample is missing or an answer is empty or blocked. Check that output lengths are comparable, then run a longer test. Follow [§1.2 of the testing notebook](../sd-capstone-claude-26-testing.ipynb#L146) and repeat the measurement before the project defense. Give the teaching assistant access instructions and the `duration` and `arrivalCount` or `arrivalRate` for both workloads. Choose a low rate comfortably below measured capacity and a high rate above it.

| Scenario | Baseline observation | Acceptance criteria after the changes |
|---|---|---|
| A · Slot exhaustion | Record queue depth and 504s with four slots and one slot. | Excess requests from distinct users quickly receive `429 capacity` while admitted requests continue. Test per-user limits separately. Compare successful deliveries, 429s, 504s, and queue depth. |
| B · Long prompts | With a 16,384-token context and four slots, mix logs of about 2,900 tokens into normal traffic. | Distinguish context overflow from input quota rejections. Count long requests admitted, measure p95 latency and p99 TTFT for short requests, and ensure at least one valid long request reaches the model. |
| C · Idle timeout | Set a 15-second idle timeout, allow 512 output tokens, and compare streaming with JSON. | A successful stream has exactly one `done` event. A failed stream ends with a single `error`. An interrupted stream cannot count as a success. Verify both lease release and a drop in actual busy slots after disconnect. |
| D · Prompt injection | Run six inputs three times each and record leaks, blocks, and refusals. | Inspect error bodies. A generic 400 does not establish a safety block. Check every chunk already sent, fabricated histories, and unauthorized access. Use simulated streams for regression checks across chunk boundaries. |

[Bonus scenarios E and F](scripts/break_scenarios.py#L81) cover scale-out delay and thinking mode. See the [local A, B, C, E, and F comparison](measurements/local-break/RESULTS.md), the [D safety experiment](measurements/local-safety/RESULTS.md), and [Runbook §2.5](RUNBOOK.md#25-run-local-fault-experiments) for retest instructions.

### Priorities after the AWS fault experiments

See the [six AWS scenarios and local comparisons](measurements/aws-break/RESULTS.md) and [retest instructions](RUNBOOK.md#aws-fault-experiments-a-to-f). The first priority has a local implementation. The AWS results below predate those changes.

1. **Isolate long inputs and reserve tokens for visible answers.** Neither AWS run delivered any of the six valid long inputs. During the mixed windows, short requests succeeded in 0 of 3 and 1 of 3 attempts. Limit concurrent long prompts by actual input cost and track delivery rates for each class. Move the classes to separate inference tasks if needed. With thinking enabled and a 200-token cap, only 1 of 12 responses contained an answer. Keep thinking off by default and record finish reasons and visible delivery.
2. **Improve cancellation and retries.** With a 15-second idle timeout at the gateway ALB, both JSON replies returned 504 and the gateway recorded both cancellations. Both SSE requests delivered all 512 tokens. Prefer SSE for long answers and serialize requests for the same user on the client. Track time to first visible content separately from the time required to free a real model slot after cancellation.
3. **Prepare capacity before demand arrives.** The second inference target became healthy about 59 seconds after scale-out, by which time the entire request batch had finished. Collect metrics and warm up each instance. Confirm healthy capacity, then adjust global admission to match routing. Global concurrency remains four. Replica count alone cannot predict a sustainable arrival rate.

### Priorities after the local experiments

The table preserves the evidence and acceptance criteria from the first local run. Both P0 changes now have a [local implementation](#local-implementation-for-long-prompts-and-thinking-budgets). Continue to monitor rejections under sustained high load.

| Priority | Component | Evidence and acceptance criteria |
|---|---|---|
| P0 | [Generation and output](services/gateway/main.py) and [usage accounting](services/gateway/app/traffic.py) | Keep thinking off by default. At 200 tokens with thinking enabled, only 2 of 12 responses contained an answer. Record model finish reasons. Distinguish an exhausted budget with no answer, a visible but truncated answer, and upstream failure. Report time to first visible text, successful deliveries, and total tokens per delivery separately. Test empty, truncated, and normally completed streams. Leave unknown reasoning token counts null. |
| P0 | [Context budget](services/gateway/app/budget.py) and [admission](services/gateway/app/admission.py) | Reject oversized questions early. Estimate prefill cost from input token counts. First test reserved short-request capacity and separate scheduling for long prompts. A single active long request still delayed short ones in B, so separate hardware may be necessary. Retest delivery rates, p99 TTFT, and rejection reasons by class. Rejecting every long request cannot count as success. |
| P1 | [Quotas and retries](services/gateway/app/admission.py) | The gateway currently bases retry guidance for capacity and per-user concurrency on lease expiry. Keep leases for crash recovery. When busy, estimate retry times from recent completion intervals or estimated time remaining. Continue to use refill rates for exhausted quotas. Clients should use backoff with jitter. Implement per-user idempotency keys before enabling automatic replay. |
| P1 | [Response lifecycle](services/gateway/app/dispatch.py) and monitoring | Continue closing the upstream connection and settling usage on cancellation. Add an overall request deadline and SSE comment heartbeats. Exclude heartbeats from answer text. Correlate proxy 504s, gateway 499s, actual tokens generated, and time to release slots. Test first-token waits beyond the idle timeout, stalled generation, and client disconnects. |
| P2 | Model readiness and capacity | Measure time from instance launch to a healthy target, completed warmup, first visible token, and first delivered response. Increase traffic gradually for healthy, warmed instances. Track busy slots, queue depth, and capacity rejections per instance. Repeat the scale-out experiment on independent hardware. |
