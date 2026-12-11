# Agent Gateway V1.0

Agent Gateway V1.0 固化 Task 路由、PostgreSQL 任务预算和 Coding-Agent Worker 接入。保留 New API 的模型接入、渠道、令牌鉴权、商业计费、原 Git 历史和 AGPL-3.0 许可证。

## 发布范围

- Gateway 功能基线为 `89464a495`，Coding-Agent 功能基线为 `8242616be`。两个仓库使用同名的独立标签 `agent-gateway/v1.0.0`，分别定位服务端和配套 Worker 源码。Coding-Agent 的产品版本仍为 V0.7。
- 封版增量为 README、版本说明、复现与审计脚本、证据，以及把固定实验凭据移出当前发布树。Agent 路由、预算 SQL、恢复判定和客户端传输实现沿用已验收版本。
- 标签的命名空间独立于 New API 的标签与构建工作流。GitHub Actions 的 `*` 标签模式不匹配斜线。 [GitHub 标签过滤规则](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#patterns-to-match-branches-and-tags)

## 快进准备

Gateway fork 的默认分支为 `origin/main`，基准提交为 `2fc6e20b5`。本机 Gateway 的 `main` 跟踪 New API 的 `upstream/main`，不作为 fork 合并目标。Coding-Agent 的默认分支为 `Coding-Agent/main`，基准提交为 `391963c`。两条远端默认分支均为对应发布候选祖先，可以快进。默认分支留待合并审阅。现有本机未提交和未跟踪内容留在工作区。

## 复现与实测口径

根目录 README 提供 Mock 演示，`baseline/release/verify.ps1` 从指定 Git 源码构建 Gateway 镜像和测试镜像，并导出干净的 Coding-Agent 源码。整套回归使用新数据库，含普通请求、模型过滤、双实例预算、恢复、提交边界和实际 Worker 集成。 [复现入口](../../README.md#快速启动与-mock-演示)

历史性能数字取自 Phase 3.1，封版没有重跑历史压测。并发 25 的单热点任务从 4.00 升至 6.23 QPS，错误率从 20.82% 降至 4.55%，成功 P95 从 8.05 降至 7.03 秒。一次成功请求的预算提交从预留、派发、收据、结算四次，变为授权、收据、结算三次。授权业务 SQL 从六条合并为一条。热点竞争和错误仍存在。 [性能报告和原始数据](../phase31/REPORT.md)

封版证据只归档验收日志、状态快照、源码和镜像标识。实验数据库、随机口令和临时运行目录保留在本机或隔离容器中。审计覆盖两仓项目增量，解包检查 Gateway 的 302 个历史 gzip 证据，另核查两仓完整候选树的运行产物路径。历史命中来自早期本地 Compose 的固定 PostgreSQL 测试值，现行实验改为启动时注入随机口令。既有 Git 历史和历史实验记录予以保留。

README 的受控实验数字从 Phase 3.1 汇总重新计算。核对所有本地文件目标，修正了一处上游节中的 BaoTa 教程路径。上游英文说明、版权、品牌及原许可证保留。

## 封版验收结果

| 检查 | 实测 |
| --- | --- |
| 源码构建 | 在 Go 1.25.1 容器内构建运行和测试镜像。middleware、service、controller 测试通过，relay 和 OpenAI 适配器包编译通过 |
| 普通请求与路由 | 普通请求 100/100，Phase 1 15/15 |
| PostgreSQL 预算与恢复 | Phase 2、Phase 2.1 及两项提交确认边界测试通过。双实例争用中仅放行 3 个请求，Mock 收到 3 次 |
| Coding-Agent Mock | 全新数据库上运行七个真实 Worker 任务。修复经过五轮模型决策，原有测试先失败，修改后重跑与最终固定检查均通过 |
| Coding-Agent 核心回归 | Gateway transport、任务预算、任务执行和 Worker 日志 33 项通过。Provider 相关回归 27 项通过 |

封版回归未出现新的功能测试失败。源码树标识记录的是实际用于构建和测试的候选树。验收后仅补充文档、审计检查与证据，业务代码和验收脚本与候选树一致。

[源码树与运行环境](evidence/environment.json) · [Gateway 回归](evidence/regression/) · [Coding-Agent 回归](evidence/coding-worker.log) · [Provider 回归](evidence/coding-provider.log) · [Coding-Agent 轨迹与账本](evidence/demo/) · [README 核验](evidence/document-check.json) · [凭据和产物审计](evidence/audit.json)

## 尚未验证

正式压测最高到并发 25，该档的热点任务已触发错误率停止条件。真实 Provider 的端到端编码任务、PostgreSQL 主从切换、长期运行、生产网络与存储以及更高并发尚未验收。
