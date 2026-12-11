# Phase 4 Coding-Agent 接入

## 专用凭据和任务登记

专用凭据在 Gateway 的 `tokens.key` 中使用保留前缀 `agent_`，后缀为独立生成的高熵字母数字。请求可使用 `Bearer sk-agent_…`。由运维为已授权账户新建凭据，并按原有规则限制模型、分组和额度。应先升级所有可接受该凭据的 Gateway 实例，再登记和发放凭据。普通 API 令牌的服务端生成方式和请求入口保持兼容，普通用户 API 无法指定其令牌密钥。

通过 `AGENT_ROUTING_CONFIG.tasks` 登记任务，填写真实 `user_id`、`token_id`、候选模型、预留输出和正数 `budget_tokens`。所有 Gateway 实例应读取同一份登记。Coding-Agent 的运维配置再将本地 Worker 任务 ID 映射到已登记的 Gateway 任务 ID。多个 Worker 可以经显式映射共用一个 Gateway 任务预算。

## 请求与响应契约

专用凭据仅允许非流式文本 `POST /v1/chat/completions`，要求各一个 `X-Agent-Task-ID` 和非零 UUID `X-Agent-Request-ID`。独立模型调用使用新 UUID，同一已序列化请求的重放保留原 UUID、任务和请求体。

| 字段 | 语义 |
| --- | --- |
| `X-Agent-Request-ID` | Gateway 回显已解析的 UUID。鉴权或校验较早失败时可能缺省 |
| `X-Agent-Attempt-ID` | 已获授权的尝试标识。内部重试各有独立尝试，响应头反映最后一次已确认授权的尝试 |
| `X-Agent-Budget-Status` | `settled`、`pending_settlement`、`unknown` 或 `receipt_unconfirmed`。处于授权前或提交结果不确定时，响应可能没有 Attempt ID 或状态 |
| `X-Agent-Usage-Source` | `provider` 表示源自 Provider 原响应，`estimated` 表示 Gateway 收到了结果但需估算，`unknown` 表示尚无可归因的原始用量 |
| `X-Agent-Provider-Tokens` | 来源为 `provider` 时的原始用量合计，由 Gateway 在补全响应 Usage 之前取得 |

`pending_settlement` 表示收据已持久化，worker 可以重放结算。`receipt_unconfirmed` 表示收据持久化结果不明。用量来源与结算状态是独立信息。OpenAI 兼容响应体中的 Usage 可能包含 Gateway 补全的值。

| HTTP | `error.code` | 原因 |
| --- | --- | --- |
| 400 | `agent_task_required` / `invalid_agent_request` | 缺少任务、UUID 无效、请求格式不受支持 |
| 403 | `agent_endpoint_forbidden` / `agent_task_forbidden` | 接口受限、任务未登记、归属不匹配或未配置正预算 |
| 409 | `agent_attempt_conflict` | 同一尝试已存在。API 支持防重复派发，重放可能返回冲突 |
| 422 | `agent_no_eligible_model` | 候选未通过现有权限或能力检查 |
| 429 | `agent_budget_exhausted` | 可用任务预算不足或任务处于超额状态 |
| 503 | `agent_budget_unavailable` | 预算存储出错或提交结果不确定 |

通过 Gateway 的 `agent_request` 日志按任务和请求 UUID 找到最后一次 Attempt，按 Attempt ID 关联 PostgreSQL。单个尝试 ID 的派生输入为 `请求 UUID/重试序号/任务 ID`，序号从 1 开始。日志记录状态和标识，凭据由现有认证流程处理。

```mermaid
flowchart LR
    W[Worker PostgreSQL 队列] --> C[Worker 当前任务上下文]
    C --> P[Coding-Agent Gateway transport]
    P --> A[TokenAuth 与专用 Token 限制]
    A --> R[任务归属和 Agent Routing]
    R --> B[原子预算授权]
    B --> M[OpenAI 兼容 Provider]
    M --> S[收据与结算]
    S --> D[(Gateway PostgreSQL)]
    B --> D
    F[Recovery Worker] --> D
    S --> P
    P --> T[Agent 执行轨迹]
```

## 复现 Mock 集成

从 Gateway 仓库根目录运行。使用已有多阶段 Dockerfile，测试使用 Go 1.25.1。Gateway 脚本的 Python 需安装 requests，Coding-Agent 解释器需安装仓库依赖和 pytest。每次运行使用新的 Compose 项目和输出目录。当前脚本使用本地回环端口 13812、13813、13814、13817。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
./baseline/phase4/build_images.ps1

$env:BASELINE_GATEWAY_URL = 'http://127.0.0.1:13812'
$env:BASELINE_OUTPUT_DIR = 'baseline/.phase4/integration'
$env:COMPOSE_PROJECT_NAME = 'agent-gateway-phase4-demo'
$compose = @('-f','baseline/compose.yml','-f','baseline/phase2.compose.yml','-f','baseline/phase4/compose.yml')
docker compose @compose up -d --wait
python baseline/check.py
python baseline/phase4/verify_gateway.py --agent <Coding-Agent checkout> --python <Coding-Agent Python> --output $env:BASELINE_OUTPUT_DIR
docker compose @compose stop
```

Gateway 旧阶段回归沿用 Phase 3.1 的脚本和 Mock。用独立的 `COMPOSE_PROJECT_NAME` 与输出目录，按顺序加载 `baseline/compose.yml`、`baseline/phase2.compose.yml`、`baseline/phase21.compose.yml`、`baseline/phase31/regression.compose.yml`、`baseline/phase4/regression.yml`，将 Phase 4 覆盖文件也加到 `AGENT_EXTRA_COMPOSE`。模型测试镜像为 `llmgateway-phase4-model-test:local`。 [Phase 3.1 回归说明](../phase31/README.md)
