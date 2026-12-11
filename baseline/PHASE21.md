# Phase 2.1 Agent Budget 可靠性加固

每个启用了 Agent 配置的 PostgreSQL 网关独立运行恢复 worker。每轮分三批处理已持久化收据、过期 `RESERVED` 和过期 `DISPATCHED`。每批按时间和尝试 ID 游标推进，每条记录使用独立事务和 `FOR UPDATE SKIP LOCKED`。派发转换使用同一尝试行锁，只有成功提交 `DISPATCHED` 的请求才能调用上游。

- `RESERVED` 回收在同一事务中写入 `RELEASED` 并归还额度。超过期限的记录仍可能先完成合法派发，取决于谁先获得行锁。
- 过期且缺少收据的 `DISPATCHED` 转为 `UNKNOWN`，保留全部预留。可信收据随后到达时仍可正常结算。
- Provider 收据和账本结算分别提交。周期恢复重放已保存的收据，满足原有的幂等结算约束。

默认每 15 秒扫描一次，每类最多 25 条，每条事务最多 2 秒、每轮最多 8 秒。默认 `RESERVED` 阈值为 60 秒，`DISPATCHED` 阈值为 300 秒。对应环境变量为 `AGENT_RECOVERY_INTERVAL_SECONDS`、`AGENT_RECOVERY_BATCH_SIZE`、`AGENT_RESERVED_STALE_SECONDS` 和 `AGENT_ATTEMPT_STALE_SECONDS`。测试配置缩短了阈值并使用每类 2 条的小批量。

## 账本响应、对账和指标

网关保留成功上游响应和原有商业计费的语义，并通过 `X-Agent-Attempt-ID` 与 `X-Agent-Budget-Status` 报告本次尝试。状态为 `settled`、`pending_settlement`、`unknown` 或 `receipt_unconfirmed`。最后一种表示 PostgreSQL 首次写收据的结果无法确认，需要使用持久化记录或提供商证据核对。这条分支仍保留预留，也不会触发上游重试。

有可信用量证据时，Root 用户可通过 `POST /api/agent_budget/reconcile` 提交 `attempt_id`、`actual_tokens`、`evidence` 和 `reason`。接口接受带证据的零用量；生效范围是无已保存实际用量的 `UNKNOWN` 记录。结算和包含操作人、时间、证据及理由的审计写入在同一事务完成。相同证据的重复提交返回 `applied: false`，冲突提交返回 409。证据应引用提供商侧可核对的用量记录。

现有 Root 性能统计接口 `GET /api/performance/stats` 增加 `data.agent_budget`。预留成功、拒绝、未知状态转换和恢复成败是进程级计数。待结算量是共享数据库中的当前数量，查询失败时为 `null`。事务延迟按固定操作统计次数、错误数、总和和最大值，便于计算平均延迟。

## 源码镜像与复现

从仓库根目录执行以下 PowerShell。每次完整复现使用新的 Compose 项目名和输出目录，保留之前的测试数据库。PostgreSQL 故障仅注入测试库；用例会两次强制终止并重新启动测试用第二个网关。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase21:local .
$src = Get-Content Dockerfile -Raw
($src.Substring(0, $src.IndexOf('FROM debian:')) + @'
RUN go version && go test ./middleware ./service ./controller ./relay ./relay/channel/openai
RUN go test -c ./model -o /agent-budget-model.test
FROM scratch
COPY --from=builder2 /agent-budget-model.test /
ENTRYPOINT ["/agent-budget-model.test"]
'@) | docker build -f - --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase21-model-test:local .

$env:COMPOSE_PROJECT_NAME = 'agent-gateway-phase21'
$env:BASELINE_GATEWAY_URL = 'http://127.0.0.1:13812'
$env:BASELINE_MOCK_URL = 'http://127.0.0.1:13813'
$env:BASELINE_OUTPUT_DIR = 'baseline/.phase2/phase21'
$env:AGENT_EXTRA_COMPOSE = 'baseline/phase21.compose.yml'
$env:AGENT_MODEL_TEST_IMAGE = 'llmgateway-phase21-model-test:local'
$env:PYTHONDONTWRITEBYTECODE = '1'
docker compose -f baseline/compose.yml -f baseline/phase2.compose.yml -f baseline/phase21.compose.yml up -d --wait
foreach ($script in 'check', 'check_phase1', 'check_phase2', 'check_phase21') {
    python "baseline/$script.py"
    if ($LASTEXITCODE -ne 0) { throw "Failed: $script" }
}
docker compose -f baseline/compose.yml -f baseline/phase2.compose.yml -f baseline/phase21.compose.yml stop
```

## 验收记录

2026-12-10 两个网关运行同一个 Go 1.25.1 源码镜像并共享 PostgreSQL 15.20。故障注入实测覆盖了派发提交前进程退出、恢复与正常派发争用、结算故障在线解除、首次收据不可写及带审计的重复对账。

两个恢复 worker 分别完成 6 次释放和 6 次结算，同批 24 条记录各有且仅有一次终态转换。重复进行 300,000 Tokens 预算实验，10 个请求每个申请 100,000 Tokens，共放行 3 个，两个实例分别放行 1 个和 2 个。Phase 1 的 15 个场景、Phase 2 回归和普通请求 100 次正式采样均通过。

- [Phase 2.1 原始响应、数据库快照和监控样例](phase21-evidence/reliability-results.json)
- [故障注入日志](phase21-evidence/faults.log)
- [Phase 2 回归结果和实验环境](phase21-evidence/budget-results.json)
- [Phase 1 回归日志](phase21-evidence/check_phase1.log)和[普通请求逐次采样](phase21-evidence/result.json)

仍待验证真实提供商对账、PostgreSQL 故障切换和长时间积压负载。首次收据无可用持久副本时，由 Root 根据外部用量证据对账。
