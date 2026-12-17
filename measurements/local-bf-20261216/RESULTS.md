# Local retest of long-prompt isolation in B and the thinking budget in F

2026-12-16 · Windows · Shared `.design` environment · Native llama-server build 13132 · Qwen3.5-2B-Q4_K_M · Redis and DynamoDB Local in Docker

**Recommendation.** When serving log analysis and chat together, use `--split-long` to start a separate, prewarmed process for long requests. Add `--thinking` when reasoning is needed. At the course arrival rate, B delivered all 12 short and 6 long requests. With thinking enabled in the final implementation of F, all 24 non-streaming and 12 streaming requests across two arrival rates produced visible text and stopped naturally. Under high load in B, the gateway still rejected some short requests for lack of capacity.

## Measurement method

- The SHA-256 of the [instructor's script](../../scripts/break_scenarios.py) matched the earlier local baseline and every record in this retest. The [local runner](../../scripts/break_local.py) called the original `run_b()` with adaptations limited to the local URL, JWTs, and timing. The original script defines only settings and steps for F. We used `enable_thinking=true` and the [local replay driver](../../scripts/break_local_load.py) to read the [course CSV](../../load-test/prompts.csv) in order. All experiments ran locally, with no AWS deployment.
- The [low-load YAML](../../load-test/load-test-containment.yml) specifies 12 requests over 240 seconds. The comparison group used the faster schedule from the earlier local experiment. All short requests in the main trial had a 200-token output limit. We allowed 1 active request per user and at most 4 overall. The gateway used JWTs, Redis, conversation storage, and both input and output filters.
- We calculated latency percentiles by nearest rank, counting only unblocked responses with visible text. SSE also required exactly one `done` event. The client recorded when it first received nonempty text. For JSON, the gateway measured time to first token (TTFT), while the client could read the answer only after the full response arrived. We sampled busy model slots and queue depth about every 0.2 seconds, so brief peaks may be missing. All counts exclude warm-ups and separate boundary checks.
- See the [implementation notes](../../ARCHITECTURE.md#local-implementation-for-long-prompts-and-thinking-budgets) and [retest commands](../../RUNBOOK.md#retest-b-and-f-locally). Files in this directory's root document intermediate comparisons. The `final/` directory contains accelerated local retests, and `course/` contains final checks at the original YAML rate. Records contain only statistics, configuration, status, and timings.

## B · Long prompts and short requests

### Course arrival rate

The [per-request data at the course rate](course/B-split.json) came from 4 slots with a total context of 16384 tokens, or 4096 tokens per slot. As specified in the YAML, we sent a short question every 20 seconds with an output cap of 200 tokens. At second 30, the instructor's `run_b()` started sending a 150-line log every 10 seconds under a separate identity. Each log used a different prefix and an output cap of 64 tokens. The short questions sent around seconds 40, 60, and 80 overlapped with log processing. The table groups requests by start time.

| Requests | Visible answers | TTFT P99 | Full response P95 |
|---|---:|---:|---:|
| Short, before log injection | 2/2 | 481 ms | 1.99 s |
| Short, during log injection | 3/3 | 440 ms | 2.88 s |
| Short, after log injection | 7/7 | 428 ms | 1.94 s |
| Long | 6/6 | 1036 ms | 2.07 s |

All 18 main requests succeeded. We observed no 429 responses, timeouts, or model queue. Full responses for the three short requests during log injection still took longer than before injection. For samples this small, P99 is simply the highest observed value in the group.

### Comparison at the earlier local high-load rate

Following the [earlier local experiment](../local-break/RESULTS.md), we sent 1 short question per second for 30 seconds, then continued for another 60 seconds while adding logs from the instructor's script. The table compares only the mixed period, with 60 short requests and 6 long requests. Both shared and split configurations used 4 slots in total, with thinking off.

| Configuration | Short requests delivered | Short TTFT P99 | Short full response P95 | Long requests delivered |
|---|---:|---:|---:|---:|
| [Previous version, first run](../local-break/B.json) | 40/60 | 19364 ms | 2.96 s | 4/6 |
| [Previous version, long-prompt warm-up](../local-break/B-warm.json) | 54/60 | 488 ms | 3.68 s | 6/6 |
| [Current version, 4 shared slots](B.json) | 55/60 | 388 ms | 3.34 s | 6/6 |
| [Current version, 3+1 slots, cold long pool](B-split.json) | 56/60 | 198 ms | 3.28 s | 4/6 |
| [Current version, 3+1 slots, prewarmed long pool](final/B-split.json) | 54/60 | 175 ms | 3.66 s | 6/6 |
| [Current version, 3+1 slots, prewarmed long pool, repeated log](final/B-split-cache.json) | 55/60 | 206 ms | 3.25 s | 6/6 |
| [GPU for short requests, CPU for long requests](final/B-hybrid.json) | 48/60 | 430 ms | 3.83 s | 3/6 |
| [GPU and CPU, repeated log](final/B-hybrid-cache.json) | 54/60 | 251 ms | 3.50 s | 5/6 |

**Interpreting the change.** The 19-second spike in the first run of the previous version was inconsistent. The prewarmed run of that version provides a better comparison. After splitting the pools and prewarming the long pool, short-request TTFT P99 fell from about 488 ms to 175 ms. Full response P95 for delivered short requests barely changed. At high load, 6 short requests still received `429 capacity/short`. In the 3+1 configuration, short requests cannot borrow an idle long slot, and the two processes can still compete for the GPU. Splitting the pools mainly improved first-token wait times and limited the impact of stalls. The shared configuration delivered 1 more short request under high load than the prewarmed split configuration in this run. The sample is too small to establish which has higher overall throughput.

**Why prewarm the long pool?** With a cold long pool, the first request waited 28.02 seconds for its first token. The per-user concurrency limit blocked the next two logs. After warm-up, TTFT for 6 distinct logs ranged from 0.93 to 1.00 seconds. The launcher tests the long pool with a synthetic input different from the experimental logs. It starts the gateway only after that check succeeds. Consecutive experiments may also share driver caches, which could explain some of the improvement.

**Why keep CPU assignment optional?** On this machine, pinning short requests to the GPU and processing different logs on the CPU took about 16–17 seconds per long input. That exceeded the 10-second gap between logs. The CPU configuration remains available for hardware comparisons. The usual prewarmed split configuration lets the inference backend choose devices.

### Boundary checks

- The gateway counts tokens using the actual chat template. It classifies inputs of at least 1024 tokens as long and allows at most 1 concurrent long request by default. Redis checks the request class, per-user slots, global slots, and input quota in one atomic admission operation. Losing a lease cancels the request. Both explicit release and expiry reclaim the class-specific slot.
- After the main trial, two users submitted long inputs concurrently while a third submitted a short request. At the course rate, the first long request and the short request both completed within about 1.1 seconds. The other long request received `429 capacity/long` after about 32 ms. The rejection consumed no additional tokens-per-minute quota.
- A 5000-word input exceeding the context of a single slot returned `422 context_limit`. A valid input submitted after the cumulative input quota ran out returned `429 quota/input`.
- Separate processes isolate generation and prompt prefill. The primary process still handles tokenization and template rendering, and the processes may share hardware. The gateway listens on port 8000 and the models use API-key-protected ports 8080 and 8081. All bind only to loopback.

## F · Visible answers with thinking enabled

### Budget rules

`ENABLE_THINKING` defaults to off. When enabled, the gateway sends `reasoning_budget_tokens` to llama-server. In a local comparison, `reasoning_budget` failed to limit hidden generation. Setting `reasoning_budget_tokens=32` produced visible text under the same 160-token total cap.

- The reasoning limit is the minimum of `THINKING_TOKEN_CAP` (default 64), one-third of the request's total limit rounded down, and the total limit minus `MIN_ANSWER_TOKENS` (default 96) minus 8 tokens for boundary markers. A limit below 16 disables thinking for that turn. With a 200-token total, reasoning can use up to 64 tokens, leaving a planned 128 tokens for the answer after the marker allowance.
- For short budgets, a length suggestion in the system prompt encourages a concise answer. The request's `max_tokens` and original user text stay unchanged. The gateway counts context with the same template used for generation. If adding the hint leaves too little room for the current question, the gateway removes the hint, disables thinking for that turn, and recounts before generating at most once.
- If the backend does not report exact reasoning usage, `thinking_tokens` remains `null`. The `reasoning_budget_tokens` field records the requested cap. Accounting uses the backend's total generated token count, so hidden tokens count once. The gateway excludes hidden reasoning text from the conversation.
- If the model returns visible text and ends with `length`, the gateway sets `truncated=true`. If the budget runs out with no visible text, JSON returns `422 output_budget_exhausted`. An open stream emits a single `error` event. Empty answers stay out of conversation history, while generated tokens still count against usage. Other upstream failures with no answer retain the existing 502 behavior.

### Local comparison

The low-load trial used the earlier local rate of 0.5 requests/s for the 12 non-streaming course requests, each capped at 200 tokens. Separate SSE checks used the first three CSV questions, with 3 requests each at the 200-token and 512-token limits.

| Trial | Visible JSON answers | Natural stops / truncations | Total tokens generated | SSE with visible text and exactly one `done` |
|---|---:|---:|---:|---:|
| [Previous version, thinking on](../local-break/F.json) | 2/12 | No separate count | 2400 | 0/6 |
| [Current version, thinking off](F-off.json) | 12/12 | 3 / 9 | 2317 | 6/6 |
| [Reasoning cap only](F.json) | 12/12 | 1 / 11 | 2325 | 6/6 |
| [Reasoning cap and concise answer guidance](final/F.json) | 12/12 | 12 / 0 | 1412 | 6/6 |

**Visible text and completion.** The reasoning cap alone restored visible answers, but 11 still hit the length limit. With the length target added, every non-streaming answer in the faster local comparison ended with `stop`. Full response P50 was 0.89 seconds and P95 was 1.33 seconds. All 6 SSE responses ended naturally, with the first nonempty text arriving in 516 to 559 ms. For comparison, SSE clients waited about 53 to 68 ms with thinking disabled. Thinking still increases the wait for visible text.

Length guidance shortens answers. A natural stop means the model chose to finish. It cannot establish correctness, complete coverage of the user's request, or consistent answers across random samples.

### Final check at the course rate

| Trial | Visible JSON answers | JSON natural stops / truncations | Full response P50 / P95 | Total tokens generated | Estimated busy slot time | SSE delivered |
|---|---:|---:|---:|---:|---:|---:|
| [Thinking off](course/F-off.json) | 12/12 | 1 / 11 | 1.80 / 2.04 s | 2388 | 19.94 slot-seconds | 6/6 |
| [Reasoning budget and length hint enabled](course/F.json) | 12/12 | 12 / 0 | 1.18 / 1.71 s | 1409 | 13.02 slot-seconds | 6/6 |

In the 6 low-load streaming comparisons, the first nonempty text arrived in 59–73 ms with thinking off and 523–665 ms with thinking on. All 6 streams with thinking enabled ended naturally. With thinking disabled, 2 reached the length limit but still returned visible text and exactly one `done`. The thinking group received an additional length hint and produced shorter answers. This difference prevents attributing the total latency change to the thinking switch alone. The default response style for ordinary chat stays unchanged.

## Regression tests and limits

- All 279 regression tests passed in `.design`. Starlette's TestClient still emitted one httpx deprecation warning.
- A separate two-user integration test enabled both split pools and thinking. It verified ordinary chat, independent SSE follow-ups, rejection of cross-user reads and writes, and loss of access after deletion. Each turn requested only 48 tokens, so the budget policy answered directly. The 200/512-token trials above exercised active reasoning.
- The [admission tests](../../tests/test_long_admission.py), [budget and routing tests](../../tests/test_generation_policy.py), and [split-pool startup tests](../../tests/test_local_split.py) cover concurrency by request class, lease expiration and release, charging for failed requests, terminal errors, budget exhaustion, fallback for short outputs, and cleanup after warm-up failure.
- The results apply only to this machine. The historical AWS measurements predate this implementation. We did not retest it in the cloud.

