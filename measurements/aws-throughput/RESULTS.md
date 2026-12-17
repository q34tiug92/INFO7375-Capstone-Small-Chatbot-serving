# Qwen3.5-2B throughput and request capacity on AWS

2026-12-16 · us-east-1 · One Fargate inference task · 4 inference slots · 200 tokens per response

**Plan for about 8 requests per minute across the service as a starting point.** All 12 requests at this rate succeeded when the client rotated evenly across 4 users. The course script estimated full capacity at about 10 requests per minute. At 12 requests per minute, the gateway rejected 4 requests because the same user still had a request in progress. These short trials leave the highest sustainable rate with zero rejections undetermined.

## AWS and local performance

The concurrent batches below contained four requests each.

| Environment | Single request time | Single request speed | Concurrent time per request | Concurrent speed per request | Batch throughput | Estimated full capacity |
|---|---:|---:|---:|---:|---:|---:|
| AWS Fargate CPU, 3 rounds | 12.70 s | 15.97 tok/s | 23.97 s | 8.65 tok/s | 33.37 tok/s | 0.167 req/s |
| [Local Docker CPU, 1 round](../local-compose/RESULTS.md) | 10.3 s | 21.3 tok/s | 15.9 s | 14.5 tok/s | 50.3 tok/s | 0.25 req/s |
| [Native Windows, 3 rounds](../local-qwen-4slots-20261215203304/RESULTS.md) | 1.6 s | 131.2 tok/s | 2.9 s | 74.3 tok/s | 275.6 tok/s | 1.38 req/s |

The local figures come from earlier measurements. All environments used the same TCP congestion control question, a 200-token cap and 4 slots. Each metric was calculated per round and then summarized by the median across rounds. The client measured request time from sending the HTTP request to receiving the complete JSON response. The gateway measured per-request speed during generation. Aggregate throughput divides actual output tokens by elapsed time for the entire batch, so the two speed metrics use different timing intervals.

- **Local Docker is the closest comparison.** Both deployments used the same `server-b12973` inference image, JWT authentication, Redis admission control, DynamoDB conversations and input and output filtering. On AWS, a single response took about 2.4 seconds longer. At four concurrent requests, each response took about 8.1 seconds longer and aggregate throughput was about 34% lower. One local round cannot isolate the contribution of CPU differences, network delays or individual cloud services.
- **Native Windows was an earlier baseline.** The gateway had fewer safeguards enabled at the time, and the inference runtime differed. Earlier fixed-rate tests on Windows showed no backlog at 1.2 req/s and a growing backlog at 1.3 req/s. Those thresholds do not apply to this AWS configuration.
- **Four slots share the same compute resources.** Moving from a single request to four concurrent requests on AWS reduced per-request generation speed by about 46% and increased total response time per request by about 89%. Aggregate throughput reached about 52% of four times the single-request generation speed. Adding slots to one task alone cannot raise capacity proportionally.

## Three rounds with the course script

The [AWS adapter](../../scripts/measure_aws.py) ran in the project's `.design` environment. It obtained tokens for 4 independent Cognito machine identities before calling the [instructor's measure_throughput.py](../../scripts/measure_throughput.py). It retained the original prompt, `stream=false` request body, two test phases and statistical method. The adapter kept tokens in memory and recorded rejection reasons and individual samples. Each round started with one warm-up capped at 16 tokens, followed by 3 sequential requests and 4 concurrent requests. The client rotated the identity used for sequential requests across rounds. Timings exclude token issuance and warm-up.

| Course output and samples | Sequential first token | Sequential time per request | Sequential tok/s | Concurrent first token | Concurrent time per request | Concurrent tok/s per request | Batch time | Batch tok/s | 4 ÷ batch seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| [Round 1](measure-1.txt) · [samples](samples-1.json) | 91.3 ms | 12.60 s | 16.08 | 1739.6 ms | 25.01 s | 8.67 | 25.03 s | 31.96 | 0.160 |
| [Round 2](measure-2.txt) · [samples](samples-2.json) | 94.7 ms | 12.73 s | 15.92 | 356.2 ms | 23.97 s | 8.62 | 23.97 s | 33.37 | 0.167 |
| [Round 3](measure-3.txt) · [samples](samples-3.json) | 89.4 ms | 12.70 s | 15.97 | 288.2 ms | 23.50 s | 8.65 | 23.50 s | 34.04 | 0.170 |

All 9 sequential and 12 concurrent requests succeeded, each generating 200 tokens. The gateway recorded time to first token when it received the first content chunk from the model. With streaming disabled, the client saw the text only after receiving the complete response. The summary includes all three rounds, including the slower first token in the first concurrent batch. Pooling the individual samples gives median first-token times of 90.0 ms for sequential requests and 326.3 ms for four concurrent requests.

## Capacity calculation

