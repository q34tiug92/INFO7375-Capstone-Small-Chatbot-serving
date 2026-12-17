# CloudFront 版 CDK 离线验收

2026-12-16 在项目 `.design` 下验证 [LlmServingStack](../../cdk/stack.py)。合成时禁用 AWS 配置、凭据和元数据查询，使用 `cdk synth --no-lookups`。没有执行 AWS 部署、差异检查、上传或镜像发布。

## 合成结果

| 本机配置 | 资源数 | 模板检查 |
|---|---:|---|
| 默认 | 84 | 业务输入只有 `ModelBucket`。CloudFront 开启 IPv4 与 IPv6。两个 ALB 均为私有 |
| 指定模型桶，IPv4 测试网段 `192.0.2.128/25` | 85 | 增加一个检查访问者 IP 的 CloudFront Function，关闭 IPv6。另验证单槽、15 秒网关 ALB 空闲超时和实验数据删除策略 |

两次合成都没有缺失上下文。每份模板包含 16 项输出和 3 个 Linux AMD64 镜像构建定义。`ChatBaseUrl` 由 `https://` 和 CloudFront 分配的域名组成，`CloudFrontDomain` 和 `DistributionId` 分别是域名和分配 ID。无需自备证书和托管区。真实域名在部署后才可获取。

`cfn-lint` 1.63.0 按 `us-east-1` 检查两份模板，均为 0 个错误、1 条 `W3005` 警告。CDK 为安全组查询辅助 Lambda 同时生成了执行角色的 `DependsOn` 和 `Fn::GetAtt`。二者指向同一角色，静态检查因警告返回退出码 4。保留 CDK 默认依赖，没有屏蔽该警告。CLI 另有未设置可选特性标志的提示。

## 回归与验证范围

- [25 项 CDK 测试](../../tests/test_cdk.py)覆盖默认 HTTPS、访问来源、私有子网和安全组、回源、认证、权限、任务依赖、保留策略和参数校验。Node.js 在本机运行模板内的 CloudFront Function，检查网段边界、网段外 IP 和 IPv6。
- [入口](../../cdk/https_endpoint.py)设置 `CachingDisabled`、`AllViewerExceptHostHeader`，并在响应中要求客户端禁止存储。回源读取超时为 120 秒，关闭自动压缩，未设置整段响应完成时限。模板校验检查了这些配置及 GET、POST、DELETE 的路径组合。
- [11 项指标测试](../../tests/test_metrics.py)覆盖网关事件。看板共 14 个图表，其中新增 CloudFront 请求量和错误率两图，保留 3 个告警。
- 完整回归使用本机 Docker 临时 Redis，最终 **175 项通过**，包括上述测试。首次运行与两个 CDK 合成进程重叠，一项 1.2 秒的 Redis 租约续期测试出现计时失败。未修改租约代码或测试，独立重跑完整套件通过后，该用例又单独连续通过 3 次。Starlette 测试客户端另有 1 条 httpx 弃用提示。

从项目目录复现，先按[部署手册](../../RUNBOOK.md#30-离线检查)准备 `$python`。完整回归需要 Docker Desktop。

```powershell
& $python -B -m pytest -q -p no:cacheprovider --tb=short tests -W error::RuntimeWarning
```

## 后续云端验证

本机合成不执行 CloudFront 服务安全组的动态查询。模板和本地网关测试无法证明真实 CloudFront 的证书、Cognito 签发、跨用户缓存隔离、SSE 首块到达时间或云端吞吐量。后续[真实 AWS 对话验证](../aws-smoke/RESULTS.md)记录了 Redis 节点数修复、Cognito 机器令牌与 SSE 实测。真人身份测试见[部署后验收](../../RUNBOOK.md#36-部署后验收)。
