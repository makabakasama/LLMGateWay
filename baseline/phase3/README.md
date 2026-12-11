# Phase 3 性能实验

网关源码冻结在 `377b2b4d4`。一套独立 Compose 项目提供 PostgreSQL 15、Redis、HTTP/1.1 Mock 和三个可切换的网关容器。四组对照分别使用 v0.13.2 发布镜像、源码镜像的普通请求、源码镜像的 Agent Routing 请求及开启预算的请求。完整路径测试单实例和双实例，各自比较独立任务与热点任务。每轮只运行该场景所需的网关。双实例由客户端按工作线程编号轮询，两实例使用相同镜像。

## 测量口径

- 压测工具为 Python `httpx` 异步闭环客户端，每个并发工作线程最多有一个在途请求。所有正常场景发送同一个模型、消息和输出上限，Mock 每次固定等待 50 ms 并返回 10 Tokens。所有对照共用同一商业计费用户、令牌、渠道和 PostgreSQL 实例。独立预算任务按工作线程分配，热点场景共享任务 ID。
- 每轮预热 5 秒，正式窗口 60 秒。吞吐量以窗口内完成的有效成功请求计算。延迟以窗口内发出的全部有效成功请求计算，包括窗口结束后才返回的请求。报告每档三轮的中位数和范围，错误率按三轮的总错误数除以总请求数。原始文件保留逐请求时间戳、状态、实例和账本响应状态。
- 并发档为 1、10、25、50、100、200。每一档依次运行仍未停止升压的场景。满足以下任一条件时，该场景完成当前档后停止升压。三轮中两轮的非预算错误率达到 1%，三轮中两轮的负载发生器 CPU 达到单核 90%，或从并发 25 起，相比上一档吞吐增长低于 10% 且 P95 至少翻倍并超过 100 ms。预算性能轮出现 429 会中止；单独的预算竞争实验接受 429。
- 每轮采集 Docker CPU 和内存、PostgreSQL 活动连接与锁等待、`pg_stat_statements` 的语句延迟和次数，以及网关已公开的预算事务指标。PG 活动连接含空闲状态，能观察数据库侧连接占用。Go 连接池内部的等待次数和排队时长在冻结版本中无独立测点。
- 每轮对比开始和结束时的预算任务快照，用尝试记录重新计算 held 和 used。无错误的预算轮还检查请求数与结算数是否一致，以及每条成功请求是否消耗 10 Tokens。
- 恢复实验在双实例、每轮每类最多 100 条、目标间隔 1 秒的固定配置下进行。分别测试空载积压、在线无积压、在线有积压，正式窗口各重复三次。有积压轮原子插入 2,400 条已持久化收据，并在下一轮开始前确认本轮账本完全结算。早期 12,000 条试跑用于选择能跨过 60 秒采样窗口且可在每轮之间排空的积压规模。

## 复现

需要 Docker Compose、Python 3、`requests`、`httpx`、`matplotlib` 和 `psycopg`。从仓库根目录执行。正式实验串行运行，完整覆盖全部并发档最多需要 126 分钟正式窗口，此外还有预热、容器切换和恢复实验。复用输出目录可以从已完整写入的轮次继续。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
$env:PYTHONDONTWRITEBYTECODE = '1'
python -m pip install --target baseline/.phase3/deps "psycopg[binary]==3.2.13"
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase3:377b2b4 .
python baseline/phase3/benchmark.py --stage pilot --scenarios original agent_routing full_dual_hot
python baseline/phase3/benchmark.py --stage main
python baseline/phase3/recovery.py --concurrency 25
python baseline/phase3/inspect_plans.py
python baseline/phase3/analyze.py baseline/.phase3/main baseline/.phase3/figures --recovery baseline/.phase3/recovery
docker compose -f baseline/phase3/compose.yml stop
```

`environment.json` 保存实验配置与镜像 ID，`journal.jsonl` 保存各场景实测档位及停止原因。各轮的 `.csv.gz` 保存请求级记录，`.json.gz` 保存 PostgreSQL、Docker、Mock、事务和预算快照。恢复实验另存完整排空快照和单独的预算竞争结果。实验使用具名独立卷，原 baseline 容器及历史证据可继续保留。

可按以下命令重跑并发 25 下的双实例事务观测。监控脚本只在准备阶段登录一次管理账户，再使用隔离项目内生成的管理令牌取每轮前后统计。该令牌和测试密码保存在忽略的 `.phase3` 目录中。

```powershell
python baseline/phase3/benchmark.py --levels 25 --scenarios full_dual_independent full_dual_hot --output baseline/.phase3/transaction-probe
```

正式计时结束后，在独立数据库上复跑原有普通请求和 Agent Routing 回归。

```powershell
docker compose -f baseline/compose.yml -f baseline/phase1.compose.yml -f baseline/phase3/regression.compose.yml up -d --wait
$env:BASELINE_GATEWAY_URL = 'http://127.0.0.1:13802'
$env:BASELINE_MOCK_URL = 'http://127.0.0.1:13803'
$env:BASELINE_OUTPUT_DIR = 'baseline/.phase3/regression'
python baseline/check.py
python baseline/check_phase1.py
docker compose -f baseline/compose.yml -f baseline/phase1.compose.yml -f baseline/phase3/regression.compose.yml stop
```