1. **Estimate from the course script.** With four concurrent requests, median response time was about 23.97 seconds. The estimate is `4 ÷ 23.97 ≈ 0.167` req/s, or about 10 requests per minute. Using Little's law with a mean duration of 24.07 seconds across the 12 concurrent samples gives about 0.166 req/s.
2. **Cross-check against batch completions.** Timing through the last response in each batch gave full-load completion rates of 0.160 to 0.170 req/s across the three rounds. Dividing 12 completions by the combined elapsed time of the three batches gives 0.166 req/s. The typical throughput of `33.37 tok/s ÷ 200 tok` provides another check.
3. **Allow for variability.** At 0.2 req/s and 24 seconds per request, the service would need about 4.8 active requests on average, exceeding its 4 slots. The gateway also limits each user to 1 active request. It can reject a user's next request immediately if the previous one is still running.

## Fixed-rate validation

The two arrival rates were 80% and 120% of the median batch completion rate across the three rounds, rounded to three decimal places. The client scheduled 12 requests per rate, cycling through four identities. It sent each request on schedule without waiting for earlier replies and did not retry. All successful responses contained 200 tokens. In both trials, the largest deviation from the scheduled send time was under 15 ms.

| Total arrival rate | Interval per user | HTTP 200 | HTTP 429 | Median successful response time | Slowest successful response |
|---|---:|---:|---:|---:|---:|
| [0.133 req/s, about 8 per minute](paced-low.json) | 30.08 s | 12/12 | 0 | 20.57 s | 22.12 s |
| [0.200 req/s, 12 per minute](paced-high.json) | 20.00 s | 8/12 | 4 | 19.64 s | 25.60 s |

At the higher rate, requests 6 through 9 all returned `429 user_busy`. There were no `capacity` or `quota` rejections. For example, user 2 sent a request at 5.001 seconds and received the full reply at 25.966 seconds. That request was still running when the user sent the next one at 25.010 seconds. Times below are in seconds from the start of the trial. Overlap was calculated from the raw timestamps before rounding to three decimal places.

| Rejected request | User | Previous request started | New request sent | Previous request ended | Overlap |
|---|---:|---:|---:|---:|---:|
| 6 | 2 | 5.001 | 25.010 | 25.966 | 0.956 |
| 7 | 3 | 10.004 | 30.010 | 35.020 | 5.011 |
| 8 | 4 | 15.004 | 35.008 | 40.601 | 5.593 |
| 9 | 1 | 20.012 | 40.011 | 43.413 | 3.402 |

The arrival rate describes how often the client sent requests. Including the wait for the final response, the two trials lasted 99.14 and 72.32 seconds, respectively. At the higher rate the median excludes the 4 rejected requests, and the remaining requests faced less competition. The lower median therefore provides no evidence of a speedup. There was no separate fixed-rate test at 10 requests per minute. User distribution, bursts of traffic, longer conversation histories and response length can all change the sustainable rate.

## Configuration and reproduction

- The [CDK configuration](../../cdk/configuration.py) used one inference task with 4 vCPUs, 8 GiB of memory, 4 threads and 4 slots sharing 8192 tokens. The model was Qwen3.5-2B-Q4_K_M GGUF with thinking disabled. The gateway used 0.5 vCPU and 1 GiB of memory. Clients called `/v1/chat` through the CloudFront HTTPS domain.
- [Global admission control and per-user limits](../../services/gateway/app/admission.py) remained enabled. The service allowed 4 concurrent requests globally and 1 per identity. Per-minute allowances per identity were 30 requests, 12000 input tokens and 2000 output tokens.
- See the [reproduction steps](../../RUNBOOK.md#retest-aws-throughput-and-capacity) and [run parameters](complete.json). The records contain anonymized numeric data and course output with the domain redacted. The temporary deployment used `retain_data=false` so the test data was removed with the stack.

## Teardown verification

All times below are US Eastern time on 2026-12-16. A `finally` block invoked `cdk destroy` as soon as the test script exited.

| Time | Event |
|---|---|
| 14:52:46.114 | Finished the second fixed-rate trial and saved the results |
| 14:52:47.057 | Initiated teardown about 0.94 seconds after testing ended |
| 14:53:10 | Deleted the uploaded model object and temporary private S3 bucket |
| 15:08:21 | CDK reported successful destruction |
| 15:08:36 | Removed 3 new ECR images, 2 new CDK bootstrap bucket files and 2 automatically created log groups, then rechecked existing assets |
| 15:08:48 | Confirmed CloudFormation status `DELETE_COMPLETE` by stack ID and finished the independent check |

The final check covered the ECS cluster and running tasks, CloudFront distribution and VPC origin, both ALBs, Redis, the DynamoDB conversation table, Cognito user pool, the deletion status of two temporary secrets, the VPC, NAT gateway, Elastic IP and model bucket. The existing `CDKToolkit` stack was preserved. Charges incurred during the test may still appear on the AWS bill.
