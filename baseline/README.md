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

在仓库根目录运行 docker compose -f baseline/compose.yml up -d。管理入口只绑定 127.0.0.1:13801。运行 python baseline/check.py（需要 requests）初始化独立环境并采样。测试管理员名 baseline，随机密码位于忽略提交的 baseline/.local-password。保留此文件以复用数据库。脚本创建本地 Mock 渠道和专用令牌，核验返回内容与 usage，预热 5 次后顺序测 100 次。result.json 保存每次延迟及最近秩分位数。用 docker compose -f baseline/compose.yml stop 可停止实例并保留数据。

测试覆盖本机 HTTP 客户端到网关再到 Mock 的非流式请求。串行吞吐仅供相同环境和请求负载对照。阶段内尚未验证 SSE、多实例一致性或真实 Agent 完成率。本地 Go 为 1.20.2 windows/386，源码要求 1.25.1，本次使用上游发布镜像。

## 2026-12-10 实测

四个服务启动成功。首次建库时网关尚未就绪，新增渠道后默认 60 秒周期的内存渠道缓存也需要刷新。脚本已分别等待 API 就绪和 Mock 可路由。就绪后的 100/100 次正式采样均返回 mock-ok 和 10 Tokens。串行请求 P50 179.32 ms、P95 226.63 ms、P99 302.84 ms，按请求耗时计算 5.23 请求/秒。日志显示本轮钱包命中信任旁路，预扣为零，随后按实际额度补扣；本轮没有测得非零预扣和失败退款的运行结果。重复对照可使用 docker compose -f baseline/images.lock.yml up -d 固定镜像。任务预算与任务级选模仍处于方案阶段。
