# Phase 3.1 PostgreSQL 热点优化

A 直接构建 `b34ecdd25`，B 构建本目录随附提交。性能实验共用 Phase 3 的 PostgreSQL 15.20、Redis、50 ms Mock、请求体和持久化配置。并发为 1、10、25，三轮各 60 秒，按配对交替切换 A 和 B。每个版本均运行两台网关。预算上限为 1 万亿 Tokens。

| 场景 | 商业账户 | Token | 预算任务 |
| --- | --- | --- | --- |
| 单账户、独立任务 | 一个共享账户 | 每个并发客户端独立 | 每个并发客户端独立 |
| 多账户、独立任务 | 每个并发客户端独立 | 每个并发客户端独立 | 每个并发客户端独立 |
| 热点任务 | 一个共享账户 | 一个共享 Token | 一个共享任务 |

单账户与多账户场景保持 Token 分布一致。热点任务依然绑定单一账户和 Token，符合原有归属规则。SQL 语句次数来自 `pg_stat_statements`，锁等待来自 PostgreSQL 会话采样。B 的 `/api/performance/stats` 同时暴露 `database/sql.DBStats` 和预算事务的 Begin、事务体和 Commit 计时。A 保持冻结，因此其 Go 连接池等待和分阶段 Commit 耗时为空。两组均保留 PostgreSQL 连接数及原有预算事务总耗时。单独的行锁探针观察行锁内触发器至提交可见的区间，包含通知观察延迟。

B 在同一 PostgreSQL 事务内通过数据修改 CTE 验证所有权、插入唯一 `DISPATCHED` 尝试并执行条件预算更新。任何授权失败都回滚插入。HTTP 派发必须等到收到成功提交结果。收据与结算各自提交。测试代理仅在正确性环境截断或扣住已提交事务的成功回复，用于验证不明提交和进程退出时的行为。旧 `RESERVED` 记录仍由 worker 安全释放，回归用例向同一批恢复夹具中注入旧格式记录。

## 复现

从仓库根目录执行。需要 Python 3.12 或更新版本、Docker Compose、`requests`、`httpx`、`matplotlib` 和测试用 `psycopg`。

```powershell
$env:AGENT_LAB_DB_PASSWORD = python -c 'import secrets; print(secrets.token_hex(24))'
$env:PYTHONDONTWRITEBYTECODE='1'
python -m pip install --target baseline/.phase3/deps "psycopg[binary]==3.2.13"
New-Item -ItemType Directory -Force baseline/.phase31 | Out-Null
./baseline/phase31/build_images.ps1

# 先完成功能与 PostgreSQL 提交边界回归，随后关闭该测试项目。
$env:COMPOSE_PROJECT_NAME='agent-gateway-phase31-verified'
$env:AGENT_EXTRA_COMPOSE='baseline/phase21.compose.yml,baseline/phase31/regression.compose.yml'
$env:AGENT_ATOMIC_DISPATCH='1'
$env:AGENT_MODEL_TEST_IMAGE='llmgateway-phase31-model-test:local'
$env:BASELINE_GATEWAY_URL='http://127.0.0.1:13812'
$env:BASELINE_MOCK_URL='http://127.0.0.1:13813'
$env:BASELINE_OUTPUT_DIR='baseline/.phase31/verified-regression'
$reg=@('-f','baseline/compose.yml','-f','baseline/phase2.compose.yml','-f','baseline/phase21.compose.yml','-f','baseline/phase31/regression.compose.yml')
docker compose @reg up -d --wait --wait-timeout 90
foreach ($test in 'check','check_phase1','check_phase2','check_phase21','phase31/check_commit_boundary') {
    python "baseline/$test.py"
    if ($LASTEXITCODE -ne 0) { throw "Failed: $test" }
}
docker compose @reg stop
Remove-Item Env:COMPOSE_PROJECT_NAME

python baseline/phase31/benchmark_ab.py --pilot
python baseline/phase31/benchmark_ab.py
python baseline/phase31/lock_probe.py
python baseline/phase31/verify_evidence.py baseline/.phase31/formal
python baseline/phase31/analyze_ab.py baseline/.phase31/formal baseline/.phase31/figures
docker compose -f baseline/phase3/compose.yml -f baseline/phase31/compose.yml stop
```

正式采样需要 54 分钟，此外还有容器切换和预热。复用同一输出目录可跳过已经完整保存的轮次。修改镜像、数据库配置或负载后请使用新的输出目录。整套回归请使用新项目名和对应输出目录，避免重用故障用例的预算记录。源码构建使用 Git 归档，工作区未跟踪文件和测试凭据留在本地。

## 已确认提交后崩溃专项

正式采样结束并停止其 Compose 项目后执行。测试在 B 的临时构建副本注入退出点，正常回归和压测镜像使用原来的 B 标签和源码。

```powershell
$crash = 'baseline/.phase31/source-post-ack'
Copy-Item -LiteralPath (Get-Content baseline/.phase31/build-path-b) -Destination $crash -Recurse
python baseline/phase31/post_ack_fault.py --patch-test-context $crash
docker build --build-arg GO_BUILDER_IMAGE=golang:1.25.1-alpine -t llmgateway-phase31:post-ack-fault $crash
$env:PHASE31_SECONDARY_IMAGE='llmgateway-phase31:post-ack-fault'
$env:COMPOSE_PROJECT_NAME='agent-gateway-phase31-post-ack'
$env:BASELINE_OUTPUT_DIR='baseline/.phase31/post-ack-regression'
docker compose @reg up -d --wait --wait-timeout 90
foreach ($test in 'check','check_phase1','phase31/post_ack_fault') {
    python "baseline/$test.py"
    if ($LASTEXITCODE -ne 0) { throw "Failed: $test" }
}
docker compose @reg stop
Remove-Item Env:PHASE31_SECONDARY_IMAGE,Env:COMPOSE_PROJECT_NAME
```
