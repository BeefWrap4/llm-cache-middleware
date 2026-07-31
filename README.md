# AI 应用缓存中间件

面向企业 LLM 应用的可运行缓存与会话中间件。当前交付覆盖精确/语义两级缓存、隔离指纹、个性化与多轮 bypass、Session owner/CAS、摘要和业务状态独立 CAS、版本失效、故障降级，并提供 React 可观测控制台和 Docker Compose 部署。

![缓存控制台](reports/screenshots/cache-console.png)

## 已实现能力

- 使用应用、工作空间、主体、上下文、Prompt、模型、Embedding、知识库和输出格式构造缓存指纹，阻止跨工作空间误复用。
- 使用精确键与确定性语义相似度完成两级本地缓存；对个性化或多轮请求强制 bypass。
- 使用 Session owner、message idempotency 和 expected sequence CAS 防止串话、重复追加和并发覆盖。
- 使用独立 summary CAS、业务状态 CAS 和版本失效事件完成会话压缩、状态更新与缓存清理。
- Cache 故障时 fail-open；History 故障默认 503，仅在调用方显式允许时降级为无状态；State 故障 fail-closed。
- 企业 profile 将 Cache/Search Redis、State Redis 与 PostgreSQL 物理拆分，并分别配置 LRU、noeviction、AOF 和持久化卷。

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
docker compose --profile enterprise up -d
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
```

部署入口为 `http://localhost:3102`。

## 2026-08-01 验证结果

- 后端测试 7/7，通过率 100%，语句覆盖率 95%。
- 固定集请求 60/60，通过率 100%，95% CI 93.98%–100%，跨工作空间误复用 0，Session CAS 通过。
- 前端生产构建成功，npm 高危审计为 0；精确命中、故障注入与恢复操作通过浏览器检查。
- Compose 黑盒验证：前端 200、后端 ready、写入 202、查询 `exact_hit`。
- 企业基础设施验证：双 Redis 均为 PONG，PostgreSQL 接受连接。

详细证据见 [固定集评测](reports/cache_eval_v1.md) 与 [部署验证](reports/deployment_validation.md)。

## 实现边界

RedisVL v0.24.0 是企业 Adapter 目标，版本边界见 [UPSTREAM.md](UPSTREAM.md)。当前应用默认使用确定性内存 Adapter；企业基础设施已部署并完成存活验证，但 RedisVL 检索、Redis 持久会话和 PostgreSQL 审计 Adapter 尚未接通。评测数字只代表公开作品复现，不代表企业集群性能或历史节省金额。
