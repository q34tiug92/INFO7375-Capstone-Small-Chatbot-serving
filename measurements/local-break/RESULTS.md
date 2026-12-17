# Local failure experiments with Qwen3.5-2B

2026-12-16 · Windows · `.design` · Qwen3.5-2B Q4_K_M · Native llama-server · FastAPI · Redis and DynamoDB Local

**Priorities identified in this run.** Keep thinking off by default and address the cases where reasoning consumes the entire output budget without producing visible text. Then protect short requests based on input processing cost and measure how long prompts in the same batch affect latency and delivery. Admission control for four slots already kept the model queue down. Rejected requests still needed better guidance on when to retry. See [priorities in the design document](../../ARCHITECTURE.md#priorities-after-the-local-experiments) and [retest instructions](../../RUNBOOK.md#25-run-local-fault-experiments).

## Interpreting the data

See [section 7 of the design document](../../ARCHITECTURE.md#7-implementation-and-acceptance-tests) and the [instructor's script](../../scripts/break_scenarios.py). Scenarios B and C called the original `run_b()` and `run_c()` functions. A local adapter attached JWTs, recorded timings, and restricted targets to loopback addresses. For A, E, and F the script provides only settings and instructions. We replayed the [course CSV](../../load-test/prompts.csv) with a 200-token output limit. We ran D as a [separate safety experiment](../local-safety/RESULTS.md).

- The original YAML specifies 12 arrivals in 240 seconds at low load and 30 in 60 seconds at high load. Based on [earlier local capacity tests](../local-qwen-4slots-20261215203304/RESULTS.md), we used 0.5 requests/s for A and F at low load, 1.5 requests/s for A and E at high load, and 1 short request/s for B. We scheduled arrivals by the clock, independently of previous responses. These local test rates cannot establish cloud capacity.
- The gateway used JWT authentication, conversation storage, Redis rate limiting, and both input and output filters. Short requests rotated across 5 authenticated identities. A 6th identity handled long requests in B. Each identity could have 1 active request, and the global limit matched the actual slot count. We restarted the stack for each run and verified slot counts and context sizes in the model startup logs. The statistics for A, B, and F exclude the 16-token warm-ups.
- **Successful delivery** required nonempty, unblocked answer text. A stream also had to end with exactly one `done` event and no `error`. We did not evaluate semantic completeness. We computed latency percentiles by nearest rank for successful deliveries only and counted rejections and errors separately. Time to first token (TTFT) includes gateway processing and model wait time and may reflect hidden reasoning. JSON clients wait for the entire response. With fewer than 100 samples, P99 is the group maximum.
- For A, B, and F, we sampled busy slots and queued requests through the protected model port about every 0.2 seconds. Sampling may miss brief peaks. CPU seconds measure processor time consumed by the Windows inference process. All measurements ran on the same machine, where software caches, concurrency, and random sampling can affect the results. Reports contain status values, counts, and timings. They exclude raw prompts, answers, reasoning text, and credentials.

## A · Slot exhaustion

The [one-slot run](A1.json) and [four-slot run](A4.json) both used a total context of 8192 tokens. We sent 12 requests in 24 seconds at low load and 30 in 20 seconds at high load. To observe behavior with queuing enabled, the direct client authenticated with the local inference key and streamed responses to measure time to first visible text and time to completion. The gateway tests used the course's non-streaming requests. The gateway recorded TTFT, and the client measured full response time. The direct comparison excluded gateway overhead and did not reproduce the original ALB. Both groups waited for every submitted request to finish before calculating results.

| Load and route | Eventually delivered | 429 | Peak queue | TTFT P99 | Full response P95 | Median generation rate per request | Process CPU seconds / wall-clock second |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1 slot, low load, gateway | 12/12 | 0 | 0 | 67 ms | 1.55 s | 138 tok/s | 0.49 |
| 4 slots, low load, gateway | 12/12 | 0 | 0 | 61 ms | 1.59 s | 137 tok/s | 0.51 |
| 1 slot, high load, direct | 30/30 | — | 16 | 23.51 s | 24.13 s | 136 tok/s | 0.69 |
| 1 slot, high load, gateway | 10/30 | 20 | 0 | 74 ms | 1.62 s | 135 tok/s | 0.52 |
| 4 slots, high load, direct | 30/30 | — | 4 | 2.62 s | 5.94 s | 67 tok/s | 0.68 |
| 4 slots, high load, gateway | 24/30 | 6 | 0 | 124 ms | 3.37 s | 64 tok/s | 0.70 |

**Queuing and delivery trade-offs.** At high load, the direct one-slot test maintained a generation rate close to that at low load. Only 13 requests finished in the 20-second sending window, and all 30 took 44.34 seconds. With four slots, 23 direct requests finished inside the window and the whole batch took 25.22 seconds. Average process CPU usage was similar. Individual requests generated tokens more slowly, but the batch finished sooner. The CPU metric excludes GPU time.

All 20 rejections from the one-slot gateway reported `capacity`. Of the 6 rejections from the four-slot gateway, 5 reported `capacity` and 1 reported `user_busy`. Rejection P95 was 12.9 and 14.2 ms, respectively. Every rejection returned a `Retry-After` of 15 seconds. There were no 504 responses. The four-slot gateway completed 20 requests during the sending window, with the last response finishing at 21.68 seconds. Admission control reduced wait times for admitted requests by rejecting some arrivals. Dividing 24/20 would overstate what this trial established about sustained capacity.

## B · Effect of long prompts on short requests

The total context was 16384 tokens across 4 slots, or 4096 per slot. We sent only short requests for the first 30 seconds. For the next 60 seconds, short requests continued while the instructor's generator added 1 long request containing a 150-line log every 10 seconds. We grouped requests by **start time**. Requests already in flight at a phase boundary could continue into the next phase.

| Trial | Short requests delivered | Short full response P50 / P95 | Short TTFT P99 | Long requests delivered |
|---|---:|---:|---:|---:|
| [First run, different logs](B.json) · Before injection | 30/30 | 2.50 / 2.67 s | 126 ms | — |
| Same run · Mixed traffic | 40/60 | 2.38 / 2.96 s | 19364 ms | 4/6 |
| [Identical logs](B-cache.json) · Before injection | 30/30 | 1.85 / 2.59 s | 155 ms | — |
| Same run · Mixed traffic | 60/60 | 2.54 / 2.79 s | 406 ms | 6/6 |
| [Different logs after warm-up](B-warm.json) · Before injection | 30/30 | 1.92 / 2.30 s | 82 ms | — |
| Same run · Mixed traffic | 54/60 | 2.76 / 3.68 s | 488 ms | 6/6 |

In the first trial with different logs, the long prompts used 2893 input tokens. The first took 19.59 seconds to produce its first token. The next 3 successful requests took just 480–525 ms. The per-user concurrency limit rejected 2 long requests. The 20 undelivered short requests included 8 `capacity` and 12 `user_busy` rejections. A short request sent at second 29 waited only 74 ms for the first token but took 21.74 seconds to complete. Looking only at the median for successful responses would hide this stall and the many rejections. Neither of the first two trials recorded a model queue.

With identical logs, the long input totaled 2879 tokens. TTFT was 585 ms for the first request and 50–67 ms for the next 5, consistent with prefix cache reuse. The first requests in these two trials had very different timings, so caching alone cannot explain the entire difference.

**Warm-up check.** We warmed the model with an unrelated long input and repeated the original script's different-log mode. Each of the 6 logs used 2894 input tokens. TTFT ranged from 584 to 641 ms. The 19.59-second spike did not recur, and the available samples could not establish its cause. Short-request P95 still rose by about 60%, and 6 requests received `429 capacity`. The samples showed no model queue. Limiting the number of slots alone left short requests exposed to long inputs in the same batch. The main trial had just one long-request identity, already limited to 1 active request. Adding another cap on concurrent long requests alone would leave this competition for compute unchanged.

**Boundary checks.** Dividing the log's character count by 4 would give an estimate of only about 1350 tokens. The actual prompt exceeded the default 2048-token slot. Even after increasing the per-slot context to 4096, we still had to reserve 64 output tokens. A separate input of about 5000 tokens returned `422 context_limit`. Continuing to send logs of valid length under the same identity eventually exhausted the input quota and returned `429 quota/input`. The first condition calls for a shorter input, the second for a later retry.

## C · Idle timeout and cancellation

The [individual results](C.json) came from a [local HTTP proxy](../../scripts/break_local_c.py) that reset its read timeout whenever more data arrived. It simulated an outer proxy waiting for a response. This experiment made no AWS calls and did not test an actual ALB, inner timeouts, or CloudWatch.

| Idle timeout | Two non-streaming responses | Two streaming responses |
|---|---|---|
| Course setting of 15 seconds | Both 200, 4.64 / 3.76 s | Both 200, 3.77 / 3.78 s, one `done` each |
| Reduced locally to 1.5 seconds | Both 504, about 1.51 s | Both 200, 3.80 / 3.76 s, one `done` each |

All four streams delivered 512 output tokens each, with the first visible chunk arriving in about 36–38 ms. The two 504 responses corresponded to 499 entries in the gateway logs. After the proxy disconnected, we observed zero Redis leases, busy slots, and queued requests after 48.6 and 49.1 ms, respectively. Tokens generated before cancellation still consumed compute. Retokenizing the text gave estimates of 198 and 201 tokens, which we excluded from successful delivery counts.

An [independent retest](confirm/C.json) required at least one non-whitespace character in the streamed answer and produced the same outcome. Resource counts returned to zero 62.7 and 49.4 ms after the two 504 responses. Across both runs we observed resource recovery within 63 ms for all 4 cancellations. These timings apply only to this sample.

## E · Adding a local inference process

In the [local scale-out trial](E.json), the client connected directly to the API-key-protected inference port. It scheduled 90 requests at 1.5 requests/s over 60 seconds. At second 30 we started a second process with 4 slots. Once it passed the health and API key checks, the client routed requests to the process with the fewest requests in flight. Both processes shared the same hardware and the GGUF already on disk. This test bypassed the application gateway to measure the inference layer, leaving gateway autoscaling untested.

| Event | Time from start of load | Time from start of second process |
|---|---:|---:|
| Second process started | 30.01 s | 0 |
| First successful health check | 36.17 s | 6.15 s |
| API key verified, ready for traffic | 36.41 s | 6.40 s |
| First full answer from the second process | 52.37 s | 22.36 s |

The first process already had 5 requests queued when the second started. The queue peaked at 7 before the second process could accept traffic. Of the scheduled requests, 73 finished within 60 seconds, and the last finished at about 64.96 seconds. The first process eventually delivered 71 answers and the second delivered 10. The driver skipped 9 scheduled arrivals because it had reached its limit of 12 outstanding requests. These never reached the server and do not count as rejections.

About 16.21 seconds elapsed between the second process becoming healthy and its first full response. That time includes routing, inference, and resource contention. These results cannot establish the benefit of scaling across separate machines. The local test omitted ECS scheduling, image pulls, S3 downloads, and target registration, and it did not reproduce the cloud load-balancing policy.

## F · Thinking and visible answers

| 12 low-load JSON requests | [Thinking off](F-off.json) | [Thinking on](F.json) |
|---|---:|---:|
| Visible answers | 12/12 | 2/12 |
| HTTP 502 | 0 | 10 |
| Total tokens generated as reported by the model, including failed requests | 2333 | 2400 |
| Estimated integral of busy slots over time | 17.11 slot-seconds | 17.27 slot-seconds |
| Estimated slot-seconds per delivered answer | 1.43 | 8.64 |
| Median model TTFT across all requests | 55.7 ms | 51.0 ms |

With thinking enabled, all 12 requests used the full 200-token budget. The fixed cap limited generation, so we did not observe a severalfold increase in compute per request. Because 10 requests produced no visible text, each successful answer accounted for about 6 times as many slot-seconds as with thinking disabled. Hidden reasoning occurred, but the backend did not provide an exact breakdown and the logged reasoning count was `null`. Treating it as 0 would misstate usage. Total usage already includes reasoning tokens.

Additional SSE checks used the first three questions from the CSV. With thinking disabled, both the 200-token and 512-token limits yielded 3/3 deliveries. With thinking enabled, both yielded 0/3. Every stream returned HTTP 200 and ended in a single `error` event. The model produced its first token in about 51–55 ms, but the client received no visible answer. Timing and success metrics should reflect what the client actually receives.

**Diagnostic run with a higher limit.** In a [separate test process](F-budget.json), we raised the per-request limit to 1536 tokens and the output quota to 6000 tokens per minute. We ran the same three questions in sequence.

| CSV question | Total tokens generated | Retokenized visible text | Time to first visible text | Total time | Terminal SSE event |
|---|---:|---:|---:|---:|---|
| 1 | 913 | 183 | 5.59 s | 7.17 s | `done` |
| 2 | 1536 | 0 | None | 11.93 s | `error` |
| 3 | 910 | 42 | 6.85 s | 7.21 s | `done` |

Both successful answers took longer than the course's 3-second reference time to deliver the first visible text. Retokenizing visible text can produce different token boundaries from those sampled by the model, so subtracting that column from the total cannot recover the exact reasoning count. A higher cap alone cannot guarantee an answer and leaves less room for the prompt and conversation history. Before adding thinking mode, verify that the backend can limit reasoning separately and reserve room for the answer, then measure capacity and visible latency again.

## Verification record

The [local runner](../../scripts/break_local.py) checks the process's actual slot count and context size. Each trial's JSON stores the course script's SHA-256, the settings, and sanitized data. All 11 records used the same unmodified course script. A total of 107 project regression tests passed, including 8 new [delivery classification tests](../../tests/test_break_local.py). These tests verify counting and error handling. Comparisons of model behavior require measurements with the real model.
