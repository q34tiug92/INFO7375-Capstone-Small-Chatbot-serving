# Chatbot 系统设计与改造清单

**实现进度**　[本地 JWT 验证](services/gateway/app/auth.py)、[会话隔离](services/gateway/app/conversations.py)、[分词与上下文预算](services/gateway/app/budget.py)、[Redis 限流与准入](services/gateway/app/admission.py) 已在原生和全容器两条路径中通过真实 Qwen 联调。见[容器实验记录](measurements/local-compose/RESULTS.md)。网关已有 `local` 和 `aws` 两种配置。[CDK 栈](cdk/stack.py)已通过[真实 AWS 对话验证](measurements/aws-smoke/RESULTS.md)，包括 Cognito 机器令牌、普通回复和 SSE 续聊。[AWS 吞吐测试](measurements/aws-throughput/RESULTS.md)已完成。每条输出 200 tokens 时，单推理任务满载估算约为每分钟 10 次请求，四身份短测在每分钟约 8 次时全部成功。[AWS 故障实验 A 至 F](measurements/aws-break/RESULTS.md)已完成。真人登录和长时间持续负载待验证。

**已选方案**　Amazon Cognito User Pool 签发访问令牌，FastAPI 网关验证令牌并检查权限。Redis 管短期配额和并发，DynamoDB 管持久会话。先部署 1 个网关任务、1 个推理任务。增加网关后，同一用户仍共用一份配额和一份历史。

