# AI 应用缓存中间件

面向企业 LLM 应用的可运行缓存与会话中间件。当前交付覆盖 Redis 精确缓存、RedisVL 语义缓存、隔离指纹、个性化与多轮 bypass、PostgreSQL Session/CAS、摘要和业务状态独立 CAS、版本失效、故障降级，并提供 React 可观测控制台和 Docker Compose 部署。

![缓存控制台](reports/screenshots/cache-console.png)

## 已实现能力

- 使用应用、工作空间、主体、上下文、Prompt、模型、Embedding、知识库和输出格式构造缓存指纹，阻止跨工作空间误复用。
- 使用 Redis 精确键与 RedisVL 向量范围查询完成两级缓存；BGE-M3 通过独立模型网关生成 1024 维向量，对个性化或多轮请求强制 bypass。
- 使用 PostgreSQL 保存 Session、消息、摘要和业务状态；通过 owner、message idempotency 和 expected sequence CAS 防止串话、重复追加和并发覆盖。
- 使用独立 summary CAS、业务状态 CAS 和版本失效事件完成会话压缩、状态更新与缓存清理。
- Cache 故障时 fail-open；History 故障默认 503，仅在调用方显式允许时降级为无状态；State 故障 fail-closed。
- 企业 profile 将 Cache/Search Redis、State Redis 与 PostgreSQL 物理拆分，并分别配置 LRU、noeviction、AOF 和持久化卷；Embedding 缓存按模型版本隔离。
- 通过 IAM 协议桩 introspect Bearer Token，从可信 claims 派生 workspace、subject scope、owner 和管理角色；忽略请求体伪造的主体，跨 workspace 返回 403，未认证请求返回 401，IAM 故障时闭锁为 503。演示登录仅在 `IDENTITY_DEMO_LOGIN=1` 时开放。

## 本地运行与验证

```powershell
uv sync --extra dev --locked
uv run pytest --cov=backend --cov-report=term-missing
uv run python scripts/run_evaluation.py

cd frontend
npm ci
npm run build
npm audit --audit-level=high
```

开发模式后端端口为 `8102`，前端端口为 `5172`。

```powershell
docker compose up -d --build
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
```

部署入口为 `http://localhost:3102`。

## 2026-08-01 验证结果

- 后端测试 7/7，通过率 100%；仓库语句覆盖率 61%，其中本地确定性核心 `service.py` 为 92%，企业 Adapter 另由 Compose 黑盒验收覆盖。
- 固定集请求 60/60，通过率 100%，95% CI 93.98%–100%，跨工作空间误复用 0，Session CAS 通过。
- 前端生产构建成功，npm 高危审计为 0；精确命中、故障注入与恢复操作通过浏览器检查。
- Compose 黑盒验证：前端 200、后端 ready、写入 202、查询 `exact_hit`。
- 企业 Adapter 验证：RedisVL 索引实际创建；精确命中、语义命中、跨工作空间隔离、个性化 bypass、Session CAS、状态持久化和知识版本失效均通过。
- 身份链路验证：写入时请求体 `subject_scope` 被可信 IAM subject 覆盖；guest Token 不能复用 demo-user 缓存，workspace 篡改返回 403，未认证访问返回 401。
- 恢复验证：重启后端后精确缓存仍可命中，PostgreSQL Session 与业务状态仍可读取。
- 真实 BGE-M3 验证：同句返回 `exact_hit`，近义问法返回 `semantic_hit`，两次验收相似度分别为 `0.9824` 与 `0.9907`；跨 workspace 为 `miss`，personalized 为 `bypass`。
- 真实恢复与失效：重启后端后精确缓存仍为 `exact_hit`；按 app/knowledge version 一次删除精确与语义 2 个条目，随后为 `miss`；PostgreSQL Session、`station_id` 和 context digest 重启后保持一致。

详细证据见 [固定集评测](reports/cache_eval_v1.md) 与 [部署验证](reports/deployment_validation.md)。

## 实现边界

RedisVL v0.24.0 已作为企业 Adapter 接入，版本边界见 [UPSTREAM.md](UPSTREAM.md)。本地测试仍使用确定性内存 Adapter 以保证回归稳定；Compose 企业 profile 使用 RedisVL、双 Redis、PostgreSQL、真实 BGE-M3 与本地 IAM 协议桩。IAM 桩只证明身份派生和隔离逻辑，不代表真实企业 SSO 已接入。上述近义句仅是功能验收样本，不代表业务命中率、并发性能、企业集群容量或历史节省金额。
