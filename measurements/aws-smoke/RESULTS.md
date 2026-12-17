# AWS 端到端对话验证

2026-12-16 在 `us-east-1` 使用项目 `.design` 环境运行。通过 CloudFront 默认 HTTPS 地址请求 FastAPI，后端是 ECS Fargate 上的 Qwen3.5-2B Q4_K_M。推理任务使用 4 vCPU、8 GiB 内存、4 个槽位，设置总上下文 8192 token。两次请求依次执行，均使用同一枚 Cognito 机器访问令牌，权限为 `chat/send`。

## 对话结果

| 检查项 | 实测 |
|---|---|
| CloudFront 的 `GET /health` | HTTP 200，返回正常状态并包含 CloudFront 请求标识 |
| 有效请求体、不带令牌的 `POST /v1/chat` | HTTP 401 |
| 第一轮普通 JSON | HTTP 200，正文非空，未拦截，客户端耗时 0.975 秒 |
| 第二轮 SSE 续聊 | HTTP 200，`text/event-stream`，首段正文 0.413 秒，最后一段 3.149 秒，完成 3.340 秒 |
| 流式事件 | 42 个 `delta`，末尾只有一个 `done`，无 `error` |
| 对话归属 | 两次响应的会话 ID 相同。第二轮没有重发历史，模型答出了首轮提供的名字 |
| 缓存 | 两次聊天都返回 `Miss from cloudfront` 和 `Cache-Control: private, no-store, no-transform` |

**第一轮输入**

> My cat is named Mango. Say hello to my cat in one short sentence.

**普通回复**

> Hello, Mango! 🐱

**第二轮输入**

> What was my cat called? Use the name in a two-sentence story about the cat.

**拼接后的流式回复**

> My cat was named Mango. She is an incredibly lively companion who loves to explore every corner of the house.
>
> Evening time brings Mango to the kitchen, where she happily shares her favorite snack with me.

模型记住了名字，实际生成了三句话，超过第二轮要求的两句。网关报告两次输出分别为 8 和 43 个 token，模型首 token 延迟分别为 335.5 和 361.7 毫秒。客户端首段正文耗时从发起请求到读取首个非空增量计算，包含网络和过滤时间。两次样本只能验证功能和此次请求的时间，不能推算吞吐量或延迟分位数。未测试真人网页登录、不同真人账号隔离或并发压力。

## 部署与回收

- 临时私有 S3 桶启用全部公开访问阻止。上传模型 1,280,835,840 字节，耗时 254 秒，分段 ETag 和字节数均与本机匹配。推理初始化容器在 AWS 内下载模型耗时 2.3 秒。
- 首次部署因缺少 Redis 节点数被拒绝，已完成回滚并删除。修复 [Redis 配置](../../cdk/chat_data.py)并增加[模板断言](../../tests/test_cdk.py)后，25 项 CDK 测试通过。第二次部署成功，CDK 报告总用时约 19 分 42 秒。
- 为本次一次性实验指定 `retain_data=false`。以美东时间计，测试于 13:56:58.985 完成，13:56:59.136 发起销毁，相隔约 0.15 秒。等待 CloudFront 删除期间已将两个 ECS 服务的目标任务数调为 0。
- 14:12:56 确认测试栈已销毁。AWS 异步回收用时约 15 分 57 秒。14:13:29 复核首次回滚与成功测试的两个栈实例，状态均为 `DELETE_COMPLETE`。
- 按物理 ID 核对了 CloudFront 分配及 VPC Origin、ECS 集群、ALB、NAT 网关、弹性 IP、VPC、Redis、会话表、用户池、临时密钥以及 S3 模型桶的清理状态。按部署前清单移除了 3 个 ECR 镜像标签、3 个新增的 CDK 引导桶文件和 2 个自动创建的日志组。保留原有 `CDKToolkit` 和本地模型。
