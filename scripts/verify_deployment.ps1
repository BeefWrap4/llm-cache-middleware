param([switch]$Enterprise)

$ErrorActionPreference = "Stop"

$frontend = Invoke-WebRequest -UseBasicParsing "http://localhost:3102/"
$health = Invoke-RestMethod "http://localhost:3102/health/ready"
$suffix = [guid]::NewGuid().ToString("N")
$key = "deploy-" + $suffix
$context = @{
    app_id = "deployment-check"
    workspace_id = "demo"
    subject_scope = "role:ops"
    context_mode = "context_free"
    context_digest = "context-free:v1"
    prompt_version = "prompt-v1"
    llm_model = "Qwen2.5-VL-3B-Instruct"
    embedding_model = "BAAI/bge-m3"
    embedding_dimension = 1024
    knowledge_version = "deploy-$suffix"
    response_format = "text"
}
$write = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://localhost:3102/api/v1/cache/write" `
    -ContentType "application/json" `
    -Body (@{ query = "How should a base station outage alarm be handled?"; answer = "Inspect transmission, power, and correlated alarms."; context = $context; idempotency_key = $key } | ConvertTo-Json -Depth 6)
$lookup = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
    -ContentType "application/json" `
    -Body (@{ query = "How should a base station outage alarm be handled?"; context = $context } | ConvertTo-Json -Depth 6)

if ($frontend.StatusCode -ne 200 -or $health.status -ne "ready" -or $write.StatusCode -ne 202 -or $lookup.status -ne "exact_hit") {
    throw "Cache deployment smoke test failed"
}

$result = [ordered]@{
    frontend_status = $frontend.StatusCode
    backend_status = $health.status
    write_status = $write.StatusCode
    lookup_status = $lookup.status
}

if ($Enterprise) {
    $cacheRedis = (docker compose exec -T redis-cache redis-cli PING).Trim()
    if ($LASTEXITCODE -ne 0) { throw "Cache Redis health check failed" }
    $stateRedis = (docker compose exec -T redis-state redis-cli PING).Trim()
    if ($LASTEXITCODE -ne 0) { throw "State Redis health check failed" }
    $postgres = (docker compose exec -T postgres pg_isready -U postgres -d cache).Trim()
    if ($LASTEXITCODE -ne 0) { throw "PostgreSQL health check failed" }
    $indexes = @(docker compose exec -T redis-cache redis-cli FT._LIST | Where-Object { $_ })
    $semantic = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -ContentType "application/json" `
        -Body (@{ query = "How should base station outage alarms be handled?"; context = $context } | ConvertTo-Json -Depth 6)
    $otherContext = $context.Clone()
    $otherContext.workspace_id = "other-workspace"
    $isolated = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -ContentType "application/json" `
        -Body (@{ query = "How should base station outage alarms be handled?"; context = $otherContext } | ConvertTo-Json -Depth 6)
    $personalContext = $context.Clone()
    $personalContext.context_mode = "personalized"
    $bypass = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -ContentType "application/json" `
        -Body (@{ query = "How should a base station outage alarm be handled?"; context = $personalContext } | ConvertTo-Json -Depth 6)
    if ($health.profile -ne "enterprise" -or $health.dependencies.redisvl -ne "ok" -or
        $indexes -notcontains "llm-semantic-cache" -or $semantic.status -ne "semantic_hit" -or
        $semantic.similarity -lt 0.82 -or $isolated.status -ne "miss" -or $bypass.status -ne "bypass") {
        throw "RedisVL enterprise Adapter validation failed"
    }
    $session = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions" `
        -ContentType "application/json" `
        -Body (@{ app_id = "deployment-check"; workspace_id = "demo"; owner_subject = "deployment-verifier" } | ConvertTo-Json)
    $message = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions/$($session.session_id)/messages" `
        -ContentType "application/json" `
        -Body (@{ owner_subject = "deployment-verifier"; message_id = "msg-1"; role = "user"; content = "deployment check"; expected_last_seq = 0 } | ConvertTo-Json)
    $casStatus = 0
    try {
        Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions/$($session.session_id)/messages" `
            -ContentType "application/json" `
            -Body (@{ owner_subject = "deployment-verifier"; message_id = "msg-2"; role = "user"; content = "stale"; expected_last_seq = 0 } | ConvertTo-Json) | Out-Null
    } catch {
        $casStatus = [int]$_.Exception.Response.StatusCode
    }
    $invalidated = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/invalidate" `
        -ContentType "application/json" `
        -Body (@{ app_id = $context.app_id; knowledge_version = $context.knowledge_version; event_id = "deploy-invalidate-$suffix" } | ConvertTo-Json)
    if ($message.last_seq -ne 1 -or $casStatus -ne 409 -or $invalidated.invalidated -lt 2) { throw "PostgreSQL session or invalidation validation failed" }
    $result.enterprise = [ordered]@{
        cache_redis = $cacheRedis
        state_redis = $stateRedis
        postgres = $postgres
        redisvl_index = "llm-semantic-cache"
        semantic_status = $semantic.status
        semantic_similarity = $semantic.similarity
        workspace_isolation = $isolated.status
        personalized = $bypass.status
        session_last_seq = $message.last_seq
        stale_cas_http = $casStatus
        invalidated = $invalidated.invalidated
    }
}

$result | ConvertTo-Json -Depth 4
