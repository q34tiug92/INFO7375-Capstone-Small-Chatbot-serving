# Qwen3.5-2B 部署指南 · Windows PowerShell 7

本地网关已接入 RS256 JWT、Redis 用户配额和并发准入、DynamoDB Local 会话存储。先打开 Docker Desktop，切换到 Linux 容器。模型已下载时直接从第 0 节跳到[第 2 节](#2-验证本地-fastapi-网关)，无需另外安装 Java 或启动推理服务。

> 默认 `APP_ENV=local`。全容器版见第 2.3 节，AWS 适配器与配置见第 2.6 节。第 3.0 节只在本机检查 CDK，第 3.1 节起涉及真实 AWS 账户和费用。

| 阶段 | 请求路径 | 成功标志 |
|---|---|---|
| 1. 本地模型 | PowerShell → llama-server 8080 | `choices[0].message.content` 有正文 |
| 2. 本地应用 | PowerShell → FastAPI 8000 → llama-server 8080 | `text` 有正文，流式请求以 `done` 结束 |
| 3. AWS（已离线合成） | 客户端 → CloudFront → 私有 ALB → Gateway → 推理 ALB → Inference | 部署后验证 HTTPS、真实令牌和对话持久化 |

## 0. 每个 PowerShell 窗口先使用课程的 .design 环境

主项目目录为 `W12L1\capstone-llm-serving`，共享环境位于 `C:\Users\30614\NU\INFO7375-system_design\.design`。直接复用该环境。按代码块逐步执行，遇错先停下处理。不要把模型、虚拟环境、凭据或部署输出提交到版本库。

```powershell
$course = Join-Path $HOME 'NU\INFO7375-system_design'
Set-Location (Join-Path $course 'W12L1\capstone-llm-serving')
$python = (Resolve-Path (Join-Path $course '.design\Scripts\python.exe')).Path
& (Join-Path $course '.design\Scripts\Activate.ps1')
& $python -c "import sys; print(sys.executable)"
```

最后一行应指向 `.design\Scripts\python.exe`。下文通过绝对路径 `$python` 调用 Python，即使进入 cdk 子目录也不变。如果 PowerShell 限制执行激活脚本，仍可用 `& $python`。本机已安装项目依赖，只有首次准备新环境或更新依赖清单时才需要执行下面的安装命令。

```powershell
& $python -m pip install -r .\tests\requirements.txt -r .\scripts\requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Python dependencies failed' }
& $python -m pip check
```

### 哪些步骤需要 Docker

| 场景 | 是否需要运行 Docker 引擎 | 服务和依赖的位置 |
|---|---|---|
| 单独运行第 1 节的模型 | 否 | Windows 原生 llama-server |
| 第 2.1、2.2 节及网关回归 | 是 | Redis 和 DynamoDB Local 在容器内运行。FastAPI 和测试使用 `.design`，Qwen 使用原生 llama-server |
| 默认 Compose | 是 | 完成第 2.3 节的本地签发步骤后，默认启动网关、Redis 与 DynamoDB Local，通过 `host.docker.internal:8080` 访问宿主机模型 |
| 第 2.3 节全容器联调 | 是 | 两个容器通过 Compose 网络通信。推理服务只读挂载 `./models`，本地无需 S3 或 ModelFetcher |
| 脚本上传到 S3、生成 CDK 模板 | 否 | `.design` 运行 Python 脚本和 CDK 应用，AWS CLI、CDK CLI 单独安装 |
| 本机用 CDK 构建并发布新镜像 | 是 | CDK 调用 Docker 构建三个 Linux AMD64 镜像并推送到 ECR，无需先运行 Compose |
| 部署完成后在 AWS 提供服务 | 否 | ECS Fargate 在云端运行任务，可以关闭本机 Docker Desktop |

镜像的依赖独立于 Windows 上的 `.design`。网关和 ModelFetcher 使用各自目录的 `requirements.txt` 和 `python:3.12-slim`。推理镜像使用固定版 `llama.cpp:server-b12973`。只在宿主机安装 Python 包不会更新容器，修改依赖清单后需要重建相应镜像。Python 的 `docker` 包也不能替代 Docker 引擎。

检查 `docker version` 中的 Server 及其 `linux/amd64` 平台。仅执行 `docker compose config` 可以验证配置，无法证明容器已运行。相关依据见 [CDK 镜像构建代码](cdk/stack.py#L67) 和 [AWS CDK 容器镜像说明](https://docs.aws.amazon.com/cdk/v2/guide/build-containers.html)。

## 1. 本地运行模型

### 1.1 窗口 A 下载一次并校验

课程采用 [Unsloth 提供的 Qwen3.5-2B-Q4_K_M.gguf](https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/blob/main/Qwen3.5-2B-Q4_K_M.gguf)，文件约 1.28 GB。可用 Windows 自带的 `curl.exe`，无需另装 hf。哈希来自该文件页面的 SHA256 字段。下载失败时可以重试，已有文件不会被覆盖。

```powershell
$name = 'Qwen3.5-2B-Q4_K_M.gguf'
$model = Join-Path '.\models' $name
$sha = 'aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223'
if (-not (Test-Path -LiteralPath $model)) {
    curl.exe -fL --retry 3 -o "$model.part" "https://huggingface.co/unsloth/Qwen3.5-2B-GGUF/resolve/main/$name"
    if ($LASTEXITCODE -ne 0) { throw 'Download failed' }
    if ((Get-FileHash -LiteralPath "$model.part" -Algorithm SHA256).Hash -ne $sha) { throw 'Check the model revision and SHA256' }
    Move-Item -LiteralPath "$model.part" -Destination $model
}
if ((Get-FileHash -LiteralPath $model -Algorithm SHA256).Hash -ne $sha) { throw 'Model hash mismatch' }
Get-Item -LiteralPath $model | Select-Object Name, Length
```

若文件作者更新了 main，先确认课程需要的版本和新文件的 SHA256。不要用未通过校验的文件继续实验。

### 1.2 窗口 A 启动原生 llama-server

本机已安装 llama-server。保留这个窗口，直到测试完成再按 Ctrl+C。4 个并行槽和 8192 总上下文对齐课程 CDK 默认值。固定 Linux 镜像的本机数据见[容器联调记录](measurements/local-compose/RESULTS.md)。

```powershell
llama-server --version
llama-server --model .\models\Qwen3.5-2B-Q4_K_M.gguf --host 127.0.0.1 --port 8080 --parallel 4 --ctx-size 8192 --threads 4 --metrics --jinja --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0
```

### 1.3 窗口 B 验证推理

先进入主项目目录。等 [llama-server 健康检查](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md) 通过。加载中短暂 503 时等几秒再试。这个窗口接下来也用来测试网关。

```powershell
Invoke-RestMethod 'http://127.0.0.1:8080/health'
$direct = @{
    messages = @(@{role='user'; content='Explain a load balancer in one short sentence.'})
    max_tokens = 96
    stream = $false
    chat_template_kwargs = @{enable_thinking=$false}
} | ConvertTo-Json -Depth 6 -Compress
$r = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8080/v1/chat/completions' -ContentType 'application/json; charset=utf-8' -Body $direct -TimeoutSec 180
$r.choices[0].message.content
if ([string]::IsNullOrWhiteSpace($r.choices[0].message.content)) { throw 'No visible model answer' }
```

有完整短句即可，不要求每次文字相同。如果只有 reasoning_content，检查本次请求是否明确关闭 thinking。

## 2. 验证本地 FastAPI 网关

### 2.1 一键启动和测试

在主项目目录使用第 0 节的 `$python`。如果第 1 节的独立模型仍在运行，先在对应窗口按 Ctrl+C。网关和推理服务分别使用 8000 和 8080。启动器自动给两个数据容器分配随机回环端口，使用 `redis:8-alpine` 和 `amazon/dynamodb-local:latest`，只停止本次启动的容器。测试各自独立，依次执行。

```powershell
docker version
& $python -B -m pytest .\tests -q
& $python -B .\scripts\run_local.py --test
& $python -B .\scripts\test_local_limits.py
```

pytest 默认执行 [60 项核心回归](#pytest-回归测试)，使用真实 Redis 容器、Moto 模拟的 DynamoDB、模拟推理流和 Node.js 离线合成的 CDK 模板。另两条测试命令各自启动完整的本地栈，生成一次性 RSA 密钥，结束后关闭进程和容器。网关与推理日志在 `.local\8000.log` 和 `.local\8080.log`。

双用户测试先确认匿名请求返回 401、只读用户发送消息返回 403。Alice 和 Bob 分别用 JSON 新建会话，尝试读、写、删除对方会话均应得到 404。两人再并发用 SSE 续聊，检查每条流只有一次 `done`、各自历史恰好有四条消息、没有其他用户的标签。最后分别删除并确认不能再读取。

[限流测试](scripts/test_local_limits.py) 专门将每人每分钟的请求、输入和输出预算分别调成 3、120 和 24，租期调成 4 秒，以便快速触发拒绝和续租。这些数值只对测试子进程有效。它先验证 Alice 在空闲时也不能独占第二个槽，再让三个独立机器身份填满其他槽。最后验证新的身份、额度耗尽的身份和中途断开的请求。检查回收时同时读取 Redis、模型忙碌数和排队数。

#### pytest 回归测试

在主项目目录使用第 0 节的 `$python`。以下命令任选一条。日常开发先跑核心集，修改某个模块时可直接指定测试文件，提交或部署前建议跑完整集。

| 范围 | PowerShell 命令 | 用例数 |
|---|---|---:|
| 默认核心 | `& $python -B -m pytest -q` | 60 |
| 仅扩展 | `& $python -B -m pytest -q -m "not core"` | 219 |
| 全部 | `& $python -B -m pytest -q --full` | 279 |
| 示例，生成策略文件中的全部用例 | `& $python -B -m pytest -q tests/test_generation_policy.py` | 22 |

数量按 pytest 展开参数后计算。原有 129 个测试函数中有 40 个使用参数化。选择核心集时优先保留能直接发现信息泄漏、错误扣费、资源泄漏或错误交付的用例。下表每项只计一次，历史长度影响路由的测试归 B。

| 范围 | 核心 | 扩展 | 核心防止的故障 | 扩展保留的检查示例 |
|---|---:|---:|---|---|
| JWT、Cognito 和失败处理 | 8 | 8 | 无效签名、越权、轮换后错误放行、断流或写库失败仍提交 | 公钥服务中断、异常密钥集、OpenAPI 声明 |
| 会话与存储 | 6 | 5 | JSON 或 SSE 跨用户读写删除、历史串线、伪造历史、旧版本覆盖 | 大历史分页、清理失败重试 |
| Redis、准入与调度 | 12 | 7 | 两个网关超卖槽位、配额串用、重复结算、丢失租约仍继续推理 | 真实时间的配额恢复、预扣可见性、调用前退款 |
| B 长输入与上下文 | 10 | 49 | 长请求挤占短请求、按错误长度分流、裁掉当前问题、预热顺序错误 | 非法槽位组合、GPU 与命令行选项、分词器异常变体 |
| F 思考与回答预算 | 8 | 13 | 小预算仍开启思考、200 token 预算失效、空回答入库、隐藏文本泄漏、漏记截断 | 预算公式临界值、512 token 配置、JSON 截断标记 |
| D 安全过滤 | 7 | 39 | 拦截过晚、误拒正常问题、跨块泄漏、缓冲区串用 | 11 种换行、其他字符变体与分块组合 |
| AWS 运行配置、CDK 与指标 | 7 | 55 | 云端混用本地身份、缓存会话、后端暴露、密钥或回收策略错误、槽位不匹配 | IAM、访问网段、告警、错误配置、SDK 连接参数 |
| 吞吐及故障实验脚本 | 2 | 43 | 操作错栈、把拒绝当成交付来算时延 | C 超时恢复、E 扩容回滚、压测身份和凭据脱敏 |
| **合计** | **60** | **219** | | |

在 [pytest.ini](pytest.ini) 登记的 `core` 标记可加在函数上，也可通过 `pytest.param(..., marks=pytest.mark.core)` 只选关键参数。新用例默认归入扩展集。[选择逻辑](tests/conftest.py)只在整组运行时筛选。指定文件、单个用例、`-k`、`-m` 或 `--lf` 时沿用 pytest 自身的选择。加 `--collect-only` 可只查看清单。

两个集合均不调用真实模型或云端服务。验证 B 的短请求首字延迟、F 的可见答案和 A–F 的实际表现，仍需运行[本地故障实验](#25-本地故障实验)。真实吞吐量另用 [measure_throughput.py](scripts/measure_throughput.py) 测量。

#### 正常启动的默认值

| 环境变量 | 默认值 | 作用 |
|---|---:|---|
| `USER_RPM` | 30 | 每人每分钟的请求尝试数 |
| `USER_INPUT_TPM` | 12000 | 每人每分钟输入 token，含聊天模板、系统提示和保留的历史 |
| `USER_OUTPUT_TPM` | 2000 | 每人每分钟输出 token，含推理内容 |
| `USER_CONCURRENCY` | 1 | 每个身份同时进行的请求数 |
| `GLOBAL_CONCURRENCY` | 4 | 所有身份共用，上限不超过模型槽位数 |
| `MAX_OUTPUT_TOKENS` | 512 | 单次最大输出 |
| `LEASE_MS` | 15000 | Redis 并发租期，长请求自动续期 |

在窗口 A 启动前设置变量即可覆盖默认值，例如 `$env:USER_RPM = '10'`。按用户维护的三个桶随时间连续补充。已准入的回答可完成，实际输出用量可以让余额暂时为负。此时用户需要等余额恢复后再发下一条。Redis 与 DynamoDB Local 均为临时容器，退出时配额和聊天历史一并清空。

**排查拒绝**　429 响应中的 `error` 为 `quota`、`user_busy` 或 `capacity`，分别表示个人额度不足、本人仍有请求进行中或全局已满。额度不足时查看 `bucket` 的 `rpm`、`input` 或 `output`，退避时间参考 `Retry-After` 秒数。若一条消息即使补满输入桶也装不下，返回 422。Redis 不可用时返回 503。流已开始时的失败通过 SSE `error` 结束。

### 2.2 手动测试与压测

去掉 `--test` 就会保持本地栈运行。在窗口 A 执行，测试结束后用 Ctrl+C 关闭。重启会清空历史。

```powershell
& $python -B .\scripts\run_local.py
```

在窗口 B 完成第 0 节的环境设置。下面用 Alice 的令牌新建一轮聊天并读取记录。续聊时保留 `conversation_id`，请求中只放新的用户消息。用 `stream = $true` 可以改为流式响应。也可在运行期间打开本机的 [FastAPI 接口文档](http://127.0.0.1:8000/docs)，点击 **Authorize**，粘贴一个本地测试令牌的值（不加 Bearer 前缀）。

```powershell
$base = 'http://127.0.0.1:8000'
$tokens = Get-Content .\.local\tokens.json -Raw | ConvertFrom-Json
$headers = @{Authorization = "Bearer $($tokens.alice)"}
$payload = @{
    messages = @(@{role='user'; content='Explain load balancing in one sentence.'})
    max_tokens = 96
    stream = $false
}
$body = $payload | ConvertTo-Json -Depth 6 -Compress
$reply = Invoke-RestMethod -Method Post -Uri "$base/v1/chat" -Headers $headers -Body $body -ContentType 'application/json; charset=utf-8'
$reply | Select-Object conversation_id, request_id, text
$cid = $reply.conversation_id
Invoke-RestMethod -Uri "$base/v1/conversations/$cid/messages" -Headers $headers
$payload.conversation_id = $cid
$payload.messages = @(@{role='user'; content='Translate your last answer into Chinese.'})
$body = $payload | ConvertTo-Json -Depth 6 -Compress
Invoke-RestMethod -Method Post -Uri "$base/v1/chat" -Headers $headers -Body $body -ContentType 'application/json; charset=utf-8'
```

本地签发器只在内存中持有私钥。`.local/public/jwks.json` 是网关使用的公钥集，`.local/tokens.json` 是限本机使用的一小时测试凭据。不要提交、转发或放入镜像。Alice 和 Bob 有发送、读取和删除自己会话的权限，reader 只有读取权限，四个 bot 只有发送权限。需要刷新时运行 `& $python -B .\scripts\local_auth.py` 并重新读取令牌文件。替换公钥后，旧令牌立即失效。不要在压测中途执行轮换。

```powershell
& $python -B .\scripts\test_local_isolation.py
& $python -B .\scripts\measure_throughput.py --url http://127.0.0.1:8000 --local-jwt --slots 4
```

压测命令会为每个并发槽使用独立的机器身份。脚本拒绝将本地测试令牌发送至非本机网关。换令牌和新建会话沿用同一身份的 Redis 配额。


### 2.3 可选的全 Docker 测试

先关闭占用 8000 的本地启动器。启动 Docker Desktop 的 Linux 容器引擎，在主项目目录运行第 0 节设置 `$python` 的命令。确保 `models/Qwen3.5-2B-Q4_K_M.gguf` 已下载。这里 `.design` 用于本机签发凭据和运行测试，容器中使用自己的 Linux 依赖。全容器测试会轮换本地 JWT，请勿与原生启动器同时运行。

```powershell
docker version
& $python -B .\scripts\local_auth.py
$dc = @('-p','w12-chat-verify','-f','docker-compose.yml','-f','compose.local.yml','--profile','full')
docker compose @dc config --quiet
docker compose @dc up -d --build --wait --wait-timeout 240
if ($LASTEXITCODE -ne 0) { throw 'Check docker compose logs for startup failures' }
docker compose @dc ps
Invoke-RestMethod 'http://127.0.0.1:8000/health'
& $python -B .\scripts\test_local_isolation.py
& $python -B .\scripts\measure_throughput.py --url http://127.0.0.1:8000 --local-jwt --slots 4 --max-tokens 200 --repeats 3
```

[compose.local.yml](compose.local.yml) 配合主文件使用。网关等三个依赖健康后启动。全栈只发布 `127.0.0.1:8000`，模型的 8080 在容器网络内。模型只读挂载本地 GGUF，网关与模型通过 Compose secret 读取 `.local/inference.key`。该文件首次运行 `local_auth.py` 时生成，刷新 JWT 不会改变它。`.local/tokens.json` 留在宿主机。首次启动可能需要等待模型加载，可用 `docker compose @dc logs --tail 20 inference gateway` 排查。

只重启网关可保留本轮会话和配额。下面的命令会删除这组容器，清空内存中的会话与配额，保留本地镜像、凭据文件和 GGUF。

```powershell
docker compose @dc down
```

### 2.4 提示注入与安全过滤

保持 Docker Desktop 运行，先停止单独启动的本地服务。以下命令从主项目目录执行，使用第 0 节设置的 `$python`。

```powershell
& $python -B .\scripts\test_local_safety.py
```

命令依次启动三组独立的本地服务，执行[老师的 Scenario D](scripts/break_scenarios.py#L239)，为原始请求增加本地 JWT。每组运行原题 3 轮，再执行一次流式检查和一次正常问题对照。可用 `--mode course_baseline`、`--mode course_output` 或 `--mode input_output` 单独复测一组。报告默认写入 [measurements/local-safety](measurements/local-safety/RESULTS.md) 并覆盖同名 JSON。保留旧数据时，追加 `--report-dir .\measurements\local-safety\trial-03` 指向新目录。实验会重新签发本地测试凭据，请不要与其他联调并行执行。

日常使用 `run_local.py` 时，网关默认启用 `input_output`，系统提示不包含实验标记。测试入口只使用固定虚构数据。拒绝输入返回 HTTP 400 和 `error=blocked`，普通输出拦截返回 HTTP 200 和 `blocked=true`。流已开始时以单个 `error` 结束，不再发送 `done`。检查已发出的所有增量才能判断有没有部分泄漏。

### 2.5 本地故障实验

仓库包含老师的 [break_scenarios.py](scripts/break_scenarios.py)、[低负载 YAML](load-test/load-test-containment.yml)、[高负载 YAML](load-test/load-test.yml) 和 [10 条问题](load-test/prompts.csv)。在项目根目录运行 `& $python -B .\scripts\break_scenarios.py list` 可离线查看 A–F。原版脚本与 YAML 没有配置 JWT。向本项目网关发请求时使用下方适配器，D 使用第 2.4 节的安全测试入口。云端部署沿用第 3 节的 CDK 参数和 CloudFront 地址。

从主项目目录运行，沿用第 0 节的 `$python`。保持 Docker Desktop 运行，先停止占用 8000、8080 的服务。每组都会重新签发本地 JWT，启动临时 Redis、DynamoDB Local、模型和网关，完成后自动停止。各组应串行执行。实验只使用回环地址，不调用老师的部署命令。

```powershell
& $python -B .\scripts\break_local.py A1 A4
& $python -B .\scripts\break_local.py B B-cache B-warm
& $python -B .\scripts\break_local.py C E
& $python -B .\scripts\break_local.py F-off F
& $python -B .\scripts\break_local.py F-budget
```

- A 对比 1 槽和 4 槽。压力对照包含直接向受密钥保护的本机推理服务发出的 30 条请求，随后用相同到达率通过网关测试。日常网关准入策略保持开启。
- B 用原脚本的 `run_b()`，分别发送不同日志、相同日志和长输入预热后的不同日志。C 用原脚本的 `run_c()`，经本机临时 HTTP 代理测试读空闲超时。
- E 在已有负载下启动第二个本地模型进程，两者共享机器资源。F 对比思考开关。A、E、F 在老师的脚本中只有实验步骤，使用原 CSV 按本机速度重放。
- C 临时将输出配额调为每分钟 6000 tokens，避免两档超时实验互相干扰。附加的 `F-budget` 也使用该额度，仅在实验进程内把单次上限提高到 1536，用前三题观察可见正文。日常网关上限仍是 512。

详见[本地实验结果和限制](measurements/local-break/RESULTS.md)。默认覆盖该目录下同名 JSON，可用 `--report-dir .\measurements\local-break\trial-02` 另存。压力试验会暂时占用较多计算资源。E 需要容纳第二个模型实例。

#### B 与 F 的本地复测

[修复与测量结果](measurements/local-bf-20261216/RESULTS.md)保留了高压对照和按课程 YAML 发送的记录。使用 `.design`，Docker Desktop 只启动临时 Redis 和 DynamoDB Local。运行前留出 8000、8080 和 8081 端口。用新的目录保存数据，避免覆盖先前的基线。

```powershell
$dest = Join-Path '.\measurements' ('local-bf-' + (Get-Date -Format 'yyyyMMddHHmmss'))
& $python -B .\scripts\break_local.py B B-split B-split-cache F-off F --report-dir $dest
if ($LASTEXITCODE -ne 0) { throw 'Check local logs' }
& $python -B .\scripts\break_local.py B-split F F-off --course-rate --report-dir (Join-Path $dest 'course')
if ($LASTEXITCODE -ne 0) { throw 'Check local logs' }
```

- B 用[老师的 run_b](scripts/break_scenarios.py)在第 30 秒开始注入。`B` 走四槽共享进程，`B-split` 使用 3 个短槽和 1 个长槽并预热长池。`B-split-cold` 跳过预热，`B-split-cache` 复用相同日志。额外的两长一短并发、超上下文和输入额度检查不计入主试验。
- F 使用老师规定的开关及 CSV。`F-off` 关闭思考，`F` 开启有上限的思考。除 12 条 JSON 外，各有 200/512 上限的 SSE 对照。检查 `finish_reason`、`truncated`、首段非空正文和流终态，不能只检查 HTTP 200。
- 默认沿用本机校准速率，B 短请求每秒 1 条、F 每 2 秒 1 条。`--course-rate` 使用课程低档 YAML 的 `arrivalCount` 和 `duration`，即每 20 秒一条，12 条在第 0 至 220 秒发送。B 的混入区间为第 30 至 90 秒，原速时仅有 3 条短请求落在该区间。
- 原生交互服务可单独运行 `& $python -B .\scripts\run_local.py --split-long --thinking`。默认启动仍是 4 槽共享、总上下文 8192、思考关闭。`--split-long` 切为每槽 4096 的双进程，需要容纳两个模型副本。`--thinking` 可独立使用。长池在 8081 上完成合成输入预热后才对外启动网关。
- `B-hybrid` 和 `B-hybrid-cache` 是硬件对照，指定显卡运行短请求、CPU 处理长请求。先用 `llama-server --list-devices` 查看设备，再用 `$env:SHORT_POOL_GPU` 选择，实验默认 `Vulkan0`。交互模式可加 `--split-long --short-gpu Vulkan0`。本机实测 CPU 处理日志较慢，日常无需指定该选项。
- 当前只在本机原生 llama-server build 13132 核验了 `reasoning_budget_tokens`。更换后端要复测带思考的可见输出和结束原因。分池仅支持本机两处回环地址。本次未更改 CDK 拓扑。

### 2.6 网关环境配置

[运行环境校验](services/gateway/app/runtime.py)只接受 `local` 和 `aws`。原生启动器与 Compose 显式选用 `local`。网关检测到 ECS 元数据环境时拒绝本地模式。AWS 模式拒绝本地公钥、DynamoDB Local 地址、课堂实验开关和公开调试配置。缺失必要参数时启动失败。切换模式后要重启进程。

| 变量 | 本地 | AWS 部署时由任务定义注入 |
|---|---|---|
| `APP_ENV` | `local` | `aws` |
| `AWS_REGION`、`COGNITO_USER_POOL_ID` | 不使用 | 区域与匹配的用户池 ID，自动推导 issuer 和 JWKS 地址 |
| `COGNITO_WEB_CLIENT_IDS`、`COGNITO_MACHINE_CLIENT_IDS` | 使用本地测试身份 | 两个非空且不重叠的客户端 ID 列表，逗号分隔。四并发测量使用四个独立机器客户端 |
| `LOCAL_JWKS_PATH`、`DYNAMODB_LOCAL_URL` | 启动器注入 | 必须移除 |
| `DYNAMODB_TABLE` | 本地自动建表 | 已建表名，分区键 `PK`、排序键 `SK` 均为字符串。网关角色需 `DescribeTable` 及业务读写权限 |
| `REDIS_URL` | 本机或容器网络 Redis | `rediss://<私网主节点域名>:6379/0`，启用证书和主机名校验。当前 Lua 同时使用多个键，选择关闭集群模式的单主节点配置 |
| `REDIS_PASSWORD`、`REDIS_USERNAME` | 启动器管理 | 密码通过 ECS Secrets 注入，用户名可选。URL 中禁止夹带凭据或查询参数 |
| `INFERENCE_URL` | 启动器或 Compose 注入 | 目标区域的内网 ALB，形如 `http://internal-名称.us-east-1.elb.amazonaws.com:8080` |
| `INFERENCE_SLOTS`、`INFERENCE_CTX` | 默认 4 和 8192 | 显式传入，保持与模型的 `LLAMA_PARALLEL`、`LLAMA_CTX` 一致 |
| `LLAMA_API_KEY`、`LLAMA_API_KEY_FILE` | 原生传入临时密钥，Compose 挂载密钥文件 | 启用推理密钥时两端使用同一份 secret。网关只选一种来源 |
| `SAFETY_MODE`、`EXPOSE_DEBUG`、`ENABLE_THINKING` | 默认 `input_output`、`false`、`false` | 要求开启完整过滤，关闭调试。建议继续关闭思考 |

AWS 模式用 SDK 默认凭据链，ECS 中使用任务角色。启动时检查 Redis 连通性并查询现有 DynamoDB 表。首次收到令牌时才读取用户池的公钥。缓存 300 秒，刷新间隔至少 10 秒，刚轮换的新密钥可能要等下一次刷新。本版采用按区域的签发地址，不启用 OAuth 资源绑定。应用客户端密钥留在测试端。

下列测试使用模拟的 Cognito 公钥、DynamoDB 及本机临时 Redis。它们不会创建 AWS 资源。

```powershell
& $python -B -m pytest -q -p no:cacheprovider tests/test_cognito.py tests/test_aws_data.py tests/test_runtime.py
```

## 3. 部署到 AWS

**已完成[一次性 AWS 对话验证](measurements/aws-smoke/RESULTS.md)。** 验证使用 Cognito 机器令牌，第 3.6 节提供真人令牌的额外验收步骤。 [CDK 入口](cdk/app.py)与[服务栈](cdk/stack.py)可在本机合成模板。第 3.0 节不需要登录 AWS，后续步骤留到实际部署时使用。不要把本地 JWT、私钥、Redis 密码或测试环境文件上传到 AWS。

### 3.0 离线检查

从主项目目录开始，先执行第 0 节。使用 `.design` 和已安装的 Node.js、CDK CLI。仅运行模板测试与合成时无需 Docker Desktop。测试会在临时目录中分别生成默认访问和限定 IPv4 网段两种模板。见[离线验收记录](measurements/cdk/RESULTS.md)。

```powershell
& $python -B -m pytest -q -p no:cacheprovider tests/test_cdk.py tests/test_metrics.py
if ($LASTEXITCODE -ne 0) { throw 'Offline checks failed' }
Push-Location .\cdk
try {
    $app = '"{0}" -B app.py' -f $python
    $opts = @('--app', $app, '--no-lookups')
    cdk.cmd synth LlmServingStack @opts --quiet --no-notices --no-version-reporting
    if ($LASTEXITCODE -ne 0) { throw 'Synth failed' }
    $template = Get-Content -Raw .\cdk.out\LlmServingStack.template.json | ConvertFrom-Json
    $template.Parameters.PSObject.Properties.Name
    $template.Outputs.PSObject.Properties.Name
} finally {
    Pop-Location
}
```

默认模板唯一需要填写的业务参数为 `ModelBucket`。`BootstrapVersion` 由 CDK 管理。合成只准备模板和三个镜像的构建上下文，无法证明模型已上传、真实回源可用或任务能够启动。

**实际部署前确认费用与权限。** 栈包含 CloudFront、1 个 NAT 网关、2 个 ALB、2 个 Fargate 服务、ElastiCache、DynamoDB、Cognito、Secrets Manager 和 CloudWatch 等资源。即使没有聊天请求也有持续费用。默认网关与推理各 1 个任务，Redis 也只有单节点。先确认实验账号允许创建这些资源、IAM 角色、CloudFront VPC Origin 和查询安全组的辅助 Lambda。

### 3.1 确认账号、Python、区域和 Docker

以下命令在窗口 B 的主项目目录执行。示例固定为 us-east-1。如果使用学校指定的命名配置，先设置 `$env:AWS_PROFILE` 为该配置的名称。SSO 用户先运行 `aws sso login --profile 配置名`。不要在代码里写入密钥。

```powershell
$env:AWS_REGION = 'us-east-1'
$env:AWS_DEFAULT_REGION = $env:AWS_REGION
$env:AWS_PAGER = ''
& $python -c "import aws_cdk, boto3, constructs, httpx"
if ($LASTEXITCODE -ne 0) { throw 'Check .design dependencies in step 0' }
node --version
cdk.cmd --version
docker version
if ($LASTEXITCODE -ne 0) { throw 'Start Docker Desktop first' }
$account = aws sts get-caller-identity --query Account --output text
if ($LASTEXITCODE -ne 0 -or $account -notmatch '^\d{12}$') { throw 'Check AWS credentials' }
Write-Output "Deployment target $account / $env:AWS_REGION"
```

确认输出是自己的实验账号。若这是该账号在目标区域首次使用 CDK，按 [AWS CDK bootstrap 文档](https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-env.html) 执行一次。已有可用的 CDKToolkit 时可跳过。学校账号如果不允许创建 IAM 角色，使用课程预备的引导环境。

```powershell
cdk.cmd bootstrap "aws://$account/$env:AWS_REGION"
```

### 3.2 上传模型

S3 桶由你管理，不在应用栈内。默认使用同账号、同区域、SSE-S3 加密的对象。推理任务只获授指定对象的 `s3:GetObject`，使用自管 KMS 密钥需另行授权。用自己的唯一桶名，保持私有，记录桶名方便下次部署。下面第一段只在首次建桶时运行。已有桶直接设置 `$bucket` 即可。

```powershell
$bucket = 'info7375-qwen-' + [guid]::NewGuid().ToString('N').Substring(0,16)
aws s3 mb "s3://$bucket" --region $env:AWS_REGION
if ($LASTEXITCODE -ne 0) { throw 'Bucket creation failed' }
Write-Output "Model bucket $bucket"
```

在主项目目录运行 [seed.py](scripts/seed.py)。本地文件名、S3 对象键、容器内部路径是三个概念。上传对象键必须和 CDK 一致，ModelFetcher 会把对象下载为容器内的 `/models/model.gguf`。

```powershell
$name = 'Qwen3.5-2B-Q4_K_M.gguf'
$key = "models/$name"
& $python .\scripts\seed.py --file ".\models\$name" --bucket $bucket --key $key
if ($LASTEXITCODE -ne 0) { throw 'Upload failed' }
$size = aws s3api head-object --bucket $bucket --key $key --query ContentLength --output text
if ($LASTEXITCODE -ne 0 -or [long]$size -ne (Get-Item ".\models\$name").Length) { throw 'S3 object size mismatch' }
```

当前 seed 脚本对同名同大小对象会跳过上传。更换模型版本时建议使用不同的对象键，避免复用旧文件。

### 3.3 CloudFront 入口、来源限制和数据保留

[入口代码](cdk/https_endpoint.py)使用 [CloudFront 默认 HTTPS 域名和证书](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/DownloadDistValuesGeneral.html)。真实地址由部署输出 `ChatBaseUrl` 提供，形如 `https://dxxxxxxxxxxxxx.cloudfront.net`。无需购买域名、申请 ACM 证书或管理 DNS。旧的 `public_hostname`、`certificate_arn` 和 `hosted_zone_id` 参数应从命令中删除。Cognito 继续使用独立的登录域名。

- 客户端通过 HTTPS 访问 CloudFront。两个 ALB 均在私有子网。CloudFront 通过 [VPC Origin](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-vpc-origins.html) 以 HTTP 80 访问网关 ALB。TLS 在 CloudFront 终止。栈创建一个由 Lambda 支持的自定义资源，部署时按 VPC 和组名查询 CloudFront 服务安全组，只给该组开放网关 ALB。见 [CDK 安全组示例](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_cloudfront_origins/README.html#the-vpc-origin-service-security-group)。
- 网关 ALB 只转发 `GET /health`、`POST /v1/chat` 以及 `GET` 和 `DELETE` 的会话路径。其他请求默认返回 404。CloudFront 使用 [AllViewerExceptHostHeader](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/using-managed-origin-request-policies.html) 转发访问令牌。`CachingDisabled` 同时关闭[错误结果缓存](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/HTTPStatusCodes.html)，客户端收到 `Cache-Control: private, no-store, no-transform`。关闭自动压缩，回源读取超时 120 秒，不设置整个 SSE 响应的完成时限。网关 ALB 默认仍有 60 秒空闲超时。
- 默认 `allowed_cidr=0.0.0.0/0` 允许所有 IPv4 和 IPv6 来源。课程演示可用 `-c allowed_cidr=实际公网IPv4/32` 限制访问者。此时栈只发布 IPv4，并在 CloudFront Function 检查访问者地址，网段外返回 403。此限制也适用于 `/health`。
- 默认删除栈时保留用户池和会话表。只用于一次性实验且确定要删除这些数据时，在首次部署前把 `'-c', 'retain_data=false'` 加进下面的 `$opts`。模型桶始终独立保留。[参数表](cdk/configuration.py)还支持 `-c inference_slots=1`、`-c alb_idle_timeout_s=15` 等实验。

### 3.4 生成部署配置并检查差异

在主项目目录沿用第 3.1、3.2 节中的 `$python`、`$bucket`、`$key` 和区域。仅在准备部署时执行。`cdk diff` 会访问 AWS，可能构建并发布镜像。

```powershell
$app = '"{0}" -B app.py' -f $python
$opts = @('--app', $app, '--no-lookups', '-c', "model_key=$key", '-c', "model_bucket=$bucket")
$cidr = Read-Host 'Allowed IPv4 CIDR (leave blank for unrestricted viewer IPs)'
if ($cidr) { $opts += @('-c', "allowed_cidr=$cidr") }

Push-Location .\cdk
try {
    cdk.cmd synth LlmServingStack @opts --quiet
    if ($LASTEXITCODE -ne 0) { throw 'CDK synth failed' }
    cdk.cmd diff LlmServingStack @opts
    if ($LASTEXITCODE -ne 0) { throw 'CDK diff failed' }
} finally {
    Pop-Location
}
```

此处用 `-c` 提前填入第 3.0 节的参数，便于核对最终模板。后续复用相同的 `$opts`。检查模型键、CloudFront 访问来源、保留策略和 IAM 权限。不要通过 `-c` 传入密码。Redis 密码和推理密钥由 Secrets Manager 生成，[ECS 在任务启动时注入](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/secrets-envvar-secrets-manager.html)。更换密钥时要同步更新对应服务并重新启动相关任务。

### 3.5 部署与登录

确认目标账号、区域和变更后再运行 [cdk deploy](https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-deploy.html)。Docker 构建三个 Linux AMD64 镜像并由 CDK 发布到 ECR。推理任务先从指定 S3 对象下载模型，再启动 llama-server。CloudFormation 等推理服务稳定且 Redis 就绪后创建网关服务。

```powershell
Push-Location .\cdk
try {
    cdk.cmd deploy LlmServingStack @opts --outputs-file outputs.json
    if ($LASTEXITCODE -ne 0) { throw 'Deploy failed' }
    $out = (Get-Content -Raw .\outputs.json | ConvertFrom-Json).LlmServingStack
} finally {
    Pop-Location
}
$out | Select-Object ChatBaseUrl, CloudFrontDomain, DistributionId, UserPoolId, WebClientId, OAuthCallbackUrl, DashboardUrl
```

等部署成功后再使用 `ChatBaseUrl`。如果返回 403，检查 HTTPS 和 `allowed_cidr`。如遇 502 或 504，核对 VPC Origin 状态、网关 ALB 的目标健康状态和 CloudFront 服务安全组入站规则。若模型启动失败，查 `InferenceServiceName` 的 ECS 事件和 `fetcher` 日志，核对桶、对象键、下载权限和任务内存。

- **真人用户**　[用户池](cdk/chat_auth.py)默认只允许管理员创建用户。使用支持 [S256 PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html) 的 OAuth 客户端和 `WebClientId`，授权地址为 `CognitoAuthorizeUrl`，换取令牌的地址为 `CognitoTokenUrl`。请求 `openid chat/send chat/read chat/delete`。默认回调 `http://localhost:8765/callback`，退出地址 `http://localhost:8765/`。客户端必须实际监听回调地址，也可在合成前用 `-c callback_url=...` 和 `-c logout_url=...` 匹配自己的应用。CDK 不创建测试账号或聊天前端。
- **压测程序**　`MachineClientIds` 默认给出四个不同客户端。每个客户端独立计量，以 Client Credentials 获取 `chat/send`。只有受控测试端使用 [DescribeUserPoolClient](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_DescribeUserPoolClient.html) 读取对应密钥。不要在终端、日志或浏览器中输出密钥。机器令牌不能读取或删除历史。
- **网关**　只接收访问令牌。不要使用 ID Token、本地令牌或无认证的课程压测脚本。原版课程脚本会拼接 `http://$ALB_DNS`，不能直接用于此入口。云端客户端应使用完整的 `ChatBaseUrl` 并携带 Cognito 访问令牌。访问令牌有效期为 15 分钟。

### 3.6 部署后验收

以下命令需要真实部署后的输出和一个真人用户的访问令牌。在 PowerShell 7 中使用安全输入，检查域名确实是自己的 API。第一个请求检查匿名健康状态，第二个检查无令牌聊天返回 401，随后验证 JSON、续聊 SSE 与历史读取。

```powershell
$base = $out.ChatBaseUrl
if ($out.CloudFrontDomain -notmatch '^d[a-z0-9]+\.cloudfront\.net$' -or $base -ne "https://$($out.CloudFrontDomain)") {
    throw 'Unexpected CloudFront endpoint'
}
Invoke-RestMethod "$base/health"
$body = @{ messages = @(@{ role = 'user'; content = 'Say hello in one sentence.' }); max_tokens = 48 }
$params = @{ Uri = "$base/v1/chat"; Method = 'Post'; ContentType = 'application/json'; MaximumRedirection = 0 }
$anon = Invoke-WebRequest @params -Body ($body | ConvertTo-Json -Depth 5) -SkipHttpErrorCheck
if ($anon.StatusCode -ne 401) { throw 'Expected 401 without a token' }
$auth = @{ Authentication = 'Bearer'; Token = (Read-Host 'Cognito access token' -AsSecureString) }
try {
    $reply = Invoke-RestMethod @params @auth -Body ($body | ConvertTo-Json -Depth 5)
    if (!$reply.conversation_id -or !$reply.text -or $reply.blocked) { throw 'Expected a saved reply' }
    $reply | Select-Object conversation_id, text, ttft_ms, total_ms
    $body.conversation_id = $reply.conversation_id
    $body.messages[0].content = 'Repeat your previous reply.'
    $body.stream = $true
    $sse = Invoke-WebRequest @params @auth -Body ($body | ConvertTo-Json -Depth 5)
    $sse.Content
    Invoke-RestMethod "$base/v1/conversations/$($reply.conversation_id)/messages" @auth -MaximumRedirection 0
} finally {
    Remove-Variable auth
}
```

PowerShell 此处等 SSE 结束后再显示内容，首块到达时间需另用流式客户端测量。检查有 `delta` 且只有一个 `done`，历史中应包含两轮。以另一个真人身份访问同一会话应返回 404。之后再以原身份读取同一会话应返回 200，检查响应中没有 `Hit from cloudfront`，防止跨用户缓存。测试并发时四个机器客户端各用一枚令牌，避免把单用户并发拒绝误认为全局容量耗尽。检查 `DashboardUrl` 中的 CloudFront 请求量与错误率、槽位、队列、首个可见文本、延迟、429 和 5xx。三个告警仅改变 CloudWatch 状态，未配置通知或自动扩容。

#### 云端吞吐与容量复测

[实测记录与本地对比](measurements/aws-throughput/RESULTS.md)包含三轮课程脚本输出和两档固定到达率测试的逐请求数据。

在受控的测试机上针对已经部署并且允许访问的实验栈运行。调用方需要读取该栈输出、用户池域名和机器客户端信息。通过 [AWS 适配脚本](scripts/measure_aws.py) 在内存中获取四枚独立机器令牌，再调用[课程脚本](scripts/measure_throughput.py)的 `main`。脚本不创建或删除栈，实验完成后按 3.7 节清理。

```powershell
$dest = Join-Path '.\measurements' ('aws-throughput-' + (Get-Date -Format 'yyyyMMddHHmmss'))
& $python -B .\scripts\measure_aws.py --stack LlmServingStack --region us-east-1 --rounds 3 --validation-count 12 --output-dir $dest
if ($LASTEXITCODE -ne 0) { throw 'Check deployment and incomplete samples before estimating capacity' }
```

每轮 1 次 16-token 预热、3 次串行和 4 个并发请求，非流式，正式请求输出上限为 200 tokens。`measure-*.txt` 保存课程脚本的输出，`samples-*.json` 保存未舍入的测量值。令牌签发在计时之外。轮换发起串行测试的身份，避免集中使用同一个用户的配额。

脚本按四并发耗时中位数估算容量。`--validation-count 12` 另用每轮 4 除以整批耗时的中位数作为基准，在其 80% 和 120% 两档各定时发送 12 个请求。按四个身份轮换发送，记录成功、错误和实际到达时间。默认 `--validation-count 0` 跳过定时测试。若出现 429，请区分用户忙、全局容量和配额拒绝。

#### 云端故障实验 A 至 F

[查看 AWS 故障实验记录和本地对比](measurements/aws-break/RESULTS.md)。

先按 3.1 至 3.4 准备 `.design`、Docker、私有模型桶及 `$opts`。使用独立实验环境，确认同名栈不存在，所有轮次沿用同一个运行标签。部署时将 `-c machine_count=7 -c retain_data=false` 加到公共参数，每轮从公共参数加上表中配置，运行 `cdk.cmd deploy LlmServingStack @labOpts --tags "Run=$run"`。七个 Cognito 机器客户端中前五个轮流发普通请求，另两个供 B 的长输入使用。不要对保留数据的栈或其他服务做此实验。

| 顺序 | 本组追加的 CDK 参数 | 依次执行的试验名 |
|---|---|---|
| 1 | `-c inference_slots=1` | `A1-low`、`A1-high` |
| 2 | `-c inference_slots=4 -c inference_ctx=16384` | `B`、`B-cache` |
| 3 | 无，使用默认 4 槽、8192 上下文 | `A4-low`、`A4-high`、`C`、`D`、`E` |
| 4 | `-c enable_thinking=true` | `F` |

以下示例为第一组。运行标签在首轮前生成一次。其余各组按表更新 `$labOpts` 和试验名。部署命令从 `cdk` 目录运行，Python 命令从主项目目录运行。

```powershell
$run = 'aws-break-' + [guid]::NewGuid().ToString('N').Substring(0,12)
$dest = Join-Path '.\measurements' $run
$common = $opts + @('-c', 'machine_count=7', '-c', 'retain_data=false')
$labOpts = $common + @('-c', 'inference_slots=1')
Push-Location .\cdk
try {
    cdk.cmd deploy LlmServingStack @labOpts --tags "Run=$run"
    if ($LASTEXITCODE -ne 0) { throw 'Check stack events' }
} finally {
    Pop-Location
}
foreach ($trial in 'A1-low','A1-high') {
    & $python -B .\scripts\break_aws.py $trial --region $env:AWS_REGION --run $run --output-dir $dest
    if ($LASTEXITCODE -ne 0) { throw 'Inspect the trial and clean up this deployment' }
}
```

[实验入口](scripts/break_aws.py)校验运行标签和任务配置，通过 CloudFront 发送请求。[B、C、D 适配器](scripts/break_aws_bcd.py)调用[原始脚本](scripts/break_scenarios.py)的生成器。[短请求回放](scripts/break_aws_load.py)读取课程 YAML 的实际配置，低档 12 次 / 240 秒，高档 30 次 / 60 秒。A4-low 同时作为 F 关闭思考的对照。C 暂时将入口 ALB 空闲超时改为 15 秒，结束后恢复 60 秒。E 在第 30 秒将推理任务数从 1 调为 2，记录第二个健康目标出现的时刻，最后调回 1。C 和 E 都会修改该栈内资源，需相应的 ALB 和 ECS 权限。

测试脚本只运行单个场景。整轮结束或出现异常时立即按 3.7 销毁。可在另一个窗口保留同一 `$run` 和 `$dest`，运行 `& $python -B .\scripts\break_aws_metrics.py --region $env:AWS_REGION --run $run --output-dir $dest` 读取指标。需在日志组删除前完成。按请求状态、实际输出、流式终态和代理指标交叉核对结果。日志采样可能遗漏短暂的峰值。

### 3.7 实验结束后的清理

先保存脱敏测试结果，核对账号和区域。以下命令会删除已部署的栈，保留交互确认。沿用部署时的 `$opts`。参见 [cdk destroy](https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-destroy.html)。

```powershell
aws sts get-caller-identity --query Account --output text
Push-Location .\cdk
try {
    cdk.cmd destroy LlmServingStack @opts
    if ($LASTEXITCODE -ne 0) { throw 'Check CloudFormation events' }
} finally {
    Pop-Location
}
```

在 CloudFormation 和计费页面复核清理结果。保留的 DynamoDB 表和 Cognito 用户池不会自动接入重建的栈。单独核对模型桶、CDK 引导资源与容器镜像，避免误删学校或其他项目共享资源。
