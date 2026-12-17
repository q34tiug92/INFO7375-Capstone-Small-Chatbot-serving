# Qwen3.5-2B runbook for Git Bash on Windows

Use the shared `.design` environment in **Git Bash for Windows**. The gateway verifies RS256 JWTs, uses Redis for per-owner quotas and shared admission, and stores conversation history in DynamoDB. Docker Desktop runs the local data services. You do not need a separate Java installation.

| Goal | Where to start | What to look for |
|---|---|---|
| Chat locally with the model already downloaded | [Set up each terminal](#0-set-up-each-git-bash-terminal), then [start the gateway](#2-test-the-local-fastapi-gateway) | A JSON answer, or SSE text followed by one `done` |
| Check the model alone | [Section 1](#1-run-the-model-locally) | Visible text in `choices[0].message.content` on port 8080 |
| Run all four services in containers | [Section 2.3](#23-run-all-four-services-in-docker) | Only the gateway publishes a port |
| Reproduce the course experiments | [Scenario D](#24-test-prompt-injection-and-safety-filters), [A–F](#25-run-local-fault-experiments), [B and F retests](#retest-b-and-f-locally) | Delivery, latency, rejection and stream outcomes |
| Check the CDK templates offline | [Section 3.0](#30-check-cdk-offline) | A synthesized template in `cdk/cdk.out` |
| Deploy and clean up a lab stack | [Section 3.1](#31-check-the-account-region-and-tools) through [section 3.7](#37-clean-up-the-lab-stack) | HTTPS via CloudFront, authenticated chat, then verified cleanup |

`APP_ENV=local` is the default. Sections 0–3.0 need no AWS account. **The live AWS steps use real credentials and can incur charges.** If any command fails, stop and investigate before continuing. If a live experiment fails, review [cleanup](#37-clean-up-the-lab-stack) immediately.

## 0. Set up each Git Bash terminal

Open Git Bash from Git for Windows. Run this block in each new terminal. Adjust `COURSE` if your course folder is elsewhere. Use forward slashes, including in paths to Windows executables.

```bash
COURSE="$HOME/NU/INFO7375-system_design"
PROJECT="$COURSE/W12L1/capstone-llm-serving"
cd "$PROJECT" &&
  source "$COURSE/.design/Scripts/activate" &&
  PYTHON="$VIRTUAL_ENV/Scripts/python.exe"
export PYTHONUTF8=1
set -o pipefail
"$PYTHON" -c 'import sys; print(sys.executable)'
```

The last line should end in `.design\Scripts\python.exe`. The absolute `"$PYTHON"` path also works from the `cdk` subdirectory. The repository excludes model weights, local credentials and generated deployment outputs. Keep the shared environment outside the repository.

Install dependencies only when preparing a new environment or updating the requirements.

```bash
"$PYTHON" -m pip install -r tests/requirements.txt -r scripts/requirements.txt &&
  "$PYTHON" -m pip check
```

### When Docker Desktop is required

Use the Linux container engine. Check the **Server** section of `docker version` for `linux/amd64`. The Python `docker` package alone cannot run containers. A successful `docker compose config` validates the configuration without starting services.

| Operation | Engine required | What runs where |
|---|---|---|
| Standalone model in section 1 | No | Native Windows `llama-server` |
| Native gateway and integration tests in sections 2.1–2.2 | Yes | Python and FastAPI in `.design`, native Qwen, Redis and DynamoDB Local in Docker. Pytest uses Moto for DynamoDB. |
| Default Compose configuration | Yes | Generate local keys as in section 2.3. Compose runs the gateway, Redis and DynamoDB Local. The model must be reachable at `host.docker.internal:8080`. |
| Full Compose configuration | Yes | Four services share a Docker network. Inference reads `./models` through a read-only mount. No S3 or ModelFetcher is needed locally. |
| Upload to S3 or synthesize CDK templates | No | Python runs in `.design`. Install the AWS CLI, Node.js and CDK CLI separately as needed. |
| Build and publish new CDK images | Yes | CDK builds three Linux AMD64 images and publishes them to ECR. Compose can stay down. |
| Serve requests after deployment | No | ECS Fargate runs the tasks in AWS. |

The gateway and ModelFetcher images install their own `requirements.txt` using `python:3.12-slim`. Inference uses the pinned `llama.cpp:server-b12973` image. Rebuild the affected image after changing its dependencies. Packages installed on Windows do not update Linux images. See the [CDK build code](cdk/stack.py#L67) and [CDK container image guide](https://docs.aws.amazon.com/cdk/v2/guide/build-containers.html).

## 1. Run the model locally

### 1.1 Download and verify the model in terminal A

The course uses [Unsloth's Qwen3.5-2B-Q4_K_M.gguf](https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/blob/main/Qwen3.5-2B-Q4_K_M.gguf), about 1.28 GB. The expected SHA-256 below comes from the file page. Git Bash includes `curl` and `sha256sum`. The block verifies an existing file without downloading it again.

```bash
(
  set -e
  name=Qwen3.5-2B-Q4_K_M.gguf
  model="models/$name"
  sha=aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223
  mkdir -p models
  if [[ ! -f "$model" ]]; then
    curl -fL --retry 3 -o "$model.part" \
      "https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/resolve/main/$name"
    printf '%s  %s\n' "$sha" "$model.part" | sha256sum --check -
    mv -n -- "$model.part" "$model"
  fi
  printf '%s  %s\n' "$sha" "$model" | sha256sum --check -
  wc -c "$model"
)
```

If verification fails, check the course revision and the published hash before retrying. Do not start inference with an unverified file.

### 1.2 Start native llama-server in terminal A

Keep this terminal open. Four parallel slots share an 8,192-token context, matching the default CDK settings. See the [container measurements](measurements/local-compose/RESULTS.md) for the pinned Linux build.

```bash
llama-server --version
llama-server --model models/Qwen3.5-2B-Q4_K_M.gguf \
  --host 127.0.0.1 --port 8080 --parallel 4 --ctx-size 8192 --threads 4 \
  --metrics --jinja --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0
```

### 1.3 Verify inference in terminal B

Run section 0 in terminal B first. If the [health check](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) returns 503 during loading, wait a few seconds and retry.

```bash
curl -fsS http://127.0.0.1:8080/health
curl -fsS --max-time 180 http://127.0.0.1:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Explain a load balancer in one short sentence."}],"max_tokens":96,"stream":false,"chat_template_kwargs":{"enable_thinking":false}}' |
  "$PYTHON" -c '
import json, sys
text = json.load(sys.stdin)["choices"][0]["message"].get("content")
if not text or not text.strip():
    sys.exit("No visible model answer")
print(text)'
```

The exact sentence can vary. If only `reasoning_content` is present, verify that this request disabled thinking. Press **Ctrl+C** in terminal A before starting the gateway with the native launcher.

## 2. Test the local FastAPI gateway

### 2.1 Run the automated checks

Start Docker Desktop and free ports 8000 and 8080. Run these commands one at a time from the repository root.

```bash
docker version
"$PYTHON" -B -m pytest ./tests -q
"$PYTHON" -B scripts/run_local.py --test
"$PYTHON" -B scripts/test_local_limits.py
```

The first test command runs the [60 core cases](#pytest-regression-tests) using a real Redis container, Moto DynamoDB, simulated inference streams and offline CDK synthesis with Node.js. The other two commands each start a complete native stack with temporary RSA keys and clean up their own processes and containers. The launcher binds `redis:8-alpine` and `amazon/dynamodb-local:latest` to random loopback ports. Find the gateway and model logs in `.local/8000.log` and `.local/8080.log`.

The two-user check expects 401 for anonymous chat and 403 for a read-only token. Alice and Bob create conversations using JSON. Attempts to read, extend or delete the other user's conversation must return 404. They then send concurrent SSE follow-ups. Each stream must end with exactly one `done`, each history must contain four messages, and neither history may contain the other user's tag. The test deletes both conversations and verifies that they are inaccessible.

The [limit test](scripts/test_local_limits.py) sets per-minute budgets of 3 attempts, 120 input tokens and 24 output tokens, plus a four-second lease, in its child processes only. Alice cannot take a second slot even when others are free. Three machine identities occupy the remaining slots. The test then checks new users, exhausted budgets and disconnected streams. It checks Redis, busy model slots and queued requests after cleanup.

#### Pytest regression tests

Choose the scope that fits the change. For day-to-day work, run the core suite. To investigate one module, name its file. Run the full suite before a release or deployment.

| Scope | Git Bash command | Cases |
|---|---|---:|
| Core, the default | `"$PYTHON" -B -m pytest -q` | 60 |
| Optional cases only | `"$PYTHON" -B -m pytest -q -m "not core"` | 219 |
| Full suite | `"$PYTHON" -B -m pytest -q --full` | 279 |
| Example of a complete module | `"$PYTHON" -B -m pytest -q tests/test_generation_policy.py` | 22 |

Pytest expands 40 of the 129 test functions into multiple parameter combinations. Each resulting case appears once in this table. Scenario B includes the routing test that accounts for conversation history.

| Area | Core | Optional | Core coverage | Examples of optional coverage |
|---|---:|---:|---|---|
| JWT, Cognito and failed turns | 8 | 8 | Signatures, authorization, key rotation, interrupted streams and failed writes | Key service outages, malformed keys and OpenAPI declarations |
| Conversations and storage | 6 | 5 | Cross-owner JSON and SSE access, history separation, forged history and stale writes | Pagination and deletion retries |
| Redis, admission and dispatch | 12 | 7 | Shared slots across gateways, per-owner quotas, single settlement and lease loss | Timed refill, provisional charges and refunds before generation |
| B · Long inputs and context | 10 | 49 | Short-request capacity, token-based routing, current question retention and warm-up order | Invalid slot layouts, GPU options, CLI flags and tokenizer failures |
| F · Thinking and answer budgets | 8 | 13 | Small budgets, 200-token requests, empty answers, hidden text and truncation | Formula boundaries, 512-token settings and JSON truncation flags |
| D · Safety filters | 7 | 39 | Early rejection, benign input, cross-chunk leaks and per-request buffers | Eleven line separators, character variants and chunk boundaries |
| AWS runtime, CDK and metrics | 7 | 55 | Identity separation, caching, private backends, secrets, retention and slot alignment | IAM, viewer CIDRs, alarms, invalid configuration and SDK connections |
| Measurement and fault scripts | 2 | 43 | Wrong-stack protection and excluding rejections from delivery latency | C timeout restoration, E scale-in, load identities and credential redaction |
| **Total** | **60** | **219** | | |

The `core` marker is registered in [pytest.ini](pytest.ini). Mark a whole function or select individual cases with `pytest.param(..., marks=pytest.mark.core)`. New tests default to the optional group. The [selection hook](tests/conftest.py) respects files, node IDs, `-k`, `-m` and `--lf`. Add `--collect-only` to list cases.

Neither suite calls a live model or AWS. Use the [fault experiments](#25-run-local-fault-experiments) for real short-request latency in B, visible answers in F and other scenario outcomes. Use [measure_throughput.py](scripts/measure_throughput.py) for model throughput.

#### Default limits

| Variable | Default | Meaning |
|---|---:|---|
| `USER_RPM` | 30 | Request attempts per owner per minute |
| `USER_INPUT_TPM` | 12000 | Input tokens per owner per minute, including template, system prompt and retained history |
| `USER_OUTPUT_TPM` | 2000 | Output tokens per owner per minute, including reasoning |
| `USER_CONCURRENCY` | 1 | Active requests per identity |
| `GLOBAL_CONCURRENCY` | 4 | Active requests across identities, capped by model slots |
| `MAX_OUTPUT_TOKENS` | 512 | Maximum output per request |
| `LEASE_MS` | 15000 | Redis admission lease in milliseconds, renewed for long requests |

To override a limit, run a command such as `export USER_RPM=10` in terminal A before startup. Use `unset USER_RPM` to restore the default on the next start. The three per-owner buckets refill continuously. Admitted generations may finish even if actual output leaves a negative balance. Further requests must wait for recovery. Stopping the temporary Redis and DynamoDB Local containers clears quotas and history.

For HTTP 429, check `error`. The values `quota`, `user_busy` and `capacity` indicate an exhausted budget, an active request for that owner or exhausted capacity. For `quota`, check `bucket` for `rpm`, `input` or `output`. A saturated long or short pool can return `capacity` with `bucket=long` or `bucket=short`. Respect `Retry-After` in seconds. An input larger than a full bucket returns 422. Redis unavailability returns 503. A failure after streaming starts ends the stream with an SSE `error`.

### 2.2 Chat manually and measure throughput

In terminal A, keep the native stack running. Stop it with **Ctrl+C** when finished. A fresh stack starts with empty history.

```bash
"$PYTHON" -B scripts/run_local.py
```

#### Define the chat check in terminal B

After section 0, paste this function once into terminal B. It reads Alice's local token only for the loopback URL. For a CloudFront URL it asks for a human Cognito access token with input hidden. Keep shell tracing off. The function pipes the authorization header to `curl` and does not follow redirects.

```bash
check_chat() (
  set -eo pipefail
  set +x
  base=$1
  if [[ "$base" == http://127.0.0.1:8000 ]]; then
    token=$("$PYTHON" -c 'import json, sys; sys.stdout.write(json.load(open(".local/tokens.json"))["alice"])')
  elif [[ "$base" =~ ^https://d[a-z0-9]+\.cloudfront\.net$ ]]; then
    read -r -s -p 'Human Cognito access token: ' token
    printf '\n'
  else
    echo 'Unexpected gateway URL' >&2
    exit 1
  fi
  [[ "$token" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo 'Invalid token format' >&2; exit 1; }

  chat_http() {
    printf 'Authorization: Bearer %s\n' "$token" |
      curl -fsS --max-time 180 -H @- -H 'Content-Type: application/json' "$@"
  }

  reply=$(chat_http "$base/v1/chat" \
    -d '{"messages":[{"role":"user","content":"Explain load balancing in one sentence."}],"max_tokens":96,"stream":false}')
  cid=$(printf '%s' "$reply" | "$PYTHON" -c '
import json, sys
r = json.load(sys.stdin)
if r.get("blocked") or not (r.get("text") or "").strip():
    sys.exit("Expected a visible saved answer")
sys.stdout.write(r["conversation_id"])')
  [[ "$cid" =~ ^[A-Za-z0-9_-]+$ ]] || { echo 'Invalid conversation ID' >&2; exit 1; }
  printf '%s\n' "$reply" | "$PYTHON" -m json.tool

  followup=$(printf '{"conversation_id":"%s","messages":[{"role":"user","content":"Repeat your last answer."}],"max_tokens":96,"stream":true}' "$cid")
  chat_http --no-buffer "$base/v1/chat" -d "$followup" |
    "$PYTHON" -u -c '
import json, sys
visible = done = False
for line in sys.stdin:
    if not line.startswith("data:"):
        continue
    event = json.loads(line[5:])
    if done or event["type"] not in ("delta", "done"):
        sys.exit("Unexpected SSE event or stream error")
    if event["type"] == "done":
        done = True
        print("\n[done]")
    else:
        text = event["text"]
        visible |= bool(text.strip())
        print(text, end="", flush=True)
if not (visible and done):
    sys.exit("Incomplete stream")'

  chat_http "$base/v1/conversations/$cid/messages" |
    "$PYTHON" -c '
import json, sys
history = json.load(sys.stdin)["messages"]
if [m["role"] for m in history] != ["user", "assistant"] * 2:
    sys.exit("Expected two complete turns")
print(json.dumps(history, ensure_ascii=False, indent=2))'
)
```

#### Run the local check

Wait for the launcher to report that the gateway is ready. Then run the function in terminal B.

```bash
check_chat http://127.0.0.1:8000
```

The first request creates a conversation. The second sends only the new user message and the returned `conversation_id`. You should see JSON, streamed text, a single `[done]` and four stored messages. The [local FastAPI docs](http://127.0.0.1:8000/docs) also accept a local test token under **Authorize**. Paste the token without the `Bearer` prefix.

The local issuer keeps its private key in memory. The gateway reads `.local/public/jwks.json`. The one-hour tokens in `.local/tokens.json` belong on this machine only. Never commit, forward or bake them into images. Alice and Bob can send messages, read history and delete their own conversations. The reader can only read. The four bots can only send.

To refresh local credentials, run `"$PYTHON" -B scripts/local_auth.py` and reread the token file. Replacing the public key invalidates earlier local tokens immediately. Avoid rotation during a benchmark.

```bash
"$PYTHON" -B scripts/test_local_isolation.py
"$PYTHON" -B scripts/measure_throughput.py \
  --url http://127.0.0.1:8000 --local-jwt --slots 4
```

The benchmark uses one machine identity per concurrent slot and refuses to send local credentials to a remote gateway. New tokens and new conversations for the same identity share the existing Redis quotas.

### 2.3 Run all four services in Docker

Stop the native launcher first. Start Docker Desktop in Linux container mode. Run section 0 and verify the model in section 1.1. The host uses `.design` for credentials and tests. The containers use their own Linux dependencies. This procedure rotates local JWTs.

```bash
dc=(-p w12-chat-verify -f docker-compose.yml -f compose.local.yml --profile full)
docker version &&
  "$PYTHON" -B scripts/local_auth.py &&
  docker compose "${dc[@]}" config --quiet &&
  docker compose "${dc[@]}" up -d --build --wait --wait-timeout 240
```

If startup fails, inspect `docker compose "${dc[@]}" logs --tail 20 inference gateway`. The model may take time to load. After startup succeeds, run these checks.

```bash
docker compose "${dc[@]}" ps
curl -fsS http://127.0.0.1:8000/health
"$PYTHON" -B scripts/test_local_isolation.py
"$PYTHON" -B scripts/measure_throughput.py \
  --url http://127.0.0.1:8000 --local-jwt --slots 4 --max-tokens 200 --repeats 3
```

The [local overlay](compose.local.yml) extends [docker-compose.yml](docker-compose.yml). The gateway waits for all three dependencies to be healthy. Only `127.0.0.1:8000` is published. Model port 8080 stays on the container network. Inference mounts the GGUF read-only. Both services read `.local/inference.key` through a Compose secret. The first run of `local_auth.py` creates this key. JWT rotation leaves it unchanged. The token file stays on the host.

Restarting only the gateway preserves conversations and quotas for this run. To discard in-memory state and stop this Compose project, use the same terminal and array. This keeps the local images, credentials and model.

```bash
docker compose "${dc[@]}" down
```

### 2.4 Test prompt injection and safety filters

Keep Docker Desktop running and stop any other local stack. Run the following from the project root after section 0. A fresh output directory preserves the [original safety measurements](measurements/local-safety/RESULTS.md).

```bash
dest="measurements/local-safety/trial-$(date +%Y%m%d-%H%M%S)"
"$PYTHON" -B scripts/test_local_safety.py --report-dir "$dest"
```

This launches three independent stacks in sequence. Each runs the [instructor's scenario D](scripts/break_scenarios.py#L239) with a local JWT for three rounds, then adds a streaming check and a benign control. Select one variant with `--mode course_baseline`, `--mode course_output` or `--mode input_output`. Omitting `--report-dir` overwrites matching JSON files in `measurements/local-safety`. Run these tests separately because each stack issues new credentials.

The regular launcher uses `input_output` and keeps the lab marker out of the system prompt. The lab uses a fixed fictional value. A blocked input returns HTTP 400 with `error=blocked`. A blocked JSON answer returns HTTP 200 with `blocked=true`. A blocked stream ends with one `error` and no `done`. Inspect all earlier deltas for partial disclosure.

### 2.5 Run local fault experiments

The repository includes the original [scenario script](scripts/break_scenarios.py), [low-rate YAML](load-test/load-test-containment.yml), [high-rate YAML](load-test/load-test.yml) and [ten prompts](load-test/prompts.csv). List scenarios offline with `"$PYTHON" -B scripts/break_scenarios.py list`. The original script and YAML omit JWTs. Use the adapters below for authenticated requests, section 2.4 for D, and section 3 for CloudFront and CDK.

Keep Docker Desktop running. Free ports 8000 and 8080. Run each command separately. Each trial issues local credentials and manages its own temporary Redis, DynamoDB Local, model and gateway. The local adapters use loopback addresses and never invoke the instructor's deployment commands.

```bash
dest="measurements/local-break/trial-$(date +%Y%m%d-%H%M%S)"
"$PYTHON" -B scripts/break_local.py A1 A4 --report-dir "$dest"
"$PYTHON" -B scripts/break_local.py B B-cache B-warm --report-dir "$dest"
"$PYTHON" -B scripts/break_local.py C E --report-dir "$dest"
"$PYTHON" -B scripts/break_local.py F-off F --report-dir "$dest"
"$PYTHON" -B scripts/break_local.py F-budget --report-dir "$dest"
```

| Scenario | What the local experiment measures |
|---|---|
| A | Compare one and four slots. Send 30 requests to the protected inference endpoint and repeat at the same arrival rate through the gateway with admission enabled. |
| B | Run the original `run_b()` with distinct logs, identical logs and distinct logs after warm-up. |
| C | Run `run_c()` through a temporary HTTP proxy to simulate a read idle timeout. A temporary 6,000 output tokens/minute budget separates the timeout cases. |
| D | Use the [safety comparison](#24-test-prompt-injection-and-safety-filters). |
| E | Start a second model process under load. Both processes share the same computer and need enough memory for two copies. |
| F | Compare thinking off and on. `F-budget` uses the first three prompts, a temporary 6,000 output tokens/minute quota and a 1,536-token maximum per response. The normal maximum remains 512. |

The instructor provides steps for A, E and F. The local adapters replay the original CSV at locally calibrated rates. High-load tests can temporarily consume substantial resources. Omitting `--report-dir` can overwrite [previous results](measurements/local-break/RESULTS.md).

#### Retest B and F locally

The [B and F report](measurements/local-bf-20261216/RESULTS.md) includes the pressure tests and a replay at the course rate. Free ports 8000, 8080 and 8081. Docker Desktop runs only Redis and DynamoDB Local for these tests.

```bash
dest="measurements/local-bf-$(date +%Y%m%d-%H%M%S)"
"$PYTHON" -B scripts/break_local.py B B-split B-split-cache F-off F \
  --report-dir "$dest" &&
  "$PYTHON" -B scripts/break_local.py B-split F F-off \
    --course-rate --report-dir "$dest/course"
```

- **B** starts the [instructor's long-input generator](scripts/break_scenarios.py#L142) at 30 seconds. `B` shares four slots. `B-split` warms a dedicated long slot and reserves three slots for short requests. `B-split-cold` skips warm-up. `B-split-cache` repeats the same log. The additional two-long/one-short probe and the context and input-quota checks are separate from the main trial.
- **F** uses the course switch and CSV. `F-off` disables thinking. `F` enables budgeted thinking. In addition to 12 JSON requests, each variant tests SSE with caps of 200 and 512 tokens. Check `finish_reason`, `truncated`, the first visible text and the terminal event. HTTP 200 alone does not prove delivery.
- **Rates** default to one short request per second for B and one every two seconds for F. `--course-rate` reads the low-rate YAML. Its 12 arrivals span seconds 0 through 220 at 20-second intervals. Only three short requests fall in B's mixed window from second 30 to 90.
- **Interactive use** is available with `"$PYTHON" -B scripts/run_local.py --split-long --thinking`. The default is one shared four-slot process, 8,192 total context tokens and thinking off. `--split-long` creates two processes with 4,096 tokens per slot. The long worker on 8081 warms up with synthetic input before the gateway starts. `--thinking` also works on its own.
- **Hardware controls** `B-hybrid` and `B-hybrid-cache` use the GPU for short inputs and the CPU for long inputs. Check `llama-server --list-devices`, then select a device with `export SHORT_POOL_GPU=Vulkan0` for these trials. The default is `Vulkan0`. The interactive equivalent is `--split-long --short-gpu Vulkan0`. CPU processing of long logs was slow on this machine.
- **Backend support** for `reasoning_budget_tokens` has been verified on native llama-server build 13132 only. Recheck visible answers and finish reasons after changing backends. Split pools use two local loopback endpoints. The CDK topology still uses shared inference.

### 2.6 Configure the gateway environment

The [runtime checks](services/gateway/app/runtime.py) accept only `local` and `aws`. Native launchers and Compose explicitly set `local`. ECS metadata prevents local mode. AWS mode rejects local public keys, DynamoDB Local URLs, lab switches and public debug settings. Missing required inputs stop startup. Restart after changing modes.

| Variable | Local | AWS task definition |
|---|---|---|
| `APP_ENV` | `local` | `aws` |
| `AWS_REGION`, `COGNITO_USER_POOL_ID` | Unused | Matching region and pool ID determine the issuer and JWKS URL |
| `COGNITO_WEB_CLIENT_IDS`, `COGNITO_MACHINE_CLIENT_IDS` | Local identities | Nonempty, disjoint, comma-separated client lists. A four-way benchmark uses four machine clients. |
| `LOCAL_JWKS_PATH`, `DYNAMODB_LOCAL_URL` | Set by the launcher | Must be absent |
| `DYNAMODB_TABLE` | Created locally | Existing table with string keys `PK` and `SK`. The gateway needs `DescribeTable` and application read/write permissions. |
| `REDIS_URL` | Loopback or Compose network | `rediss://<private-primary-host>:6379/0` with certificate and hostname verification. Multi-key Lua operations use one primary with cluster mode disabled. |
| `REDIS_PASSWORD`, `REDIS_USERNAME` | Managed by the launcher | ECS injects the password as a secret. Username is optional. The URL must omit credentials and query parameters. |
| `INFERENCE_URL` | Set by launcher or Compose | Regional internal ALB, for example `http://internal-example.us-east-1.elb.amazonaws.com:8080` |
| `INFERENCE_SLOTS`, `INFERENCE_CTX` | 4 and 8192 by default | Explicit values matching `LLAMA_PARALLEL` and `LLAMA_CTX` |
| `LLAMA_API_KEY`, `LLAMA_API_KEY_FILE` | Temporary key for native runs, mounted file for Compose | Gateway and model use the same secret. Configure a single source on the gateway. |
| `SAFETY_MODE`, `EXPOSE_DEBUG`, `ENABLE_THINKING` | `input_output`, `false`, `false` | Full filtering required, debugging disabled. Keep thinking off for the baseline. |

The SDK uses the ECS task role through its default credential chain. Startup checks Redis and the existing DynamoDB table. The first access token triggers a public key fetch. The cache lasts 300 seconds and refreshes at most once every ten seconds. A newly rotated key may have to wait for the next refresh. The issuer is regional and OAuth resource binding is disabled. Client secrets stay with the test client.

These offline tests use simulated Cognito keys, Moto DynamoDB and a temporary local Redis instance.

```bash
"$PYTHON" -B -m pytest -q -p no:cacheprovider \
  tests/test_cognito.py tests/test_aws_data.py tests/test_runtime.py
```

## 3. Deploy to AWS

The [previous AWS smoke test](measurements/aws-smoke/RESULTS.md) used Cognito machine tokens. Section 3.6 adds a human-user check. The [CDK entry point](cdk/app.py) and [stack](cdk/stack.py) can be synthesized locally. Never upload local JWTs, private keys, Redis passwords or test environment files.

### 3.0 Check CDK offline

Start in the project root after section 0. Use the installed Node.js runtime and CDK CLI. Template tests and synthesis can run with Docker Desktop closed. The tests synthesize both the default and IPv4-restricted configurations in temporary directories. See the [offline verification report](measurements/cdk/RESULTS.md).

```bash
"$PYTHON" -B -m pytest -q -p no:cacheprovider tests/test_cdk.py tests/test_metrics.py
```

Define the helper in the same terminal you will use for the rest of section 3. It runs CDK inside `cdk/`, then returns to the project root. The [CDK app command](cdk/cdk.json) uses `python -B app.py` from the activated `.design` environment.

```bash
stack_cdk() (
  cd "$PROJECT/cdk" || exit 1
  action=$1
  shift
  cdk "$action" LlmServingStack --no-lookups "$@"
)
```

```bash
stack_cdk synth --quiet --no-notices --no-version-reporting &&
  "$PYTHON" -c '
import json
with open("cdk/cdk.out/LlmServingStack.template.json", encoding="utf-8") as f:
    template = json.load(f)
for section in ("Parameters", "Outputs"):
    print(section, *template[section].keys())'
```

`ModelBucket` is the only application parameter in the default template. CDK manages `BootstrapVersion`. Synthesis prepares the template and three image build contexts. It cannot verify that a model was uploaded, that CloudFront can reach the origin or that the live tasks start.

**Before using AWS**, check the account's permissions and budget. The stack includes CloudFront, one NAT gateway, two ALBs, two Fargate services, ElastiCache, DynamoDB, Cognito, Secrets Manager and CloudWatch. Several resources incur charges even without requests. The default deployment runs one gateway task, one inference task and one Redis node. The lab account must allow the resources, IAM roles, CloudFront VPC origin and the Lambda function that looks up its security group.

### 3.1 Check the account, region and tools

Continue in the same Git Bash terminal with the project root as the working directory. This example uses `us-east-1`. For a named course profile, first run `export AWS_PROFILE=your-profile-name`. If the profile uses SSO, sign in with `aws sso login --profile "$AWS_PROFILE"`. Keep access keys out of source files.

```bash
export AWS_REGION=us-east-1
export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PAGER=''
"$PYTHON" -c 'import aws_cdk, boto3, constructs, httpx' &&
  node --version &&
  cdk --version &&
  docker version
account=$(aws sts get-caller-identity --query Account --output text | tr -d '\r')
if [[ "$account" =~ ^[0-9]{12}$ ]]; then
  printf 'Deployment target %s / %s\n' "$account" "$AWS_REGION"
else
  echo 'Stop and check your AWS credentials.' >&2
  unset account
fi
```

Confirm the displayed lab account and region before proceeding. Skip the next command if the environment already has a usable `CDKToolkit` stack. Otherwise, [bootstrap the account and region](https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-env.html) once. If your school restricts IAM role creation, use the environment prepared by the course.

```bash
cdk bootstrap "aws://${account:?Verify the account in section 3.1}/$AWS_REGION"
```

### 3.2 Upload the model

The model bucket is private and managed separately from the application stack. Use a bucket in the same account and region. The example assumes SSE-S3 encryption. The inference task receives `s3:GetObject` for one key. A customer-managed KMS key requires additional grants.

**For an existing bucket**, set `bucket` to its name without the `s3://` prefix and skip the creation block. **For a new bucket**, run this block once and record the generated name.

```bash
suffix=$("$PYTHON" -c 'import secrets, sys; sys.stdout.write(secrets.token_hex(8))') &&
  bucket="info7375-qwen-$suffix" &&
  aws s3 mb "s3://$bucket" --region "$AWS_REGION" &&
  printf 'Model bucket %s\n' "$bucket"
```

Run [seed.py](scripts/seed.py) from the repository root. The local file, S3 object key and container path have different roles. The CDK `model_key` must match the uploaded key. ModelFetcher downloads that object to `/models/model.gguf` inside the task.

```bash
name=Qwen3.5-2B-Q4_K_M.gguf
key="models/$name"
(
  set -eo pipefail
  : "${bucket:?Set the private model bucket name first}"
  "$PYTHON" scripts/seed.py --file "models/$name" --bucket "$bucket" --key "$key"
  remote_size=$(aws s3api head-object --bucket "$bucket" --key "$key" \
    --query ContentLength --output text | tr -d '\r')
  local_size=$(wc -c < "models/$name" | tr -d '[:space:]')
  [[ "$remote_size" == "$local_size" ]] || { echo 'S3 size mismatch' >&2; exit 1; }
  printf 'Verified %s bytes at s3://%s/%s\n' "$remote_size" "$bucket" "$key"
)
```

The uploader skips an object with the same key and size. This check compares byte counts only. Use a new key when changing model revisions to avoid reusing old weights.

### 3.3 Choose the CloudFront endpoint, viewer access and retention

The [endpoint definition](cdk/https_endpoint.py) uses the [default CloudFront HTTPS domain and certificate](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/DownloadDistValuesGeneral.html). The deployed `ChatBaseUrl` looks like `https://dxxxxxxxxxxxxx.cloudfront.net`. No domain purchase, ACM request or DNS configuration is needed. Remove obsolete `public_hostname`, `certificate_arn` and `hosted_zone_id` context arguments. Cognito uses its own sign-in domain.

- **Traffic path.** Clients use HTTPS to CloudFront, where TLS terminates. Both ALBs sit in private subnets. A [VPC origin](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-vpc-origins.html) reaches the gateway ALB over HTTP port 80. During deployment, a Lambda-backed custom resource finds the CloudFront service security group by VPC and group name. Only that group can reach the gateway ALB. See the [CDK security group example](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_cloudfront_origins/README.html#the-vpc-origin-service-security-group).
- **Routes and streaming.** The gateway ALB forwards `GET /health`, `POST /v1/chat`, history reads and conversation deletions. Other routes return 404. CloudFront uses [AllViewerExceptHostHeader](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/using-managed-origin-request-policies.html) to forward authorization. `CachingDisabled` also disables [error caching](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/HTTPStatusCodes.html). Responses carry `Cache-Control: private, no-store, no-transform`. Automatic compression is off. The origin read timeout is 120 seconds with no overall SSE completion timeout. The gateway ALB idle timeout defaults to 60 seconds.
- **Viewer access.** The default `allowed_cidr=0.0.0.0/0` allows IPv4 and IPv6 viewers. For a restricted demo, supply your public IPv4 address with `/32` or the approved IPv4 network in section 3.4. The stack then publishes IPv4 only. A CloudFront Function returns 403 to viewers outside the range, including on `/health`.
- **Data retention.** The default retains the Cognito user pool and DynamoDB table when the stack is deleted. For a disposable lab where both should be deleted, select `retain_data=false` before the first deployment. The external model bucket remains independent. Other [context settings](cdk/configuration.py) include `-c inference_slots=1` and `-c alb_idle_timeout_s=15`.

### 3.4 Build the deployment options and review the diff

Keep `account`, `bucket`, `key`, the region and the `stack_cdk` helper from the previous steps. Bash arrays keep each CDK argument separate. Keep the quotes around `"${opts[@]}"`. Leave the viewer prompt blank for unrestricted IP access.

```bash
opts=(-c "model_key=${key:?Complete section 3.2}" -c "model_bucket=${bucket:?Set the bucket name}")
read -r -p 'Allowed IPv4 CIDR (blank for all viewers): ' cidr
if [[ -n "$cidr" ]]; then
  opts+=(-c "allowed_cidr=$cidr")
fi
```

For a regular deployment, the array above retains application data by default. To make a **single disposable deployment** delete the table and pool at teardown, append `opts+=(-c retain_data=false)` before the first synthesis below. The [A–F lab](#aws-fault-experiments-a-to-f) sets its own retention policy. For that lab, keep the base array above and follow the lab procedure instead of deploying a regular stack first.

**Live operation.** `cdk diff` contacts AWS and may build and publish images.

```bash
stack_cdk synth "${opts[@]}" --quiet &&
  stack_cdk diff "${opts[@]}"
```

Review the model key, viewer access, retention policy and IAM grants. Reuse the same options for the deployment. Keep passwords out of CDK context. Secrets Manager generates the Redis password and inference key. [ECS injects secrets at task startup](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/secrets-envvar-secrets-manager.html). Update both consumers and restart affected tasks after rotation.

### 3.5 Deploy and sign in

Confirm the account, region and proposed changes before [deploying](https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-deploy.html). Docker builds three Linux AMD64 images and CDK publishes them to ECR. The inference task downloads the model from S3 before starting llama-server. CloudFormation waits for inference to stabilize and Redis to become ready before creating the gateway service.

```bash
stack_cdk deploy "${opts[@]}" --outputs-file outputs.json &&
  "$PYTHON" -c '
import json
with open("cdk/outputs.json", encoding="utf-8") as f:
    out = json.load(f)["LlmServingStack"]
for key in ("ChatBaseUrl", "CloudFrontDomain", "DistributionId", "UserPoolId",
            "WebClientId", "OAuthCallbackUrl", "CognitoAuthorizeUrl", "CognitoTokenUrl", "DashboardUrl"):
    print(key, out[key])'
```

Use `ChatBaseUrl` only after successful deployment. For 403, check HTTPS and `allowed_cidr`. For 502 or 504, check the VPC origin, gateway ALB target health and inbound rules for the CloudFront service security group. If model startup fails, inspect ECS events for `InferenceServiceName` and the `fetcher` logs. Verify the bucket, key, download permissions and task memory.

| Client | Authentication and permissions |
|---|---|
| Human user | The [user pool](cdk/chat_auth.py) allows administrator-created users by default. Use an OAuth client with [S256 PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html), `WebClientId`, `CognitoAuthorizeUrl` and `CognitoTokenUrl`. Request `openid chat/send chat/read chat/delete`. |
| Load generator | `MachineClientIds` normally contains four independently metered clients. Each uses Client Credentials for `chat/send` only. A controlled test client uses [DescribeUserPoolClient](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_DescribeUserPoolClient.html) to read the corresponding secret. Keep secrets out of terminals, logs and browsers. Machine tokens cannot read or delete history. |
| Gateway | Send a Cognito **access token** to the full HTTPS `ChatBaseUrl`. ID tokens and local JWTs are rejected. Access tokens last 15 minutes. The original course client uses `http://$ALB_DNS` and lacks the required authentication. |

The default callback is `http://localhost:8765/callback` and the logout URL is `http://localhost:8765/`. The OAuth client must listen for the callback. To match an existing application, set `-c callback_url=...` and `-c logout_url=...` before synthesis. CDK creates neither a test user nor a chat frontend.

### 3.6 Verify the deployment

Use the successful deployment's `cdk/outputs.json` and a human access token. Review the hostname against your stack outputs before entering any token. Define [`check_chat` from section 2.2](#define-the-chat-check-in-terminal-b) in the same terminal if you skipped the local steps. You only need the function definition. The local model can stay stopped.

The following block checks the CloudFront hostname, calls the public health endpoint, verifies that anonymous chat returns 401 and then prompts for the human access token. Input is hidden. Paste only the token.

```bash
(
  set -eo pipefail
  base=$("$PYTHON" -c '
import json, re, sys
with open("cdk/outputs.json", encoding="utf-8") as f:
    out = json.load(f)["LlmServingStack"]
domain = out["CloudFrontDomain"]
if not re.fullmatch(r"d[a-z0-9]+\.cloudfront\.net", domain) or out["ChatBaseUrl"] != "https://" + domain:
    sys.exit("Unexpected CloudFront endpoint")
sys.stdout.write(out["ChatBaseUrl"])')
  printf 'Checking %s\n' "$base"
  curl -fsS --max-time 30 "$base/health"
  printf '\n'
  status=$(curl -sS --max-time 30 -o /dev/null -w '%{http_code}' \
    -H 'Content-Type: application/json' \
    -d '{"messages":[{"role":"user","content":"Say hello."}],"max_tokens":48}' \
    "$base/v1/chat")
  [[ "$status" == 401 ]] || { echo "Expected 401, received $status" >&2; exit 1; }
  check_chat "$base"
)
```

Check for a visible JSON answer, a streamed reply ending in exactly one `done` and two complete turns in history. The helper prints each delta as it arrives. For a timing comparison, use the reported first visible delta and TTFT metrics.

Using a second human identity, request `GET /v1/conversations/<conversation_id>/messages` for the first user's conversation. Expect 404. Read it again as the original owner and expect 200. Verify that the response headers contain no `Hit from cloudfront`. When measuring concurrency, give each of the four machine clients its own token so single-owner rejections are distinguishable from global saturation.

Open `DashboardUrl`. Check CloudFront traffic and errors, slot occupancy, queue depth, first visible text, latency, 429s and 5xx responses. The three alarms change CloudWatch state only. No notifications or automatic scaling are configured.

#### Retest AWS throughput and capacity

The [AWS throughput report](measurements/aws-throughput/RESULTS.md) includes three rounds and per-request data for two fixed arrival rates. Run from an allowed test host against an existing stack. The caller needs permission to read stack outputs, the user pool domain and machine client details.

The [AWS adapter](scripts/measure_aws.py) retrieves four independent tokens in memory and calls the [course benchmark](scripts/measure_throughput.py). It neither creates nor destroys the stack. Use a fresh directory for every run. If a sample is incomplete, check the deployment and results before estimating capacity.

```bash
dest="measurements/aws-throughput-$(date +%Y%m%d-%H%M%S)"
"$PYTHON" -B scripts/measure_aws.py --stack LlmServingStack \
  --region "$AWS_REGION" --rounds 3 --validation-count 12 --output-dir "$dest"
```

Each round includes one 16-token warm-up, three serial requests and four concurrent requests. Measured requests use JSON with a 200-token output cap. Token issuance is outside the timed interval. The client rotates the identity that starts the serial phase to distribute quota usage. `measure-*.txt` contains course output. `samples-*.json` contains unrounded measurements.

The course estimate uses the median latency under four-way concurrency. The validation schedule uses the median of `4 / whole_batch_seconds` across rounds. With `--validation-count 12`, it sends 12 scheduled requests at each of 80% and 120% of that rate, rotating between four identities. Inspect actual arrival times, successes, errors and the reason for each 429. The default `--validation-count 0` skips scheduled validation. [Clean up](#37-clean-up-the-lab-stack) after the experiment.

#### AWS fault experiments A to F

These trials change a **disposable** stack. Use a dedicated environment where `LlmServingStack` does not already exist. Never target a retained-data or shared deployment. See the [AWS fault report and local comparison](measurements/aws-break/RESULTS.md).

Prepare the environment, Docker, model bucket, `stack_cdk` and base `opts` as described in sections 3.0–3.4. Start with the base options for the bucket, model key and optional CIDR. Generate one run tag for all four groups. This configuration deletes the lab table and pool at teardown. The first five of seven machine clients rotate through short requests. Two others send B's long inputs.

```bash
run="aws-break-$("$PYTHON" -c 'import secrets, sys; sys.stdout.write(secrets.token_hex(6))')"
dest="measurements/$run"
common=("${opts[@]}" -c machine_count=7 -c retain_data=false)
printf 'Lab tag %s, output directory %s\n' "$run" "$dest"
```

Use the following helper to apply each group's settings and run its trials in order. Each group starts from `common`, so previous overrides cannot leak into the next group. Review the diff before accepting deployment. The helper stops if a command fails.

```bash
run_group() {
  stack_cdk diff "${lab_opts[@]}" || return 1
  stack_cdk deploy "${lab_opts[@]}" --tags "Run=$run" || return 1
  local trial
  for trial in "$@"; do
    "$PYTHON" -B scripts/break_aws.py "$trial" \
      --region "$AWS_REGION" --run "$run" --output-dir "$dest" || return 1
  done
}
```

Run one group at a time. Keep this terminal open so the run tag, destination and options stay in scope. If a group fails, inspect the failure and proceed to cleanup. Do not run subsequent groups against a failed deployment.

**Group 1 · One slot**

```bash
lab_opts=("${common[@]}" -c inference_slots=1)
run_group A1-low A1-high
```

**Group 2 · Four slots with 16,384 total context tokens**

```bash
lab_opts=("${common[@]}" -c inference_slots=4 -c inference_ctx=16384)
run_group B B-cache
```

**Group 3 · Four slots with the default 8,192 total context tokens**

```bash
lab_opts=("${common[@]}")
run_group A4-low A4-high C D E
```

**Group 4 · Thinking enabled**

```bash
lab_opts=("${common[@]}" -c enable_thinking=true)
run_group F
```

The [experiment driver](scripts/break_aws.py) checks the run tag and task settings before sending requests through CloudFront. The [B, C and D adapters](scripts/break_aws_bcd.py) use the [original generators](scripts/break_scenarios.py). The [short-request driver](scripts/break_aws_load.py) reads the actual YAML values of 12 arrivals in 240 seconds and 30 arrivals in 60 seconds. A4-low is the thinking-off control for F.

C temporarily changes the gateway ALB idle timeout to 15 seconds, then restores 60 seconds. E scales inference from one task to two at second 30, measures when the second target becomes healthy, then returns to one task. These trials require permission to modify the lab ALB and ECS service.

Collect telemetry once, **before the log groups are removed**. If you use another terminal, repeat section 0 and set `AWS_REGION`, `run` and `dest` to the original values. Do not regenerate the run tag.

```bash
"$PYTHON" -B scripts/break_aws_metrics.py \
  --region "$AWS_REGION" --run "$run" --output-dir "$dest"
```

Compare request status, visible output, stream endings and proxy metrics. Sampling may miss brief peaks. Each invocation of `break_aws.py` runs one trial. Destroy the disposable deployment immediately after collecting results or when the experiment fails.

### 3.7 Clean up the lab stack

Save sanitized results first. In the original deployment terminal, confirm the account, region, stack ID and any `Run` tag. For the A–F lab, the tag must match `$run`. Stop if the target differs from the deployment you intend to remove.

```bash
aws sts get-caller-identity --query Account --output text
printf 'Region %s\n' "$AWS_REGION"
aws cloudformation describe-stacks --stack-name LlmServingStack \
  --region "$AWS_REGION" --query 'Stacks[0].[StackId,StackStatus,Tags]' --output json
```

The following [CDK destroy](https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-destroy.html) command deletes the stack and keeps the interactive confirmation. For a regular deployment, use the original `opts` array. For an A–F run, use the current `lab_opts` array. Run only the command for the deployment you verified.

```bash
# Regular deployment
stack_cdk destroy "${opts[@]}"
```

```bash
# Disposable A–F lab
stack_cdk destroy "${lab_opts[@]}"
```

Check CloudFormation events if deletion fails. Confirm the final state in CloudFormation and review billing. Retained DynamoDB tables and Cognito pools do not attach automatically to a rebuilt stack. The model bucket is external. Review it, CDK bootstrap assets and ECR images separately. Leave shared course and other projects' resources intact.
