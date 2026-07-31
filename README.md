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

- 后端测试 7/7，通过率 100%，语句覆盖率 95%。
- 固定集请求 60/60，通过率 100%，95% CI 93.98%–100%，跨工作空间误复用 0，Session CAS 通过。
- 前端生产构建成功，npm 高危审计为 0；精确命中、故障注入与恢复操作通过浏览器检查。
- Compose 黑盒验证：前端 200、后端 ready、写入 202、查询 `exact_hit`。
- 企业 Adapter 验证：RedisVL 索引实际创建；精确命中、语义命中、跨工作空间隔离、个性化 bypass、Session CAS、状态持久化和知识版本失效均通过。
- 恢复验证：重启后端后精确缓存仍可命中，PostgreSQL Session 与业务状态仍可读取。
- 当前企业 Adapter 调试使用明确标记的 1024 维模型契约服务；这只证明 RedisVL/Redis/PostgreSQL 接线和隔离规则，不是 BGE-M3 质量或延迟报告。真实模型复测通过前不移除该说明。

详细证据见 [固定集评测](reports/cache_eval_v1.md) 与 [部署验证](reports/deployment_validation.md)。

## 实现边界

RedisVL v0.24.0 已作为企业 Adapter 接入，版本边界见 [UPSTREAM.md](UPSTREAM.md)。本地测试仍使用确定性内存 Adapter以保证回归稳定；Compose 企业 profile 使用 RedisVL、双 Redis 与 PostgreSQL。当前固定集数字来自本地确定性基线，不代表真实 BGE-M3、企业集群性能或历史节省金额；模型权重、固定数据集和负载参数冻结后必须单独生成企业报告。
