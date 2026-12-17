# Offline CDK verification for CloudFront

On 2026-12-16, [LlmServingStack](../../cdk/stack.py) was validated in the project's `.design` environment. Synthesis ran with `cdk synth --no-lookups`, with AWS configuration, credentials and metadata lookups disabled. The offline checks involved no AWS deployment, stack diff, upload or image publication.

## Synthesis results

| Local configuration | Resources | Template checks |
|---|---:|---|
| Defaults | 84 | `ModelBucket` was the only application parameter. CloudFront enabled IPv4 and IPv6. Both ALBs were private. |
| Explicit model bucket and IPv4 test range `192.0.2.128/25` | 85 | The template added a CloudFront Function to check viewer IP addresses and disabled IPv6. Checks also confirmed a single slot, a 15-second gateway ALB idle timeout and the deletion policy for temporary lab data. |

Both syntheses had all required context. Each template defined 16 outputs and 3 Linux AMD64 image builds. `ChatBaseUrl` combines `https://` with the domain name that CloudFront assigns. `CloudFrontDomain` and `DistributionId` expose the domain name and distribution ID, respectively. No custom certificate or hosted zone is required. The actual domain name becomes available after deployment.

For `us-east-1`, `cfn-lint` 1.63.0 reported 0 errors and 1 `W3005` warning per template. For the Lambda function that looks up the security group, CDK generated both a `DependsOn` dependency and a `Fn::GetAtt` reference to the same execution role. The warning caused the linter to exit with code 4. The templates kept CDK's default dependency and the warning remained visible. The CLI also reported unset optional feature flags.

## Regression coverage

- The [25 CDK tests](../../tests/test_cdk.py) covered default HTTPS, viewer access restrictions, private subnets and security groups, origin settings, authentication, permissions, task dependencies, retention policies and parameter validation. Node.js ran the CloudFront Function from the template locally to check addresses at the range boundaries, outside the range and on IPv6.
- The [CloudFront endpoint](../../cdk/https_endpoint.py) uses `CachingDisabled` and `AllViewerExceptHostHeader` and instructs clients to avoid storing responses. It sets the origin read timeout to 120 seconds, disables automatic compression and leaves the overall response completion timeout unset. Template checks covered these settings and the route combinations for GET, POST and DELETE.
- The [11 metrics tests](../../tests/test_metrics.py) covered gateway events. The dashboard contained 14 charts, including two new charts for CloudFront request volume and error rates. The 3 existing alarms remained in place.
- The full regression suite at the time of this run used a temporary Redis container in local Docker. **All 175 tests passed**, including the checks above. The first run overlapped with two CDK synthesis processes, and one timing check for a 1.2-second Redis lease renewal failed. The full suite passed on a separate run with the same lease code and tests. The affected test then passed 3 consecutive runs in isolation. Starlette's test client also emitted 1 deprecation warning about httpx.

To run the current full regression suite from the project root in Git Bash, set `PYTHON` as described in [section 0](../../RUNBOOK.md#0-set-up-each-git-bash-terminal) and start Docker Desktop. The suite has grown since this measurement. For just the [offline CDK checks](../../RUNBOOK.md#30-check-cdk-offline), the Docker engine can stay off.

```bash
"$PYTHON" -B -m pytest -q --full -p no:cacheprovider --tb=short tests -W error::RuntimeWarning
```

## Follow-up cloud verification

Local synthesis does not perform the dynamic lookup for the CloudFront service security group. Validating the live CloudFront certificate, Cognito token issuance, cache isolation between users, time to first SSE chunk and cloud throughput requires a deployed service. The subsequent [AWS chat verification](../aws-smoke/RESULTS.md) documents the Redis node count fix and the results for a Cognito machine token and SSE. See the [post-deployment checks](../../RUNBOOK.md#36-verify-the-deployment) for testing human identities.
