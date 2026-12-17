# End-to-end chat verification on AWS

On 2026-12-16, a client in the project's `.design` environment called FastAPI through the default CloudFront HTTPS domain in `us-east-1`. A single ECS Fargate task ran Qwen3.5-2B Q4_K_M with 4 vCPUs, 8 GiB of memory and 4 inference slots sharing an 8192-token context. Both chat requests ran in sequence using the same Cognito machine access token with the `chat/send` scope.

## Chat results

| Check | Observation |
|---|---|
| `GET /health` through CloudFront | HTTP 200 with a healthy status and a CloudFront request ID |
| `POST /v1/chat` with a valid body and no token | HTTP 401 |
| First turn, regular JSON | HTTP 200, nonempty answer, no filter block, 0.975 s elapsed at the client |
| Second turn, SSE follow-up | HTTP 200, `text/event-stream`, first text at 0.413 s, last text at 3.149 s, completion at 3.340 s |
| Stream events | 42 `delta` events, exactly one final `done`, no `error` |
| Conversation ownership | Both responses had the same conversation ID. The client sent no history on the second turn, and the model recalled the name from the first turn. |
| Caching | Both chat responses returned `Miss from cloudfront` and `Cache-Control: private, no-store, no-transform` |

**First prompt**

> My cat is named Mango. Say hello to my cat in one short sentence.

**JSON answer**

> Hello, Mango! 🐱

**Follow-up prompt**

> What was my cat called? Use the name in a two-sentence story about the cat.

**Reassembled stream**

> My cat was named Mango. She is an incredibly lively companion who loves to explore every corner of the house.
>
> Evening time brings Mango to the kitchen, where she happily shares her favorite snack with me.

The model remembered the name but wrote three sentences when the prompt asked for two. The gateway reported 8 and 43 output tokens, with model time to first token of 335.5 and 361.7 ms, respectively. The client measured time to first text from the start of the request to the first nonempty delta, including network and filtering time. These two samples verify chat behavior and timing for this exchange only. Estimating throughput or latency percentiles requires more samples. The test did not cover interactive web sign-in, isolation between human accounts or concurrent load.

## Deployment and cleanup

- The temporary private S3 bucket had all Block Public Access settings enabled. Uploading the 1,280,835,840-byte model took 254 seconds. Both the multipart ETag and byte count matched the local file. The inference init container downloaded the model within AWS in 2.3 seconds.
- The first deployment failed because the Redis node count was missing. The stack rolled back and was deleted. After a fix to the [Redis configuration](../../cdk/chat_data.py) and a new [template assertion](../../tests/test_cdk.py), all 25 CDK tests passed. The second deployment succeeded in about 19 minutes and 42 seconds, according to CDK.
- The temporary deployment used `retain_data=false`. In US Eastern time, testing ended at 13:56:58.985 and teardown began at 13:56:59.136, about 0.15 seconds later. While CloudFront deletion was pending, the desired task count for both ECS services was set to 0.
- The test stack was confirmed deleted at 14:12:56. Asynchronous AWS cleanup took about 15 minutes and 57 seconds. A second check at 14:13:29 confirmed that both the rolled-back stack and the successful test stack had reached `DELETE_COMPLETE`.
- Cleanup checks used physical resource IDs for the CloudFront distribution and VPC origin, ECS cluster, ALBs, NAT gateway, Elastic IP, VPC, Redis, conversation table, user pool, temporary secrets and S3 model bucket. A comparison with the pre-deployment inventory identified 3 ECR image tags, 3 new CDK bootstrap bucket files and 2 automatically created log groups for removal. Cleanup removed these assets and preserved the existing `CDKToolkit` stack and local model.
