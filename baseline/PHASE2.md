# Phase 2 分布式任务 Token 预算

Phase 2.1 的周期恢复、响应头和人工对账见 [可靠性加固](PHASE21.md)。下文保留 Phase 2 首次验收的实现和实测记录。

预算任务通过已有的 `AGENT_ROUTING_CONFIG` 初始化。为任务配置正数 `budget_tokens` 即可创建 PostgreSQL 任务记录。已有记录的归属必须匹配，重启时以数据库中的预算和计数为准。建议两个实例使用相同的任务配置，由主实例先迁移，再启动从实例。Phase 1 任务沿用原有配置，已持久化的任务即使在某个实例的配置中省略预算也仍然执行预算检查。

预留值为 Phase 1 保守输入估算加输出预留。每个实际 HTTP 派发前，在 PostgreSQL 事务中插入唯一尝试记录并条件增加任务的预留。预留成功后先持久化 `DISPATCHED`，再调用上游。每次内部重试使用独立记录，同一个任务内复用可选的 UUID 请求头 `X-Agent-Request-ID` 会拒绝已记录的重复派发。

| 状态 | 预算处理 |
| --- | --- |
| `RESERVED` | 已预留，尚未授权派发 |
| `DISPATCHED` | 已授权派发，保留预留 |
| `SETTLED` | 同一事务中扣减预留并累加实际用量，重复结算无副作用 |
| `RELEASED` | 确认仍处于 `RESERVED` 时可安全归还预留 |
| `UNKNOWN` | 超时、异常或缺少可信 Provider Usage，继续保留预留 |

`OpenaiHandler` 在响应写出前保存原始 Provider Usage。本地估算单独记录，供人工核对。使用量收据单独提交，结算事务失败时，重启配置了预算任务的实例可以重放已保存的收据。过期的 `DISPATCHED` 会被标记为 `UNKNOWN`，仍保留预算。若首次收据写入时 PostgreSQL 不可用，已持久化的预留继续占用预算，后续需要核对提供商记录。实际用量超过预留时按原值记录，并暂停该任务的新派发以便核对。

## 复现

在仓库根目录执行以下 PowerShell 命令。每轮 Phase 2 验证使用新的 Compose 项目名和输出目录。网关端口为 13812 和 13814，Mock 端口为 13813。脚本会在测试库注入事务故障，并强制终止第二个测试网关。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase2:local .
$dockerSource = Get-Content Dockerfile -Raw
$runtimeStart = $dockerSource.IndexOf('FROM debian:')
$dockerSource.Substring(0, $runtimeStart) + @'
RUN go version && go test ./middleware ./service ./controller ./relay ./relay/channel/openai
RUN go test -c ./model -o /agent-budget-model.test
FROM scratch
COPY --from=builder2 /agent-budget-model.test /
ENTRYPOINT ["/agent-budget-model.test"]
'@ | docker build -f - --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase2-model-test:local .

$env:COMPOSE_PROJECT_NAME = 'agent-gateway-phase2'
$env:BASELINE_GATEWAY_URL = 'http://127.0.0.1:13812'
$env:BASELINE_MOCK_URL = 'http://127.0.0.1:13813'
$env:BASELINE_OUTPUT_DIR = 'baseline/.phase2'
docker compose -f baseline/compose.yml -f baseline/phase2.compose.yml up -d
python baseline/check.py
python baseline/check_phase1.py
python baseline/check_phase2.py
docker compose -f baseline/compose.yml -f baseline/phase2.compose.yml stop
```

脚本将数据库快照、HTTP 结果、Mock 调用差值和实验环境写入 `budget-results.json`。普通请求的逐次采样位于同一输出目录的 `result.json`。

## 验收记录

2026-12-10 使用 Go 1.25.1 构建源码镜像。两个实例运行同一镜像并共享 PostgreSQL 15.20。10 个客户端请求各申请 100,000 Tokens，任务总预算为 300,000 Tokens。3 个请求返回 200，7 个返回 429，上游记录 3 次，数据库最终结算 300,000 Tokens。

真实 PostgreSQL 模型测试覆盖重复预留、重复结算、重复释放和归属校验。端到端验证额外覆盖回放、释放差额、缺失 Usage、超时、强制终止进程、超额用量、事务回滚、恢复结算和同模型重试。Phase 1 的 15 个场景继续通过，普通请求正式采样 100/100 通过。

- [HTTP 与数据库原始记录及环境](phase2-evidence/budget-results.json)
- [Phase 1 回归日志](phase2-evidence/phase1.log)
- [普通请求逐次采样](phase2-evidence/ordinary-result.json)
