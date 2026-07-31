# 部署验证

验证日期：2026-08-01

## 默认应用 profile

- `docker compose up -d --build`：后端健康，前端运行。
- `GET http://localhost:3102/`：HTTP 200。
- `GET /health/ready`：`ready`。
- `POST /api/v1/cache/write`：HTTP 202；随后 lookup 返回 `exact_hit`。
- 浏览器检查：精确命中、缓存故障注入和恢复操作可用；控制台无错误；390 px 视口无横向溢出。

## enterprise 基础设施 profile

- Cache/Search Redis 8.8：`PONG`，`allkeys-lru`。
- State Redis 8.8：`PONG`，`noeviction`、AOF 和持久化卷。
- PostgreSQL 18：`accepting connections`，使用独立持久化卷。

执行命令：

```powershell
docker compose --profile enterprise up -d
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
```

> enterprise profile 的结果是物理故障域和基础设施 smoke test。默认应用尚未切换到 RedisVL/Redis/PostgreSQL Adapter，不能把本地微秒级数据当作真实网络或企业集群延迟。
