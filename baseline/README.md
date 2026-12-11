# New API 开发基线与阶段计划

开发分支 agent-gateway 从 v0.13.2 建立，比较点 bee339d279ccecbf8c8a89e14ddbbd902f78bd5d。upstream 指向 QuantumNous/new-api，保留完整 Git 历史与 AGPL-3.0 许可证。选择本次克隆中版本号最高的正式发布标签，以后升级单独验收。可用 git diff v0.13.2 检查已跟踪文件的改动，未跟踪文件见 git status。

## 普通聊天请求的执行路径

| 环节 | 已有行为与源码入口 | 增量改造位置 |
|---|---|---|
| 模型与渠道 | middleware/distributor.go 的 Distribute 解析指定模型并检查令牌模型权限，优先查渠道亲和性，校验渠道可用性及分组模型关系，未命中时进入渠道选择。SetupContextForSelectedChannel 准备适配器上下文。 | 在认证后识别服务端核验的任务，对候选模型逐个执行模型授权、上下文容量及能力过滤，再复用选定模型的渠道逻辑。普通请求继续走原路径。 |
| 渠道重试 | service/channel_select.go 的 CacheGetRandomSatisfiedChannel 按模型、分组及重试次数选渠道，auto 分组可以跨组重试。 | 对重试与首次选择使用相同的硬约束。模型切换时同步更新实际转发模型、价格和预估用量。首版只覆盖非流式聊天。 |
| 亲和性 | service/channel_affinity.go 通过规则提取键，缓存首选渠道 ID；Distribute 在下游处理后按条件记录。 | 复用渠道绑定。在授权的任务范围内另存首选模型。模型亲和性只能在满足硬约束的候选内生效。 |
| 预扣与结算 | service/billing.go 将 BillingSession 挂在 RelayInfo 上。service/billing_session.go 根据钱包或订阅预扣，并处理令牌额度和信任旁路。Settle 以实际计费额度减去预扣额度，依次调整资金来源和令牌额度。互斥锁和状态标志保护当前会话。 | 保留商业计费。任务账本使用原始 Token 数量，独立于价格倍率和信任旁路。分别记录 Provider usage 与估算来源。 |
| 失败与退款 | controller/relay.go 在重试前调用 PreConsumeBilling，最终错误触发会话退款；Refund 标记会话后异步退回预扣。 | 在每次真正派发前持久化独立 attempt。超时和崩溃可能留下已执行但用量未知的尝试，保留预留并对账。上游退款不能作为释放任务预留的依据。 |

## 下一阶段最小可验收任务

1. 为非流式聊天引入任务上下文和两个固定 Mock 模型，覆盖权限、工具能力、上下文窗口和普通客户端兼容性。断言被排除的模型收到零次请求。先验证约束选择，再加入软亲和性。
2. 新增任务预算和调用尝试两类 PostgreSQL 记录。以任务归属和 attempt 唯一键控制重复提交，在同一事务中插入尝试并条件更新可分配额度。结算也在一个事务中更新尝试状态和任务计数。Redis 继续服务上游缓存。
3. 两个网关实例共享有 30 万可分配 Token 的任务，十个独立尝试各申请 10 万，要求恰好三个成功。重复结算同一尝试一次生效；模拟已派发后断连，要求未知用量保留。此后再测并发与恢复开销。

## 本地复现

