# 部署验证

验证日期：2026-08-01

## 企业应用 profile

- `docker compose up -d --build`：后端健康，前端运行。
- `GET http://localhost:3102/`：HTTP 200。
- `GET /health/ready`：`ready`，profile 为 `enterprise`；RedisVL、State Redis、PostgreSQL 与模型网关均通过依赖检查。
- `POST /api/v1/cache/write`：HTTP 202；随后 lookup 返回 `exact_hit`。
- 浏览器检查：精确命中、缓存故障注入和恢复操作可用；控制台无错误；390 px 视口无横向溢出。

## 企业 Adapter 验证

- RedisVL `v0.24.0`：在 Cache Redis 中实际创建 `llm-semantic-cache` Search 索引。
- 缓存：写入后精确查询为 `exact_hit`；不同查询、相同向量为 `semantic_hit`；不同 workspace 为 `miss`；personalized 上下文为 `bypass`。
- 会话：PostgreSQL 新建 Session、追加消息和状态更新成功；陈旧 `expected_last_seq` 返回 409 `SESSION_CONFLICT`。
- 失效：按 app/knowledge version 删除精确与语义条目，随后查询为 `miss`；同一 event ID 不重复执行。
- 恢复：重启后端后 Redis 精确缓存仍命中，PostgreSQL Session 中的 `station_id` 仍可读取。
- Cache/Search Redis 8.8：`PONG`，`allkeys-lru`；State Redis 8.8：`PONG`，`noeviction`、AOF 和持久化卷；PostgreSQL 18：`accepting connections`。

执行命令：

```powershell
docker compose up -d --build
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
```

> 本轮使用明确标记的 1024 维模型契约服务验证 Adapter，不将其相似度或延迟当成 BGE-M3 结果。真实 BGE-M3 权重完成 SHA256 校验并复测后，另行补充最终模型证据。
