# 缓存中间件身份与隔离

## 边界

Keycloak 提供可信用户身份和 Workspace。缓存服务用该身份构造隔离键，并继续由自己的 CAS、失效事件和故障域规则保证数据一致性；IAM 不承担缓存一致性职责。

```mermaid
sequenceDiagram
  actor U as 用户
  participant UI as Cache Console
  participant KC as Keycloak
  participant API as Cache API
  participant R as Redis / RedisVL
  participant PG as PostgreSQL
  U->>UI: OIDC 登录
  UI->>KC: Authorization Code + PKCE
  KC-->>UI: access token
  UI->>API: Bearer token + context
  API->>KC: token introspection
  API->>API: 校验 workspace 与 owner
  API->>R: 使用可信 subject scope 生成隔离指纹
  API->>PG: Session/State CAS
  API-->>UI: 项目状态或缓存结果
```

## 强制规则

| 对象 | 身份约束 | 一致性约束 |
| --- | --- | --- |
| Cache Key | workspace + subject/roles/clearance 来自 Token | knowledge/model/policy revision 继续参与指纹 |
| Session | owner 必须等于 Token `sub` | Message/Summary/State 分别 CAS |
| 项目管理 | `ops/rd/admin` | 暂停、启用、策略更新保留审计记录 |
| 跨租户请求 | 请求 workspace 与 Token 不一致即 `403` | 不查询底层缓存，避免存在性泄露 |

`/health/ready` 将 Keycloak 纳入就绪条件；IAM 不可达时返回 `503 blocked`。业务 API 不提供用户名/密码换 Token 的代理端点，确定性验证由控制平面的专用 `qa-client` 完成。
