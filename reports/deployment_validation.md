# 部署验证

验证日期：2026-08-04
环境：Windows + Docker Desktop，单机企业还原 profile

## 全链路结果

- Frontend、Backend、Write-back Worker、Cache Redis/RedisVL、State Redis、PostgreSQL、Model Gateway 与 Keycloak 均通过健康检查。
- 前端 `http://localhost:3102` 返回 HTTP 200；后端 `http://localhost:8102/health/ready` 返回 `ready`。
- 缓存写入返回 HTTP 202，Worker 经 Redis Streams 异步回写后，查询返回 `exact_hit`；BGE-M3 近义查询返回 `semantic_hit`，本次相似度为 0.9907。
- workspace 篡改返回 403；personalized 请求强制 `bypass`；guest scope 为 `miss`；未认证访问返回 401。
- Session 首条消息写入成功，陈旧 CAS 返回 409；知识版本从 1 单调推进到 2，重复/陈旧/缺口事件按规则处理。
- 固定回归集通过 60/60，覆盖精确命中、语义命中、隔离、bypass、失效和会话 CAS。

## 负载抽样

命令：`uv run python scripts/run_load_test.py --requests 300 --concurrency 20`

| 请求 | 并发 | 成功 | 吞吐 | P50 | P95 | P99 |
|---:|---:|---:|---:|---:|---:|---:|
| 300 | 20 | 300 | 174.686 req/s | 104.433 ms | 185.072 ms | 234.199 ms |

原始结果见 `load_test_latest.json`。该脚本压测 lookup 路径，结果不是端到端生成吞吐或生产容量承诺。

## 复现命令

```powershell
docker compose up -d --build
powershell -ExecutionPolicy Bypass -File scripts/verify_deployment.ps1 -Enterprise
uv run python scripts/run_evaluation.py
uv run python scripts/run_load_test.py --requests 300 --concurrency 20
```

> 身份基座为本地 Keycloak，未连接真实企业目录；近义句来自公开固定集，部署为单机 Compose。本报告不声称真实业务命中率、成本节省、多节点高可用或企业生产容量。
