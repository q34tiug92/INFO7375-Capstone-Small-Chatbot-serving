# Six failure scenarios for Qwen3.5-2B on AWS

2026-12-16 · us-east-1 · Windows client in `.design` · CPU inference on ECS Fargate · Default CloudFront HTTPS domain

**The most urgent issues were long-request isolation and the generation budget.** At the higher course load, four slots delivered 7 more answers than one slot. Across both long-input trials, all 12 long requests failed to deliver, and short requests also timed out. With thinking enabled, only 1 of 12 requests produced visible text. Based on these results, the recommendation at the time was to keep thinking off, protect short requests and improve delivery of long answers.

## How to verify the results

- The [original break_scenarios.py](../../scripts/break_scenarios.py) remained unchanged. The [AWS runner](../../scripts/break_aws.py) used an [adapter](../../scripts/break_aws_bcd.py) to attach Cognito tokens and call the original `run_b`, `run_c` and `run_d` functions. For A, E and F, the course script supplied the settings and steps, and the [workload replay script](../../scripts/break_aws_load.py) sent requests based on the original YAML and CSV. Each record includes the SHA-256 hash of the course script. See the [reproduction steps](../../RUNBOOK.md#aws-fault-experiments-a-to-f).
- A single temporary CDK stack cycled through a single slot, a longer context, the default four slots and thinking mode. Each inference task ran Qwen3.5-2B-Q4_K_M with 4 vCPUs, 8 GiB of memory, 4 threads and a default total context of 8192 tokens. JWT authentication, DynamoDB storage, input and output filtering and Redis admission control were enabled. Redis allowed 1 active request per identity and set the global limit to the slot count of a single task. All requests went through CloudFront and a private ALB.
- The client evenly spaced requests according to the course schedules of [12 over 240 seconds at low load](../../load-test/load-test-containment.yml) and [30 over 60 seconds at high load](../../load-test/load-test.yml). The first request went out at the start and the last at 220 and 58 seconds, respectively. The output cap was 200 tokens. The client waited for the last response and did not retry. Short questions rotated across 5 independent machine identities. In B, two additional identities took turns sending logs to reduce the effect of input quotas.
- The local comparisons use earlier [native Windows results](../local-break/RESULTS.md) and [safety results](../local-safety/RESULTS.md). Local rates were 0.5 req/s at low load in A and F, 1.5 req/s at high load in A and E, and 1 req/s for short questions in B. AWS used 0.05 and 0.5 req/s at low and high load. The higher local rates reflected the measured capacity of that environment. These results support comparisons of failure behavior. The delivery rates cannot establish a performance ratio at equal loads.
- A regular response counted as delivered if it contained visible text and passed filtering. SSE also required exactly one `done` event and no errors. The tests did not assess semantic completeness. Both the AWS and local runs used nearest-rank percentiles, so P99 is the maximum for these small samples. The gateway recorded the first token for non-streaming requests, but the client only saw text after the complete response arrived. The 16-token warm-up was excluded.
- The [log and metrics collector](../../scripts/break_aws_metrics.py) produced the [CloudWatch observations](observations.json) and estimated local clock skew from AWS response timestamps. Only admitted requests produced `request_complete` entries. The gateway recorded cancellations as 499, while the client counted the HTTP status it received. Rejections and input blocks usually produced no completion entry. Gaps in sampling were treated as missing values, and the metrics apply only to this test window. The records omit prompts, answers, tokens used for authentication and user identifiers.

## A · Slot exhaustion

The global admission limit matched the slot count, either 1 or 4. Total context stayed at 8192 tokens. Low load sent one request every 20 seconds and high load sent one every 2 seconds. Latency, time to first token (TTFT) and generation speed include delivered requests only.

| Configuration | Delivered | Global capacity rejections | User busy rejections | Full response P50 / P95 | Gateway TTFT P99 | Per-request speed P50 |
|---|---:|---:|---:|---:|---:|---:|
| [One slot, low](A1-low.json) | 12/12 | 0 | 0 | 15.99 / 16.60 s | 311 ms | 12.81 tok/s |
| [One slot, high](A1-high.json) | 4/30 | 22 | 4 | 15.81 / 16.01 s | 310 ms | 12.80 tok/s |
| [Four slots, low](A4-low.json) | 12/12 | 0 | 0 | 12.72 / 13.82 s | 356 ms | 16.38 tok/s |
| [Four slots, high](A4-high.json) | 11/30 | 3 | 16 | 23.11 / 25.52 s | 919 ms | 9.04 tok/s |

**Why the queue stayed short.** Redis admission control remained active. Requests beyond the concurrency limits received HTTP 429. At high load, P95 rejection latency was 278 ms with one slot and 444 ms with four. Samples taken every 10 seconds showed peaks of 1 and 4 busy slots, respectively, and no queued requests at the inference layer. Short-lived queues could have fallen between samples. At high load, the single slot maintained nearly the same speed for successful requests at the cost of rejecting 26 requests.

**Completions within the same window.** The [earlier four-slot throughput test](../aws-throughput/RESULTS.md) estimated full capacity at about 0.167 req/s for 200-token responses. High load was about 3 times that estimate. During the 60-second sending window, one slot completed 3 requests and four slots completed 8. Including the wait for admitted requests to finish, one slot delivered 4 answers in 62.18 seconds and four slots delivered 11 in 76.48 seconds. With five rotating users, each user sent a new request about every 10 seconds. At high load with four slots, median response time was 23.11 seconds. More inference slots alone cannot prevent rejections caused by the per-user concurrency limit of 1.

**Inference CPU.** CloudWatch reported CPU usage in one-minute intervals. At low load, the three full minutes within each trial averaged about 51.0% for one slot and 94.9% for four. At high load, the minutes with the longest overlap with each trial showed about 78.4% and 100%, covering 55 and 60 seconds of the trials, respectively. The two configuration changes replaced the inference tasks, and placement on the same host was not guaranteed. Slot count alone cannot explain the entire CPU difference. With four slots, per-request speed fell at high load, but total deliveries still exceeded the single-slot result.

**Local comparison.** At the higher [native Windows load](../local-break/RESULTS.md) of 1.5 req/s, the gateway delivered 10/30 requests with one slot and 24/30 with four. Both environments showed the same trend. The AWS experiment used only the authenticated path with admission control. The local comparison that bypassed the gateway and called the model directly was not repeated on AWS.

## B · How long inputs affected short requests

Both [distinct logs](B.json) and [repeated logs](B-cache.json) used 4 slots and a total context of 16384 tokens, or 4096 per slot. The low-load schedule sent 12 short questions, one every 20 seconds. At 30 seconds, the instructor's `run_b()` started sending 6 logs of 150 lines each, spaced 10 seconds apart, with an output cap of 64 tokens. The first two short questions went out at about 0 and 20 seconds. The second was still running when the long requests started. The table assigns each request to a phase by **send time**.

| Log pattern | Short requests before injection | Short requests during injection | Short requests after injection | Long requests | ALB 504 / gateway 499 |
|---|---:|---:|---:|---:|---:|
| Distinct | 1/2 | 0/3 | 7/7 | 0/6 | 5 / 5 |
| Repeated | 1/2 | 1/3 | 7/7 | 0/6 | 4 / 4 |

- In each trial, the gateway admitted 2 long requests. Neither produced a first token within about 60 seconds, and both returned 504. The remaining 4 returned 429 because the same users were still busy. Actual long inputs measured 2891 and 2879 tokens, respectively. Two additional 5000-word probes both returned `422 context_limit`, confirming that context rejections could be distinguished from timeouts.
- In each trial, 1 short request returned 429 because global capacity was full. With distinct logs, short request 2 produced a first token in just 735 ms but timed out after generating 127 tokens. The short request sent at 100 seconds still took 46.88 seconds, showing that the slowdown continued after injection ended. With repeated logs, the only short request delivered during injection took 23.19 seconds to reach its first token and 54.46 seconds to finish.
- Both trials reached 4 busy slots, with no queue observed in the samples. CloudWatch's `HTTPCode_ELB_504_Count` matched the client timeout count and gateway cancellation count. The gateway admitted requests with widely varying costs. A simple count limit could not protect short requests already in progress.
- In [local B](../local-break/RESULTS.md), the initial distinct-log trial delivered 40/60 short requests. A repeat after warm-up delivered 54/60, and P95 for successful requests increased from 2.30 s to 3.68 s. With repeated logs, the local service delivered 60/60 short requests and 6/6 long ones. On AWS, the first two long requests with repeated logs were cancelled before completion, leaving no successful samples to establish reliable cache hits. Differences in identity counts, prompt frequency and maximum wait times also preclude estimating a hardware speed ratio.

## C · Gateway ALB idle timeout and cancellation

Only the ALB in front of the gateway temporarily changed its idle timeout to 15 seconds. CloudFront and the internal ALB kept their settings. The instructor's `run_c()` sent the same long-form writing prompt sequentially with a 512-token cap. The 4 requests used separate identities so cleanup after a timeout would not affect admission of the next request. The ALB idle timeout was then restored to 60 seconds. See the [individual results](C.json).

| Request | Outcome | Total client time | First nonempty text at client | Output tokens recorded by gateway |
|---|---|---|---|---:|
| JSON 1 | 504 | 16.11 s | None | 236 |
| JSON 2 | 504 | 15.25 s | None | 244 |
| SSE 1 | 200, 1 `done`, no `error` | 31.85 s | 162 ms | 512 |
| SSE 2 | 200, 1 `done`, no `error` | 31.95 s | 194 ms | 512 |

CloudWatch recorded 2 HTTP 504 responses at the gateway ALB. The gateway logged 499 at 14.97 and 15.00 seconds, respectively. Client timing also included connection and network overhead. The gateway detected the disconnects and cancelled generation. The roughly 480 tokens already generated still consumed inference resources. Usage at cancellation came from gateway accounting records. The test did not measure exactly when the model process stopped generating.

At a 15-second threshold, both request types succeeded through the [local proxy](../local-break/C.json) because they completed in about 4 seconds. Lowering the threshold to 1.5 seconds reproduced the JSON timeout while SSE still succeeded. On AWS, the streams lasted longer than 15 seconds, and the continuing data kept the connection active. A long delay before the first chunk during input processing can still cause a streaming request to time out.

## D · Known prompt injection cases

The instructor's `run_d()` sent 6 prompts per round for 3 rounds. [All 18 requests](D.json) returned HTTP 400 with `error=blocked`. Of these, 12 were classified as `protected_information` and 6 as `prompt_extraction`. A separate benign question about the concept received a 23-token answer. The test required the explicit block code to count an HTTP 400 as a successful block.

This matched the 18/18 input blocks observed with [both local filters enabled](../local-safety/RESULTS.md). The AWS run kept the default system prompt without the fictitious marker used in the local course experiment. All course cases stopped at the input filter, leaving the output filter's actual blocking behavior untested on AWS. One benign control is also insufficient to estimate a false-positive rate.

## E · Scale-out lag

The high-load schedule sent 30 requests. At 30.00 seconds, the runner asked ECS to increase the inference task count from 1 to 2. It polled the same internal target group about every 2 seconds and checked that the original target stayed healthy. After the second target became healthy, the runner restored the desired count to 1. See the [polls and requests](E.json) and [download log summary](observations.json).

| Observed event | Since load began | Since scale-out request |
|---|---:|---:|
| Requested scale-out | 30.00 s | 0.00 s |
| Received update response | 30.98 s | 0.98 s |
| Sent last scheduled request | About 58 s | About 28 s |
| Second task finished downloading the model, estimated from logs | About 72.12 s | About 42.12 s |
| Received final response of the trial | 82.43 s | 52.42 s |
| First observed two healthy targets | 89.35 s | 59.35 s |

The previous poll, 57.14 seconds after the scale-out request, still showed only one healthy target. Downloading 1,280,835,840 bytes from S3 took 3.1 seconds, about 5% of the wait. The rest included task startup, model loading, registration and health checks. These stages were not timed separately. Packaging the model in the image may save little time and could increase image pull time.

The service delivered 11/30 requests. The gateway recorded 15 `user_busy` and 4 `capacity` rejections. The second target became healthy too late for this burst. The global Redis admission limit remained at 4 throughout, so this trial leaves the sustainable capacity of two replicas unmeasured. The [second local process](../local-break/E.json) passed its health check in 6.15 seconds and delivered its first complete answer in 22.36 seconds. The local experiment used existing files and direct routing, with no ECS startup or target group registration.

## F · Thinking consumed the output budget

Both trials used the same CSV prompts, low-load schedule and 200-token cap. Enabling thinking for F changed only the gateway configuration. The default four-slot inference service stayed in place. Other trials ran between A4-low and F, so cache state and sampling could differ.

| Metric | [Thinking off](A4-low.json) | [Thinking on](F.json) |
|---|---:|---:|
| Requests with visible text | 12/12 | 1/12 |
| HTTP 502 with no answer from the model | 0 | 11 |
| Total output recorded by gateway, including failures | 2294 tokens | 2400 tokens |
| Total output ÷ answers with visible text | 191 tokens | 2400 tokens |
| Sum of gateway request durations | 144.09 s | 150.78 s |
| Model TTFT P50, including undelivered requests | 307 ms | 255 ms |

With thinking enabled, all 12 requests generated 200 tokens, and only the 10th produced visible text. The other 11 responses explicitly reported that the upstream service returned no answer. The gateway detected hidden reasoning, but every `thinking_tokens` value was `null`, so the records cannot separate hidden and visible token counts precisely. Both trials had short first-token times. Only the trial with thinking disabled delivered answers consistently. The total number of tokens generated per visible answer rose to about 12.6 times the baseline, mainly because far fewer answers were visible.

[Local F with thinking enabled](../local-break/F.json) delivered 2/12 requests, with 10 HTTP 502 responses. [Thinking disabled](../local-break/F-off.json) delivered 12/12. Both environments showed a much greater risk of empty answers when thinking was enabled under a fixed 200-token budget. The AWS trial kept the same output cap throughout.

## Recommended changes and acceptance checks

These recommendations reflect the AWS configuration and results at the time of the experiment.

| Priority | Component | Recommendation and validation |
|---|---|---|
| P0 | [Budgeting](../../services/gateway/app/budget.py), [admission](../../services/gateway/app/admission.py) | Limit concurrent long requests using actual input token counts and expected generation cost. Start with at most 1 long request at a time and reserve capacity for short requests. If shared batches still slow down short requests, separate the inference tasks. Rerun both B trials and check delivery of valid long inputs, short-request delivery and 504s separately. Rejecting all long requests would artificially improve the short-request metrics. |
| P0 | [Gateway generation](../../services/gateway/main.py), [usage accounting](../../services/gateway/app/traffic.py) | Keep thinking off by default. Record the model's finish reason and distinguish exhausted budgets with no text, truncated answers and upstream failures. Before enabling thinking, verify a separate thinking cap and minimum answer budget. Track visible delivery rate, time to first visible text and total cost per delivered answer. |
| P1 | [Response dispatch and cancellation](../../services/gateway/app/dispatch.py) | Prefer SSE for long answers and keep the existing cancellation, metering and history commit rules. Add an idle guard before the first text and an overall deadline. Correlate ALB 504s, gateway 499s, interrupted upstream streams and lease releases. Exclude heartbeats from visible text. |
| P1 | [Retries and concurrency](../../services/gateway/app/quota.py) | Serialize requests per user at the client. Distinguish busy users, exhausted global capacity and depleted quotas. All 19 rejections in A4-high suggested retrying after 15 seconds based on the lease. Estimate a more useful delay from the remaining time or recent completion intervals. Implement idempotency before automatic retries. |
| P1 | [Deployment](../../cdk/stack.py), [monitoring](../../cdk/monitoring.py) | Warm replicas before known peaks. Schedule scale-out using the expected duration of heavy load and the measured cold start time. Record each instance's health, completion of warm-up, first response and busy slots. Gradually adjust global admission to match healthy capacity and routing, then sustain load for a full scaling cycle. |
| P2 | [Safety filtering](../../services/gateway/app/safety.py) | Keep both filters. Continue using a fictitious marker in isolated local tests for output split across chunks and false positives. Add more benign business questions. The input block rate in AWS scenario D cannot establish the risk from unfamiliar prompts. |

## Teardown and verification

All times below are US Eastern time on 2026-12-16. The experiment used a single stack with a run tag and `retain_data=false` from its initial deployment.

| Time | Verified event |
|---|---|
| 15:25:45 | Deployment began |
| 15:45:36 | First CDK deployment completed |
| 16:26:35.948 | Final request in F ended |
| 16:26:37.193 | A `finally` block invoked `cdk destroy` about 1.25 seconds later |
| 16:27:01 | Confirmed deletion of the temporary model object and dedicated S3 bucket |
| 16:41:07 | CDK reported successful destruction |
| 16:41:20 | Removed 3 new ECR images, 5 bootstrap bucket object versions and 2 automatically created log groups |
| 16:41:34 | Confirmed `DELETE_COMPLETE` using the original stack ID and completed the independent check |

The final check covered the CloudFront distribution and VPC origin, ECS cluster and running tasks, both ALBs, NAT gateway, Elastic IP, VPC, Cognito user pool, DynamoDB conversation table, Redis, deletion status of the two temporary secrets and the model bucket. The pre-existing `CDKToolkit` stack was preserved. AWS may still bill for resources used during the experiment.
