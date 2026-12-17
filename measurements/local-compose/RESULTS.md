# Verifying Docker Compose and the local and AWS configurations

2026-12-16 · Windows · Docker Desktop for Linux AMD64 · Host Python 3.13.1 in `.design` · Container Python 3.12.16

This test used the same machine for the native setup and the fully containerized setup. The AWS checks ran offline. We created no cloud resources, uploaded no model, and used no real Cognito tokens. See [RUNBOOK §2.3](../../RUNBOOK.md#23-run-all-four-services-in-docker) and [§2.6](../../RUNBOOK.md#26-configure-the-gateway-environment) to repeat the checks.

## Integration tests with all four services in Docker

- We used the local Qwen3.5-2B-Q4_K_M GGUF with the pinned inference image `server-b12973`. The server began listening about 74.8 seconds after model loading started. The logs confirmed 4 slots with 2048 tokens each. Redis and DynamoDB Local both ran in Docker.
- The gateway, inference service, Redis, and DynamoDB Local passed their health checks. The only published address was `127.0.0.1:8000`. A request from the gateway container to the model without an API key returned 401. The gateway debug endpoint returned 404. The input filter test returned 400 with `blocked`.
- The [two-user test](../../scripts/test_local_isolation.py) verified that anonymous requests returned 401 and a read-only user attempting to send a message received 403. Both users started a conversation with a non-streaming request, then continued concurrently over SSE. Each stream returned exactly one `done` event and recalled the correct user's test label. Each conversation stored 4 messages. Attempts to read, continue via JSON or SSE, or delete the other user's conversation all returned 404. Each owner successfully deleted their own conversation and verified it was gone.
- After restarting only the gateway, the owner could still read the existing conversation and the other user still received 404. A second request from a user with an active stream returned `429 user_busy`. A retry after disconnecting succeeded. The data containers kept running while the gateway restarted. Shutting down the whole Compose stack clears the in-memory data.
- The ModelFetcher image built successfully. In a separate disposable container with networking disabled, a 15-byte mock S3 object verified temporary file writes, atomic renaming, and skipping an existing file of the same size. Inference used the mounted 1.28 GB GGUF. S3 permissions, transfer speed, and real cloud cold starts were outside the scope of this test.

## CPU inference spot check

The [benchmark](../../scripts/measure_throughput.py) excluded 1 warm-up request. Every measured request generated 200 tokens. The concurrent test used 4 independent JWT identities.

| Mode | Successful | Median time to first token | Median time to full response | Median generation rate per request |
|---|---:|---:|---:|---:|
| Sequential | 3/3 | 83 ms | 10.3 s | 21.3 tokens/s |
| 4 concurrent | 4/4 | 722 ms | 15.9 s | 14.5 tokens/s |

The concurrent batch achieved 50.3 tokens/s in aggregate. Dividing 4 by 15.9 seconds gives a short-batch estimate of about 0.25 requests/s. This run did not test sustained traffic at a fixed arrival rate. The [earlier native capacity measurements](../local-qwen-4slots-20261215203304/RESULTS.md) describe a different setup, and local container results cannot establish Fargate capacity.

## Verification in both modes

- The `local` configuration passed the two-user test in Docker and with the native launcher.
- The `aws` configuration started with mock connections in a gateway container with networking disabled. Unit and integration tests used temporary RSA keys, mock JWKS responses, Moto DynamoDB, real local Redis, and simulated inference. They verified rejection of locally issued tokens in AWS mode, key rotation, identity isolation, use of pre-provisioned tables only, Redis TLS settings, startup refusal on failure, and connection cleanup.
- All 139 regression tests passed in `.design`. Starlette warned that the httpx interface used by TestClient was deprecated.
- At the time of this run, the course CDK stack lacked the dependencies for the next phase. Work still to do included completing the CDK configuration, obtaining tokens from a real user pool, testing Redis TLS on the private network, verifying reads and writes with task roles, configuring HTTPS, and measuring cloud performance.