新实验项目在启动 Compose 前，在同一个 PowerShell 会话生成隔离 PostgreSQL 口令。复用同一实验卷时需要原来的口令。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
```

在仓库根目录运行 docker compose -f baseline/compose.yml up -d。管理入口只绑定 127.0.0.1:13801。运行 python baseline/check.py（需要 requests）初始化独立环境并采样。测试管理员名 baseline，随机密码位于忽略提交的 baseline/.local-password。保留此文件以复用数据库。脚本创建本地 Mock 渠道和专用令牌，核验返回内容与 usage，预热 5 次后顺序测 100 次。result.json 保存每次延迟及最近秩分位数。用 docker compose -f baseline/compose.yml stop 可停止实例并保留数据。

测试覆盖本机 HTTP 客户端到网关再到 Mock 的非流式请求。串行吞吐仅供相同环境和请求负载对照。阶段内尚未验证 SSE、多实例一致性或真实 Agent 完成率。本地 Go 为 1.20.2 windows/386，源码要求 1.25.1，本次使用上游发布镜像。

## 2026-12-10 实测

四个服务启动成功。首次建库时网关尚未就绪，新增渠道后默认 60 秒周期的内存渠道缓存也需要刷新。脚本已分别等待 API 就绪和 Mock 可路由。就绪后的 100/100 次正式采样均返回 mock-ok 和 10 Tokens。串行请求 P50 179.32 ms、P95 226.63 ms、P99 302.84 ms，按请求耗时计算 5.23 请求/秒。日志显示本轮钱包命中信任旁路，预扣为零，随后按实际额度补扣；本轮没有测得非零预扣和失败退款的运行结果。重复对照可使用 docker compose -f baseline/images.lock.yml up -d 固定镜像。任务预算与任务级选模仍处于方案阶段。

## Phase 1 Agent 路由

带有 `X-Agent-Task-ID` 的 `POST /v1/chat/completions` 请求启用 Agent 路由。网关沿用 API 令牌认证，按任务 ID 查服务端环境变量 `AGENT_ROUTING_CONFIG`，匹配已认证的用户 ID 和令牌 ID。候选模型顺序、工具要求和输出预留均在服务端登记。客户端的 `model` 字段由选定模型覆盖。任务配置示例见 [phase1.compose.yml](phase1.compose.yml)，更新配置需要重启网关。

模型依次通过令牌和分组授权、工具能力及容量校验。容量检查按规范化请求的 UTF-8 字节数加对话封装余量估算输入，输出按任务预留与请求上限中较大的一项计算。缺少显式输出上限时，网关把任务预留作为请求上限。估算可能提前拒绝部分原本可容纳的文本，实际提供商的分词与封装开销需单独验证。

Agent 路径当前支持直接 OpenAI 兼容 Chat Completions 渠道、字符串消息内容、函数工具和单个非流式补全。渠道改写模型、注入系统提示、应用参数覆盖或转换到 Responses 时会在派发前失败。请求依次经过 TokenAuth、原有限流、Agent Router 和 Distributor。Agent Router 将重写后的 JSON 写入 BodyStorage，随后 Relay 使用选定模型生成 RelayInfo、计费和执行同模型渠道重试。

在仓库根目录运行以下 PowerShell 命令。首次运行使用独立的 Phase 1 数据库，普通基线结果写入 `baseline/.phase1/result.json`。

Phase 1 Mock 的本机监听地址为 `127.0.0.1:13803`。从 `GET /requests` 可读到按模型累计的调用数和每个模型最近 16 次收到的 JSON 请求体。验收脚本用这份记录核对工具参数、输出上限、被过滤模型的零调用，以及重试前后的上游请求体。

```powershell
docker build --target builder2 --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase1-builder:local .
docker run --rm llmgateway-phase1-builder:local go test ./middleware ./router ./relay ./controller
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase1:local .
docker compose -f baseline/compose.yml -f baseline/phase1.compose.yml up -d
$env:BASELINE_GATEWAY_URL = "http://127.0.0.1:13802"
$env:BASELINE_OUTPUT_DIR = "baseline/.phase1"
python baseline/check.py
python baseline/check_phase1.py
docker compose -f baseline/compose.yml -f baseline/phase1.compose.yml stop
```

### Phase 1 验收记录

2026-12-10 使用 Go 1.25.1 从当前源码构建 `llmgateway-phase1:local`。Go 相关包检查通过，普通请求 100/100 次正式采样成功。15 个端到端场景通过，每个成功请求按请求 ID 核对了计费日志中的模型。无工具能力、容量不足或令牌不允许的模型均收到零次请求。开启一次重试后模拟上游 HTTP 500，原模型收到两次相同的请求体，另一模型收到零次。
