# Phase 4 集成验收

Gateway 从 `e5444311a` 增量构建，预算授权 SQL、收据和结算事务及恢复机制沿用 Phase 3.1。Coding-Agent 从 V0.7 的 `391963c` 接入。使用 Go 1.25.1 源码镜像、共享 PostgreSQL 15、双 Gateway、可编程 Mock 和 Coding-Agent 本机 Worker 池。Worker 队列使用独立数据库。 [接口、配置和复现说明](README.md)

## Mock 验收

| 场景 | 观测结果 |
| --- | --- |
| 真实修复循环 | 从持久化队列领取任务后执行 5 次模型决策，顺序为运行失败测试、读取代码、按快照改代码、重跑通过、finish。最终固定检查再次通过。变更仅包含 `calc.py`，本地按 Provider 实报记 50 Tokens |
| 多任务并行 | 两个 Worker 各有独立的 Gateway 任务和 UUID，Mock 两次请求确实重叠 |
| 共享任务并发 | 两个 Worker 映射到同一个任务，UUID 各自独立且 Mock 请求重叠。另用两台 Gateway 请求仅够一个尝试的共享预算，得到一个 200 和一个 429，Mock 只收到一次 |
| 预算耗尽 | Worker 在首次预算拒绝后以 `agent_budget_exhausted` 结束，零 Mock 调用 |
| 重复请求 | 同一 UUID 先获 200，用另一台 Gateway 重放得到 409，只有一次 Mock 调用 |
| 越权和绕过 | 14 项错误输入或接口拒绝，涵盖缺任务、缺 UUID、无预算任务、错误凭据归属和替代模型接口。所有用例 Mock 调用增量为零 |
| 超时 | 客户端截止后，同一 UUID 重放被拒。原尝试变为 `UNKNOWN` 并保留 100,000 Tokens，Mock 仅有一次调用 |
| 用量来源 | Mock 省略 Usage 并伪造 Gateway 用量响应头。Gateway 丢弃伪造值并标记 `estimated`。真实 Worker 的另一个缺用量请求使用本地保守估算，Provider 实报记账为零 |
| 结算故障恢复 | 注入 PostgreSQL 结算失败，HTTP 返回 `pending_settlement`，原始收据保留。移除故障后 worker 在线恢复到 `SETTLED`，Mock 仍只有一次调用 |

验收关联了 Coding-Agent 轨迹的任务 ID 与 UUID、Gateway 结构化日志、Attempt 和 PostgreSQL 用量。Mock 同时记录了不存在转发给上游的任务 ID 或请求 UUID。修复使用自建仓库，结果说明集成链路和固定测试通过。

[Worker 轨迹摘录](evidence/worker.json) · [Gateway、Mock 和账本快照](evidence/gateway.json) · [Gateway 关联日志](evidence/gateway-requests.log) · [修复补丁](evidence/repair.patch)

## 回归与运行边界

Gateway 普通请求 100/100，Phase 1 验收 15/15，Phase 2、Phase 2.1 和两项 PostgreSQL 提交确认故障用例使用 Phase 4 镜像重跑并通过。Go middleware、service、controller 测试通过，relay 两个受影响包编译通过。 [回归记录](evidence/regression/)

Coding-Agent 的待提交源码独立导出后，Provider 回归 27 项、Gateway transport 与 Coding budget、Task execution、Worker 日志回归 33 项通过。另以测试数据库和 Redis 重跑 11 项 Worker 授权测试并通过。Gateway transport 的独立用例还覆盖了真实客户端超时、拒绝重定向、同一 UUID 重放和普通路径拒绝使用专用凭据。

在 Windows 上，Provider 重试测试的环境隔离会清掉 Git 的空值配置，和 Worker 测试放在同一进程时，合成仓库初始化曾失败。随后分进程运行回归。

首次干净源码复跑通过了 Worker 修复与账本核对，但共享任务的 Mock 请求相隔约 1.14 秒，超出原先的 0.7 秒响应延迟，未满足重叠条件。测试夹具随后改用并发屏障，要求两次请求都进入 Mock 后才返回。使用相同的待提交 Agent 源码和全新数据库重跑后，七个 Worker 任务及所有 Gateway 场景均通过。 [首次重叠断言记录](evidence/initial-overlap-failure.log) · [最终运行记录](evidence/console.log) · [环境与源码标识](evidence/environment.json)

没有配置可证明具有额度的真实 Gateway 专用任务和凭据，因此本阶段未运行真实模型编码任务。真实提供商行为、生产网络故障及长期运行尚未验收。