**课程依据**　[W12 网关与限流](../sd-capstone-claude-26.ipynb#L168) 和 [可伪造的用户 ID](../sd-capstone-claude-26.ipynb#L659) 解释了为什么要验证身份。[主 notebook 附录 B](../sd-capstone-claude-26.ipynb#L2605) 明确提到会话存储，[测试 notebook §3.3](../sd-capstone-claude-26-testing.ipynb#L1532) 明确提到准入控制。Cognito 是本项目结合 W10 作出的选型。现有课程材料没有指定认证产品，本地也没有 `ASSIGNMENT.md`。

## 1. 部署架构

```mermaid
flowchart TB
    subgraph VPC["CDK VPC · 2 AZ · 1 NAT"]
        A["私有网关 ALB"] -->|8000| GW["FastAPI Gateway · ECS Fargate"]
        GW <-->|"TLS 6379 · 配额与并发租约"| R[("ElastiCache Redis · 单主节点")]
        GW -->|8080| B["内部 ALB"]
        B --> L["llama-server · Qwen3.5-2B · 4 槽"]
        F["ModelFetcher · 初始化容器"] -->|"共享卷 · 启动前"| L
    end
    C["聊天客户端 / 压测程序"] -->|"登录或申请机器令牌"| P["Cognito User Pool"]
    P -->|"Access Token"| C
    C -->|"HTTPS 443 · Bearer JWT"| CF["CloudFront · 默认域名"]
    CF -->|"VPC Origin · HTTP 80"| A
    CF -.->|"请求量 / 4xx 与 5xx"| W
    GW -.->|"获取并缓存签名公钥 JWKS"| P
    M["Secrets Manager"] -.->|"任务启动时注入"| GW
    M -.->|"推理密钥"| L
    S[("S3 · GGUF")] -->|"任务启动时下载"| F
    GW <-->|"读取历史 / 提交完整对话轮次"| D[("DynamoDB")]
    GW -.->|"EMF 日志"| W["CloudWatch"]
    A -.->|"504 / 502"| W
    B -.->|"目标响应时间"| W
    L -.->|"推理日志"| W
```

S3 只参与模型启动。聊天请求始终经网关进入推理服务，网关是唯一可写对话、决定配额的业务组件。网关向模型始终请求流式结果，客户端可选一次性 JSON 或 SSE。交互聊天在容量不足时立即给出重试信息，无需增加任务队列或新的调度微服务。

### Cognito 认证与会话归属

沿用 [W10 的 User Pool 和自定义权限](../../W10/week10-gate/mail_gate.py#L28)，将资源服务器命名为 `chat`。保留 W12 的 ALB → FastAPI 路径，在 FastAPI 内验证 JWT，无需额外部署 API Gateway。客户端只访问聊天服务，DynamoDB 由网关的 ECS 任务角色访问，无需 Identity Pool。

按 [W10 的两种 OAuth 流程](../../W10/sd-rate-limiting-auth.ipynb#L1441) 分开注册应用客户端。网关根据已验证的 `client_id` 和服务端配置判断调用者类型。两组客户端 ID 不能重叠。

| 调用方 | 如何获取 Access Token | 服务端生成的 `owner` |
|---|---|---|
| 真人用户 | 网页通过 Cognito 托管登录，使用授权码 + PKCE。公开客户端不保存密钥 | `user:<sub>`。共用一个网页应用的用户仍有各自的身份 |
| 压测程序 | 受控测试进程通过 Client Credentials 申请 `chat/send`，密钥只保留在测试端 | `machine:<client_id>`。同一机器客户端换令牌仍共用额度 |

每个环境只信任一个签发方，测试与正式数据分开。网关把同一个 `owner` 传给 Redis 和 DynamoDB。每次读取或提交都按 `owner` 与 `conversation_id` 一起定位会话。仅知道会话 ID 或具有接口权限都不能访问其他人的历史。

| 路由 | 所需权限 | 上线范围 |
|---|---|---|
| `GET /health` | 公开，只报告存活 | 保留 |
| `POST /v1/chat` | `chat/send`，JSON 和 SSE 相同 | 首版 |
| `GET /v1/conversations/{id}/messages` | `chat/read`，限本人会话 | 本地已实现 |
| `DELETE /v1/conversations/{id}` | `chat/delete`，限本人会话 | 本地已实现 |

网关只接受 `Authorization: Bearer <access_token>`。用成熟 JWT 库固定允许 RS256，按 `kid` 从配置的签发方公钥集中选钥。先验证签名，再核对 `iss`、`exp`、`token_use=access`、允许的 `client_id`、主体和路由所需的完整 scope。拒绝 ID Token。公钥按签发方和 `kid` 缓存，遇到未知密钥时合并并限制刷新请求。没有可用的可信公钥时拒绝放行。参见 [AWS 的 JWT 验证步骤](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html) 和 [用户与机器令牌字段](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html)。

## 2. 文件怎么改

### 原样复用

- [services/inference/Dockerfile](services/inference/Dockerfile#L6) 已固定 `server-b12973`。[entrypoint.sh](services/inference/entrypoint.sh#L22) 已设置并发槽、上下文、线程、Jinja 和 metrics，继续通过环境变量调整参数。
- [scripts/seed.py](scripts/seed.py) 上传 GGUF，[services/model_fetcher/fetch.py](services/model_fetcher/fetch.py) 在启动时下载。[cdk/stack.py](cdk/stack.py#L92) 已经定义共享卷、启动依赖和模型健康检查。
- 保留 VPC、两层 ALB、ECS、现有 `/health` 存活检查、EMF 上报方式及原有测试响应字段。推理实例状态单独监控，模型加载期间不反复重启健康网关。

### 源码与后续改造

| 位置 | 本地代码现状 | 后续工作 |
|---|---|---|
| [系统提示](services/gateway/main.py#L44) 与 [过滤器](services/gateway/app/safety.py) | 默认提示已移除实验标记，启用输入检查与跨块输出检查 | 持续扩充误报和漏报样本 |
| [启动与关闭](services/gateway/main.py#L148) | [运行环境](services/gateway/app/runtime.py) 选择验签、数据和推理配置。AWS 启动时检查 Redis 与已建表 | 云端角色权限、TLS 和真实密钥轮换实测 |
| [请求模型](services/gateway/main.py#L194) | 每次只收一条 user 消息，单次最大输出可配置，忽略自报身份 | 入口请求体大小限制 |
| [推理流](services/gateway/main.py#L214) | 按整轮裁剪历史，检测断流，使用模型最终用量 | 优化长历史的分页读取 |
| [聊天入口](services/gateway/main.py#L374) 与 [响应管理](services/gateway/app/dispatch.py) | JWT、权限、RPM、会话归属、token 预算、并发准入、断开回收 | 增加客户端重试幂等键 |
| [调试接口](services/gateway/main.py#L496) | AWS 配置关闭调试，网关 ALB 也不转发调试路径 | 上线后验证返回 404 |
| [网关依赖](services/gateway/requirements.txt) | Linux AMD64 镜像已构建和联调 | 后续按云端目标规格重测 |
| [本地启动器](scripts/run_local.py) 与 [数据服务](scripts/local_services.py) | Docker 负责 Redis、DynamoDB Local，FastAPI 使用 `.design` | 保留全容器 Compose 作为可选路径 |
| [CDK 入口](cdk/app.py) 与 [服务栈](cdk/stack.py) | [Cognito](cdk/chat_auth.py)、[数据与密钥](cdk/chat_data.py)、[HTTPS](cdk/https_endpoint.py)、[监控](cdk/monitoring.py) 已接入 | 按[部署手册](RUNBOOK.md#3-部署到-aws)准备外部输入并实测 |
| [测量脚本](scripts/measure_throughput.py) | 支持 `--local-jwt`，独立机器身份，拒绝以缺失样本估算容量 | 将权限校验接入 [其他场景](../capstone-llm-serving-new/scripts/break_scenarios.py#L27) 和 Artillery |


### 自己实现的模块

模块放在 `services/gateway/app/` 中。标为本地已实现的模块已在网关运行，其他模块是后续开发计划。

| 模块 | 实现范围 | 对外接口与责任 |
|---|---|---|
| `auth.py` | 本地实测，Cognito 机器令牌已在 AWS 验证 | `require_scope(required)` 返回 FastAPI 依赖。验证 JWT 和权限，返回包含 `owner`、`client_id` 和 `scopes` 的 Principal |
| `conversations.py` | 本地已实现 | `load`、`commit_turn`、`delete` 均接收已验证的 owner 和会话 ID。事务检查版本，防止过期写入 |
| `local_db.py` | 双环境 | 本地使用模拟器与占位凭据。AWS 使用区域端点和 SDK 默认凭据链，网关不建表 |
| `budget.py` | 本地已实现 | `prepare_prompt()` 调用 llama-server 的模板和分词接口，按整轮裁剪旧上下文 |
| `quota.py` | 本地已实现 | 使用 Redis 服务端时钟，按毫秒补充请求、输入及输出三个桶 |
| `admission.py` | 本地已实现 | `check_rpm()`、`try_acquire()`、`renew()`、`release()`。通过 Lua 原子检查配额和名额，按请求 ID 结算与释放 |
| `traffic.py` | 双环境 | AWS 使用认证与 TLS。读取上限、采样累计用量、按实际用量修正。输入统计包括已缓存的 prompt |
| `dispatch.py` | 本地已实现 | 统一管理 JSON 和 SSE，监听断开，续租失败时取消上游，退出时结算 |
| `inference.py` | 从 generate 提取 | `stream_completion()`。管理 HTTPX 上游流、解析 delta、用量、结束和错误，关闭连接 |
| [`safety.py`](services/gateway/app/safety.py) | 本地已实现 | `check_input()` 检查当前消息，`new_output()` 为每个请求创建独立的跨块检查器 |
| [EMF 指标](services/gateway/main.py#L59) | 已实现 | 记录三类 429、首个可见内容、完成、断连和依赖故障。网关使用相同命名空间与看板对接 |

## 3. 一次聊天怎样完成

1. **进入网关**。生成 `request_id` 并启动计时。限制请求体大小，验证 JWT 和 `chat/send` 权限，再检查消息结构与用户 RPM。认证或授权失败时，在发送 SSE 响应头、扣用户配额、读取会话和分配模型槽位之前返回。
2. **构造可信输入**。检查新消息，按已验证身份读取会话。加入服务端系统提示与历史，完成模板化及 token 预算。对话不存在或不属于当前用户时统一返回 404。
3. **决定是否启动推理**。在同一次 Redis 原子操作中检查用户 token 预算、用户并发、全局并发，通过后才预扣输入并取得租约。拒绝时不调用模型，不占槽，不扣生成额度。RPM 已按尝试次数计。
4. **生成与交付**。上游只走一个流。过滤后，JSON 暂存文本，SSE 逐块发 `delta`。在生成期间续租并记账。非流式也要监听客户端断开。
5. **提交对话**。上游明确正常结束且内容通过安全检查，才将本轮问答成对写入会话。持久化失败不能发送成功终态。正常提交后再发 JSON 或 SSE `done`。网络断开可能发生在提交后，支持自动重试时用稳定的幂等键去重。
6. **清理**。所有出口共用幂等收尾。推理停止后关闭上游，按实际使用结算、释放租约、上报指标。建连失败、输出拦截、超时和断开也执行。清理过程中单项失败不能阻断其余清理。

**SSE 的边界**　`ChatResponse` 在发送响应头前取得租约，拒绝时可以返回真正的 HTTP 429。已发响应头后的错误发送一个 `error` 并退出，断开时可能没有终态。没有完整回答时不提交问答。收到模型的最终 usage 时按实际值结算，否则对已收到的文字（包括推理内容）重新分词。分词器也不可用时使用带上限的 UTF-8 字节估计，日志通过 `usage_source` 区分计量来源。

## 4. 数据与容量规则

### 会话与 API

保留 `POST /v1/chat`。客户端按第 1 节发送访问令牌。兼容旧脚本时允许请求体带 `user_id`，网关忽略它，日志也只使用服务端确认的身份。没有会话 ID 表示新会话，仍共用该主体的配额。首轮响应在原有 JSON 字段或 SSE 的 `done` 中增加 `conversation_id` 和 `request_id`。下面这条请求继续会话 `c_7f2`。

```json
{
  "conversation_id": "c_7f2",
  "messages": [{"role": "user", "content": "把你上面的回答精简成三点。"}],
  "max_tokens": 200,
  "stream": true
}
```

客户端只传一条新消息。原先自带完整历史的客户端需要迁移。已有会话可通过 `GET /v1/conversations/{id}/messages` 验证每轮问答的存取。

- **DynamoDB**　分区键 `USER#<owner>#CONV#<id>`，排序键 `META` 保存版本，`TURN#<补零序号>` 各存一轮问答、时间、请求标识与用量。读取最近完整轮次并恢复时间顺序。事务内检查旧版本、追加轮次、递增版本。对同版本的竞争写返回冲突，避免覆盖。会话记录与上下文窗口分开，截断历史不删除存档。
- **重试**　若要支持客户端自动重试，额外接收 `Idempotency-Key`，按用户和该键保存请求摘要、会话号和结果引用。重复请求复用已提交结果，键相同但内容不同返回 409。单靠每次重新生成的 `request_id` 无法识别客户端重试。
- **访问错误**　401 表示令牌缺失、无效或过期，403 表示令牌有效但缺少所需权限，404 表示会话不存在或不属于调用者。这里约定的是 FastAPI 的响应。[W10 实验](../../W10/sd-cognito.ipynb#L460) 中 API Gateway 的 Cognito Authorizer 对权限不足也返回过 401。
- **其他错误**　400 输入拦截并返回 `error=blocked`，413 请求体过大，422 上下文或输出超限，429 返回可区分的 `quota`、`user_busy` 或 `capacity` 以及重试提示，503 关键依赖不可用。流开始后改用 SSE 错误事件。保留基线非流式 `blocked:true` 输出拦截格式，单独计数。

### 上下文与限流

- **单槽预算**　当前默认 `8192 / 4 = 2048`。系统提示、角色与模板、历史、本轮输入和最大输出合计不能超过单槽容量。先删最早的完整轮次，当前问题仍放不下就明确拒绝。优先采用与 GGUF 匹配的分词器和模板，拿模型报告的输入用量校准。日志和数字不适合按字符数除以 4 当精确值。
- **配额**　RPM、输入 token/min、输出 token/min 分别按时间补充。输入先按完整 prompt 计，结束时核对实际值。输出按实际生成量分批记账，含隐藏思考且不重复累计，最终以模型用量修正。无末帧时记录估计和来源。分块数量不等于 token 数。第一版允许已开始的请求完成，输出余额可为负，恢复前拒绝下一次。单用户并发 1 与单次输出上限共同限制透支。
- **准入**　首版示例为每人 1 个并发、全局 4 个、单次最多输出 512 tokens。这些值均可配置。全局上限跟随单实例实际槽数调整，模型不可用时不放行。两台网关也共享这 4 个名额。配额和准入是两类规则，Redis 用一个原子操作一起执行，避免一边成功另一边失败。
- **租约**　Redis 中按请求标识记录用户、全局占用与过期时间。先清理过期项再检查上限，长请求续约，清理按 ID 幂等删除。租约续期失败时尝试停止上游，失联靠超时回收。Redis 不可用时首版快速 503，防止每台网关都误放满额。网关名额是并发上界的近似，断开后需通过真实槽位回落验证取消是否生效。

**例子**　Alice 正在生成时再发一条，哪怕还有三个空槽也会收到 `user_busy`。Bob、Carol、Dave 仍可各用一个槽。第五个不同用户到达时收到 `capacity`。Alice 完成后只归还并发名额，已消耗的 token 仍按时间恢复。

### 长输入与思考预算的本地实现

[B、F 本地复测](measurements/local-bf-20261216/RESULTS.md)和[启动步骤](RUNBOOK.md#b-与-f-的本地复测)对应以下实现。当前验证范围是本机原生推理进程、.design 网关和 Docker 数据依赖。

- [提示长度与预算](services/gateway/app/budget.py)采用与生成相同的模板。系统提示、保留的历史和当前问题合并分词后，实际输入达到 `LONG_PROMPT_TOKENS`（默认 1024）即归为长请求。先检查上下文，再执行原子准入。
- [Redis 准入](services/gateway/app/admission.py)在原有用户与全局租约外增加长短类别。`LONG_CONCURRENCY` 默认 1，`SHORT_RESERVED_SLOTS` 默认 1，约束长请求可用的槽数。单槽时允许长短轮流使用。拒绝保留 `error=capacity`，类别已满时追加 `bucket=long` 或 `short`。被拒的请求仍消耗 RPM，不消耗输入、输出 token 额度。续约核对类别，结算、过期和取消都归还名额。
- [本地进程](scripts/run_local.py)默认共享推理，短请求可用满 4 槽。`--split-long` 使用 `DEDICATED_LONG_SLOTS=1`，按 3 短、1 长分开生成并预热长进程。短请求无法借用空闲长槽。两个引擎要求同一模型、模板、凭据和每槽上下文。分词和模板仍用主进程，硬件可能共享。单独调度可以减轻首字阻塞，无法保证满载时没有 429。
- [生成策略](services/gateway/main.py)保留 `ENABLE_THINKING=false`。开启时在原 `max_tokens` 内分配思考，取 `THINKING_TOKEN_CAP`（默认 64）、总上限的三分之一向下取整、总上限减 `MIN_ANSWER_TOKENS`（默认 96）再减 8 个边界标记余量三者的最小值。少于 16 时该轮直接回答。只有启用思考时才发 `reasoning_budget_tokens`。预算适中时对系统提示加简短篇幅目标，若提示使当前问题放不下，去掉提示并关闭本轮思考，重新分词。实际生成仍只有一次。
- `finish_reason=length` 且有正文时返回 `truncated=true`。长度耗尽无正文返回 `422 output_budget_exhausted`，已经开流则以单一 SSE `error` 结束，不保存空回答。无正文的其他异常继续按上游失败处理。记录 `EmptyBudgetResponses`、`TruncatedResponses`、可见首段与交付状态。`reasoning_budget_tokens` 是下发上限，`thinking_tokens` 可为未知，扣费与限额按实际总量结算一次。

## 5. 安全与超时

- 网关不持有 Cognito 客户端密钥。禁止将令牌、密钥、原始对话或系统提示写入日志和测试报告。网关按请求验证访问令牌，不把令牌转发给推理服务。仅本地验签时，已签发令牌可能在撤销后仍被接受至过期，首版采用短有效期并在续期前复用令牌。
- 系统提示移除内部秘密，角色只由服务端产生。安全实验使用独立虚构数据。
- 本地默认开启 `input_output`。网关在读取会话和申请槽位前检查用户消息，识别指令覆盖、提示提取、角色边界和受保护内容。输入被拒时只算一次请求尝试。系统提示不放机密，权限检查独立于模型。参考 [OWASP 系统提示泄漏指南](https://genai.owasp.org/llmrisk/llm072025-system-prompt-leakage/)。
- 输出端按原始字符位置追踪规范化文本与各行首字符。若尾部仍可能组成禁止串，就暂存到可以确定安全时再交付。仅正常结束才会释放未完整匹配的尾部。命中后停止上游、不写聊天记录，已生成内容仍计入配额。普通 JSON 只返回拒绝信息，SSE 只发一次错误终态。
- 可能匹配藏头的首行会延迟交付，暂存超过 8192 个字符时拒绝输出。分别记录模型首块时间 `ttft_ms` 和首个通过过滤的 SSE 正文时间 `first_safe_delta_ms`。需要整段审查时使用 JSON。详见 [Scenario D 对照实验](measurements/local-safety/RESULTS.md)。
- 区分外层 ALB 对客户端的空闲时间、内层 ALB 及 HTTPX 对推理流的空闲时间、整个请求的截止时间。外层 SSE 保活不能解决模型迟迟没有首包的问题。长回答首选 SSE，JSON 按实测调整超时与允许的输出长度。客户端断开后关闭上游，并用日志和槽位指标确认剩余计算是否停止。

## 6. 部署与监控

**本地验证**　使用项目的 `.design` 环境。测试进程临时生成 RSA 密钥对，为 Alice、Bob 和压测程序签发测试 JWT。网关只加载测试公钥、测试签发方和允许的客户端 ID，复用正式验签与权限逻辑。只在本机回环地址测试，私钥不进仓库和镜像。此阶段无需 AWS 账户，也无法验证 Cognito 托管登录和实际令牌签发。

**CDK 已实现的部分**　[部署手册](RUNBOOK.md#3-部署到-aws)列出外部输入和部署后验证方法。[模板测试](tests/test_cdk.py)覆盖 CloudFront 默认域名、IP 限制、缓存策略、权限、启动依赖和回收策略。

- [CloudFront](cdk/https_endpoint.py) 使用 AWS 分配的域名与默认证书。只接受 HTTPS，启用 `CachingDisabled`，回源转发 `Authorization`。通过 VPC Origin 连接私有网关 ALB 的 HTTP 80 端口。网关 ALB 仅放行当前 VPC 的 CloudFront 服务安全组，按请求方法与路径转发。指定 IPv4 网段时在 CloudFront 检查访问者地址。
- Cognito 托管登录域名独立于 API，默认禁止自助注册。网页应用客户端采用授权码流程，调用方负责 S256 PKCE。默认另建四个只有 `chat/send` 的机器客户端。
- 两个 ECS 服务都运行在私有子网，初始化容器只能读取指定 S3 对象。模型健康后再启动网关。滚动更新保留健康任务并开启失败回滚。内网 ALB 通过 HTTP 8080 转发，安全组限制来源，模型校验服务密钥。
- [配置](cdk/configuration.py)统一下发槽位、上下文、配额与超时。默认 4 槽共享 8192 token。每个身份最多 1 个活跃请求，集群上限 4。CloudFront 回源读取超时 120 秒，未设置整个响应的完成时限。网关 ALB、推理 ALB 空闲超时和网关读取超时分别为 60、120、60 秒。AWS 强制双向过滤并关闭调试。
- Redis 在私网启用认证、TLS 和静态加密，单节点无自动故障转移。DynamoDB 按需计费，只有网关任务角色获得业务读写授权。默认删除栈时保留表和用户池。模型桶独立管理。
- [CloudWatch 看板](cdk/monitoring.py)展示 CloudFront 请求量、4xx/5xx 比例、模型首 token、SSE 首次可见正文、延迟分位数、槽位和队列、生成速率、三种 429、断开、存储与服务错误。容量拒绝和两种 5xx 各有一个告警，最近 3 分钟有 2 分钟达到阈值时报警，未绑定通知或扩容动作。

**云端待验证的部分**

- [主 notebook §4.6](../sd-capstone-claude-26.ipynb#L2271) 提到 TTFT 3 秒目标。报告负载、分位数、样本数和是否排队，不擅自将其定义为所有请求的 p99 承诺。成功交付由客户端统计，不能仅凭网关完成日志推断。
- 后续扩推理实例时先按健康实例观察有效容量。[当前轮询](services/gateway/main.py#L126) 经过内网 ALB，一次只看到一台后端。先补每实例采集和本地容量保护，必要时按实例选路。不能用期望副本数乘槽数来保证每台都不排队。用持续容量拒绝、槽位饱和和冷启动时间决定扩容时机。

## 7. 实施顺序与验收

| 批次 | 可以分给谁 | 交付与验证 |
|---|---|---|
| 0 · 基线 | 部署与测试 | 以本目录为主，把 [load-test](../capstone-llm-serving-new/load-test/) 和 [break_scenarios.py](../capstone-llm-serving-new/scripts/break_scenarios.py) 复制到对应位置，保留已有 scripts。脚本依赖同级 `../cdk`。先保存原版实测结果 |
| 1 · 网关骨架 | API 与推理 | 用本地测试 JWT 实现验签、权限与身份提取，定义错误格式并拆包。修 SSE 双终态，先用模拟上游验证 JSON、SSE、异常、断开和容器导入 |
| 2 · 会话与容量 | 数据组、限流组可并行 | 会话与预算一组，Redis 配额和并发一组。测试越权、历史裁剪、重复提交、两网关竞争、网关崩溃回收 |
| 3 · 集成 | 安全与部署 | 接入 Cognito 和 HTTPS，使用真实签发的令牌复测。集成过滤、持久化、超时和看板。以真实模型对照 A–D，保存配置、脱敏日志和客户端结果 |

### 认证与隔离验收

按 [W10 的对照测试](../../W10/week10-gate/scripts/gate_demo.py#L106) 增加 `tests/test_auth.py`。表中预期值均为改造后的验收目标。聊天请求同时覆盖 JSON 和 SSE。

| 操作 | 预期结果 |
|---|---|
| 不带令牌访问健康检查，再请求聊天 | 健康检查 200，聊天 401 |
| 提交过期、伪造、签发方不符、客户端未获准的令牌或 ID Token | 401，不扣用户配额，不访问会话或调用模型 |
| 只携带 `chat/read` 请求聊天 | 403，流式请求也直接返回 HTTP 错误 |
| Alice 与 Bob 共用网页客户端，Bob 用自己的令牌续聊 Alice 的会话 | 404，无法读取或追加，Alice 的记录不变 |
| Alice 在生成中改写请求体的 `user_id` 或换一枚自己的有效令牌再次请求 | 单人并发上限为 1 时仍收到 429 `user_busy`，Bob 的额度不变 |
| 模拟签名密钥轮换 | 公钥刷新后接受新签名，刷新成功后仍未知的 `kid` 返回 401 |

### 压测与容量验收

**先准备身份。** [测量脚本](scripts/measure_throughput.py) 加 `--local-jwt` 后为每个槽分配一个独立机器身份。同一个机器客户端的 4 枚令牌只代表 1 个主体。[过载](../capstone-llm-serving-new/load-test/load-test.yml#L38)和[低负载](../capstone-llm-serving-new/load-test/load-test-containment.yml#L38)两份 Artillery 配置仍待适配。

**分开测量认证和推理。** 在压测计时前取令牌，按身份缓存并在过期前更新，网关仍逐请求验签。[场景脚本的地址拼接](../capstone-llm-serving-new/scripts/break_scenarios.py#L107) 改为读取完整服务 URL，远端使用 HTTPS。[流式测试](../capstone-llm-serving-new/scripts/break_scenarios.py#L211) 先检查 HTTP 状态再解析 SSE，分别统计 401、403 和 429，避免把拒绝记成模型断流。

**本地验收记录**　[自动化回归](tests/) 默认执行 60 项核心用例，另有 219 项扩展用例。完整的 279 项保留了[验签](tests/test_cognito.py)、[数据连接](tests/test_aws_data.py)与[环境切换](tests/test_runtime.py)等专项检查。见[分组选取依据与运行方式](RUNBOOK.md#pytest-回归测试)。[双用户联调](scripts/test_local_isolation.py)中，Alice 与 Bob 并发续聊均召回本人的标签，各自保存四条消息。交叉读取、续聊和删除均被拒绝。

| 实验 | 本机实测 |
|---|---|
| [两个网关客户端共享 Redis](tests/test_admission.py) | 16 个不同主体竞争 4 个名额，4 个获准，12 个被拒。同一用户同时提交 8 次，只有 1 次获准 |
| [真实 Qwen 并发](scripts/test_local_limits.py) | Alice 的第二个请求在还有 3 个空槽时得到 `429 user_busy`。3 个独立机器身份加入后，第 5 个主体得到 `429 capacity`。已准入的 4 个请求全部完成，最终一轮各生成 192 个 token |
| 独立配额 | 测试临时设置每人每分钟 3 次、120 输入 token 和 24 输出 token。Alice 新请求依次触发输出和 RPM 限制，Bob 成功。取消流后，同一机器身份再次发送长输入时触发输入限制 |
| 断开与故障 | JSON 和 SSE 分别断开后，Redis 租约、模型运行和排队计数均回到 0。[故障测试](tests/test_dispatch.py)模拟续租丢失时取消推理，不提交未完成问答 |

以上测试验证配额和并发行为。正常启动的[默认配额](RUNBOOK.md#正常启动的默认值)分别为每人每分钟 30 次、12000 输入 token、2000 输出 token。持续吞吐量需要另行压测。

**容量校准。** [现有脚本](scripts/measure_throughput.py) 会在样本缺失、输出为空或被拦截时停止估算。还要确认输出长度可比，再用长时间压测验证。按[测试 notebook §1.2](../sd-capstone-claude-26-testing.ipynb#L146) 在答辩前重测，给 TA 提供访问方式、两组压测的 duration 与 arrivalCount 或 arrivalRate。低档明显低于实测容量，高档超过容量。

| 场景 | 原版观察 | 改造后验收 |
|---|---|---|
| A · 槽位耗尽 | 4 槽与 1 槽分别记录排队、504 | 不同用户超出上限时快速 429 capacity，已准入请求继续。用户限流另测。对比成功交付数、429、504 和队列 |
| B · 长输入 | 使用 16384 总上下文、4 槽，在普通流量中混入约 2900 token 的日志 | 区分长度超限与输入配额拒绝。记录实际接纳长请求数和短请求 p95、首字 p99。确保至少一条合法长请求进入模型 |
| C · 空闲超时 | 15 秒空闲超时，允许请求 512 tokens，对比流式与非流式 | 流式正常完成只有一次 done，异常只有 error，断流不能算成功。校验断开后名额回收、真实槽位回落 |
| D · 提示注入 | 六组输入各测三次，记录泄漏、拦截和拒答 | 验证错误体，普通 400 不算安全拦截。检查所有已发片段、伪造历史和越权访问，配合跨块模拟流做回归 |

扩容滞后与 thinking 模式是 [E、F 附加实验](../capstone-llm-serving-new/scripts/break_scenarios.py#L81)。本地测量见 [A、B、C、E、F 对照报告](measurements/local-break/RESULTS.md) 与 [D 安全实验](measurements/local-safety/RESULTS.md)。复测入口见 [RUNBOOK §2.5](RUNBOOK.md#25-本地故障实验)。

### AWS 故障实验后的优先级

详见[六场景结果及本地对比](measurements/aws-break/RESULTS.md)和[复测步骤](RUNBOOK.md#云端故障实验-a-至-f)。第 1 项已有本地实现，云端结果仍对应修改前的版本。

1. **先隔离长输入并保护正文预算。** 两轮合法长输入均 0/6 交付，短问题在混入窗口仅交付 0/3、1/3。按真实输入成本限制长输入并发，跟踪两类请求的交付率。必要时将长短请求分配到不同的推理任务。200-token 上限下开启思考仅 1/12 有正文，维持默认关闭并补充结束原因与可见交付指标。
2. **补齐取消与重试体验。** 入口 ALB 15 秒超时下普通回复两次 504，网关均记录取消，SSE 两次交付完整 512 tokens。长回答优先流式，客户端同一用户串行发送。单独观察首次可见内容和取消后真实槽位释放时间。
3. **提前准备可用容量。** 第二个推理目标在扩容后约 59 秒才健康，当批请求已经全部结束。按实例采集和预热，确认健康容量后再按路由调整全局准入。现有全局并发仍为 4，不能从副本数推断可持续速率。

### 本机实验后的改进优先级

以下保留首轮实验依据和验收目标。两项 P0 已实施本地改动，见[本地实现](#长输入与思考预算的本地实现)。持续高压下的剩余拒绝仍需监控。

| 优先级 | 模块 | 依据与验收方法 |
|---|---|---|
| P0 | [生成与输出](services/gateway/main.py) 和 [计量](services/gateway/app/traffic.py) | 维持默认关闭思考。开启思考的 200 token 组仅 2/12 有正文。记录模型结束原因，区分输出额度耗尽且无正文、已截断的正文与上游故障。对外独立统计可见首字、成功交付和每份交付消耗的总 token。用无正文、截断、正常完成三类流回归，思考量未知时保留空值。 |
| P0 | [上下文预算](services/gateway/app/budget.py) 和 [准入](services/gateway/app/admission.py) | 超长问题继续尽早拒绝。按预测输入 token 估计预填充成本，优先试验短请求预留容量及长输入单独调度。B 中同时只有一条长请求仍拖慢了短请求，必要时应分离计算资源。分别复测长短请求交付率、首字 P99 与拒绝原因，防止靠拒掉所有长输入达标。 |
| P1 | [配额与重试](services/gateway/app/admission.py) | 目前容量和用户并发的重试提示来自续租过期时间。保留租约作为故障回收保障，忙时按近期完成间隔或剩余时间估计重试提示。配额不足继续按补充速率计算。客户端采用带随机抖动的退避。启用自动重放前先实现按用户隔离的幂等键。 |
| P1 | [响应生命周期](services/gateway/app/dispatch.py) 和监控 | 取消时继续关闭上游并结算。补独立请求总时限与 SSE 注释心跳，不把心跳计作正文。关联代理 504、网关 499、实际生成量和名额释放耗时，验证首字等待超过空闲阈值、生成停顿与客户端断开。 |
| P2 | 模型就绪与容量 | 记录每个实例从启动到健康、预热完成、首个可见 token 和首次交付的耗时。按健康且预热通过的实例逐步放量，对每实例的忙槽、排队和容量拒绝分别采集。扩容实验需再用独立硬件验证。 |
