# AI 应用缓存中间件

统一身份与策略控制平面：[BeefWrap4/enterprise-access-control](https://github.com/BeefWrap4/enterprise-access-control)。

面向企业 LLM、RAG 与 Agent 应用的多租户缓存和会话状态中间件。仓库包含 React 控制台、FastAPI API、Redis/RedisVL、Redis Streams 回写 Worker、PostgreSQL Session/摘要/状态，以及 Keycloak OIDC 身份接入。

```mermaid
flowchart LR
  APP[LLM / RAG / Agent] --> API[Conversation Gateway]
  API --> IAM[Keycloak OIDC / SSO]
  API --> MODEL[企业模型网关]
  API --> EXACT[(Redis 精确缓存)]
  API --> VECTOR[(RedisVL 语义缓存)]
  API --> STATE[(Redis 状态)]
  API --> PG[(PostgreSQL Session / CAS)]
  API --> STREAM[Redis Streams]
  STREAM --> WORKER[Write-back Worker]
  WORKER --> EXACT
  WORKER --> VECTOR
```

## 已实现

- 缓存指纹包含 tenant、workspace、org、subject/RBAC scope、prompt/model revision、模型 digest、embedding revision/归一化/距离度量、知识版本、输出 Schema、策略版本和 namespace。
- 精确缓存使用 Redis；语义缓存使用 RedisVL 与 BGE-M3。个性化、多轮或不在 allowlist 的请求强制 bypass。
- 写入经 Redis Streams consumer group 异步回写，包含有限重试、DLQ、幂等键和 PostgreSQL 审计记录。
- Session、Message、Summary、业务 State 分表保存；消息追加、摘要更新和业务状态更新分别使用 CAS，避免并发覆盖。
- Session 支持按应用列出和按 owner 删除；消息保存服务端时间及结构化元数据，可持久化 RAG 引用或 Agent 运行摘要，重放相同 `message_id` 不重复追加。
- 按 Token Budget 组装“摘要 + 最近消息”，摘要保存覆盖的消息序号范围和来源 digest。
- 消费单调 `KnowledgeVersionChanged` 事件，区分重复、陈旧、连续和缺口事件；出现缺口时标记需对账，并通过权威版本快照执行全 namespace 失效和游标恢复，不直接越序推进。
- 缓存故障 fail-open；History 默认 fail-closed，调用方显式允许时才无状态降级；业务 State 始终 fail-closed。
- 提供统一 `ModelAccess v1` 入口，但不保存模型供应商密钥和模型目录；按项目允许的 `off/exact/exact_and_semantic/shadow` 模式执行缓存策略，未命中或旁路时调用企业模型网关。
- Project 与 Policy 均由服务端 PostgreSQL 管理。策略更新使用 `row_version` CAS，包含每分钟请求上限、月度 Token 预算、TTL、语义阈值与失败策略，并记录变更前后值和操作者。
- 提供 DLQ 查询与管理员重放接口；Shadow 命中独立计数，不把影子结果直接返回给业务。

## 前端工作台

- 首页以“已接入项目”为主视图，项目目录和策略均从服务端读取，支持接入、搜索、选择、暂停、启用和 Exact/Shadow 策略切换。
- 项目详情展示负责人、环境、策略/知识版本、限流、Token 预算、失败策略，以及 Cache/Search、History/Streams、PostgreSQL State、Writeback Pending/DLQ 状态。
- 保留流量观测、会话状态、版本失效与故障域视图；浏览器不再作为接入项目的事实来源。

## 身份与权限

- 浏览器使用 Authorization Code + PKCE；后端只使用校验后的 `sub/workspace/roles/clearance`，调用方不能用请求体覆盖身份。
- 缓存指纹加入可信 subject scope；跨 Workspace 请求直接拒绝，Session owner 必须等于 Token subject，避免共享缓存和会话状态串租户。
- 本地统一控制平面和正负向验证方式见 [docs/enterprise-access-control.md](docs/enterprise-access-control.md)。

## 开发与验证

```powershell
uv sync --extra dev --locked
uv run pytest --cov=backend --cov-report=term-missing
uv run python scripts/export_openapi.py

cd frontend
npm ci
npm run build
```

```powershell
docker compose up -d --build
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
uv run python scripts/run_load_test.py --requests 1000 --concurrency 50 --warmup-requests 10 --max-p95-ms 750 --min-throughput-rps 130
```

控制台为 `http://localhost:3102`，API 为 `http://localhost:8102`。固定集评测入口为 `uv run python scripts/run_evaluation.py`；本机负载结果保存到 `reports/load_test_latest.json`。

## 生产运行基线

- PostgreSQL 使用 `migrations/postgres/` 的有序、带 SHA256 校验迁移；Compose 先运行一次性 `migrate`，API 与 Worker 仅做版本检查，发现缺失或历史 SQL 被改写时拒绝启动。
- `/metrics` 输出 Prometheus 指标，应用日志为包含 trace/request id、状态码与耗时的 JSON；根仓库 OpenTelemetry Collector 统一抓取三个项目。
- CI 执行测试、前端构建、Secret 扫描、npm 高危漏洞审计、PR 依赖审查，并为后端镜像生成 SBOM/Provenance attestation。

## 证据边界

固定近义句用于验证精确/语义命中、隔离和失效机制，不代表企业业务命中率或成本节省。Keycloak 为本地可运行身份基座，但未连接真实企业目录；单机 Compose 不代表 Redis/PostgreSQL 高可用和正式容量。上游组件与改造边界见 [UPSTREAM.md](UPSTREAM.md)。

## License

原创集成代码使用 MIT License。Redis、RedisVL、模型及其他依赖保留各自许可证与部署条款，详见 [NOTICE](NOTICE)。
