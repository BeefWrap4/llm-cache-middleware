param([switch]$Enterprise)

$ErrorActionPreference = "Stop"

function Wait-HttpReady([string]$Uri, [int]$Attempts = 60) {
    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try { return Invoke-RestMethod $Uri } catch {
            if ($attempt -eq $Attempts) { throw }
            Start-Sleep -Seconds 1
        }
    }
}

function Get-KeycloakToken([string]$Username, [string]$Password) {
    $session = Invoke-RestMethod -Method Post -Uri "http://localhost:8180/realms/baseops/protocol/openid-connect/token" `
        -ContentType "application/x-www-form-urlencoded" `
        -Body @{ grant_type = "password"; client_id = "qa-client"; client_secret = "qa-client-dev-secret"; username = $Username; password = $Password; scope = "openid profile email" }
    return $session.access_token
}

$health = Wait-HttpReady "http://localhost:3102/health/ready"
$frontend = Invoke-WebRequest -UseBasicParsing "http://localhost:3102/"
$headers = @{ Authorization = "Bearer $(Get-KeycloakToken 'ops-user' 'Ops-demo-2026!')" }
$me = Invoke-RestMethod -Headers $headers "http://localhost:3102/api/v1/auth/me"
$knowledgeVersion = "kb-v1"
if ($Enterprise) {
    $versionStateBefore = Invoke-RestMethod -Headers $headers "http://localhost:8102/internal/v1/knowledge-version-state/basestation-ops"
    if ($versionStateBefore.active_version_id) { $knowledgeVersion = $versionStateBefore.active_version_id }
}
$suffix = [guid]::NewGuid().ToString("N")
$key = "deploy-" + $suffix
$context = @{
    app_id = "ops-rag"
    workspace_id = "demo"
    subject_scope = "forged-client-scope"
    context_mode = "context_free"
    context_digest = "context-free:v1"
    prompt_version = "prompt-v1"
    llm_model = "Qwen2.5-VL-3B-Instruct"
    embedding_model = "BAAI/bge-m3"
    embedding_dimension = 1024
    knowledge_version = $knowledgeVersion
    response_format = "text"
}
$write = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://localhost:3102/api/v1/cache/write" `
    -Headers $headers `
    -ContentType "application/json" `
    -Body (@{ query = "How should a base station outage alarm be handled?"; answer = "Inspect transmission, power, and correlated alarms."; context = $context; idempotency_key = $key } | ConvertTo-Json -Depth 6)
$lookup = $null
for ($attempt = 1; $attempt -le 30; $attempt++) {
    $lookup = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ query = "How should a base station outage alarm be handled?"; context = $context } | ConvertTo-Json -Depth 6)
    if ($lookup.status -eq "exact_hit") { break }
    Start-Sleep -Milliseconds 250
}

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
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ query = "How should base station outage alarms be handled?"; context = $context } | ConvertTo-Json -Depth 6)
    $otherContext = $context.Clone()
    $otherContext.workspace_id = "other-workspace"
    $isolatedStatus = 0
    try {
        Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
            -Headers $headers `
            -ContentType "application/json" `
            -Body (@{ query = "How should base station outage alarms be handled?"; context = $otherContext } | ConvertTo-Json -Depth 6) | Out-Null
    } catch {
        $isolatedStatus = [int]$_.Exception.Response.StatusCode
    }
    $personalContext = $context.Clone()
    $personalContext.context_mode = "personalized"
    $bypass = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ query = "How should a base station outage alarm be handled?"; context = $personalContext } | ConvertTo-Json -Depth 6)
    if ($health.profile -ne "enterprise" -or $health.dependencies.redisvl -ne "ok" -or
        $health.dependencies.iam.status -ne "ready" -or $health.dependencies.iam.stub -or
        $indexes -notcontains "llm-semantic-cache" -or $semantic.status -ne "semantic_hit" -or
        $semantic.similarity -lt 0.82 -or $isolatedStatus -ne 403 -or $bypass.status -ne "bypass") {
        throw "RedisVL enterprise Adapter validation failed"
    }
    $session = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ app_id = "deployment-check"; workspace_id = "demo"; owner_subject = $me.subject_id } | ConvertTo-Json)
    $message = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions/$($session.session_id)/messages" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ owner_subject = $me.subject_id; message_id = "msg-1"; role = "user"; content = "deployment check"; expected_last_seq = 0 } | ConvertTo-Json)
    $casStatus = 0
    try {
        Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/sessions/$($session.session_id)/messages" `
            -Headers $headers `
            -ContentType "application/json" `
            -Body (@{ owner_subject = $me.subject_id; message_id = "msg-2"; role = "user"; content = "stale"; expected_last_seq = 0 } | ConvertTo-Json) | Out-Null
    } catch {
        $casStatus = [int]$_.Exception.Response.StatusCode
    }
    $invalidated = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/invalidate" `
        -Headers $headers `
        -ContentType "application/json" `
        -Body (@{ app_id = $context.app_id; knowledge_version = $context.knowledge_version; event_id = "deploy-invalidate-$suffix" } | ConvertTo-Json)
    $guestToken = Get-KeycloakToken 'viewer-user' 'Viewer-demo-2026!'
    $guestLookup = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
        -Headers @{ Authorization = "Bearer $guestToken" } `
        -ContentType "application/json" `
        -Body (@{ query = "How should a base station outage alarm be handled?"; context = $context } | ConvertTo-Json -Depth 6)
    $unauthorizedStatus = 0
    try { Invoke-RestMethod "http://localhost:8102/api/v1/metrics" | Out-Null } catch { $unauthorizedStatus = [int]$_.Exception.Response.StatusCode }
    $projects = Invoke-RestMethod -Headers $headers "http://localhost:8102/api/v1/projects"
    $ragProject = $projects.Where({$_.app_id -eq "ops-rag"}, "First")
    $projectPolicy = Invoke-RestMethod -Headers $headers "http://localhost:8102/api/v1/projects/$($ragProject.project_id)/policy"
    $dlqItems = Invoke-RestMethod -Headers $headers "http://localhost:8102/api/v1/writeback/dlq"
    if ($message.last_seq -ne 1 -or $casStatus -ne 409 -or $invalidated.invalidated -lt 2 -or
        $guestLookup.status -ne "miss" -or $unauthorizedStatus -ne 401 -or
        $projectPolicy.allowed_cache_modes -notcontains "exact" -or $projectPolicy.requests_per_minute -lt 1) {
        throw "PostgreSQL session, identity or invalidation validation failed: last_seq=$($message.last_seq), cas=$casStatus, invalidated=$($invalidated.invalidated), guest=$($guestLookup.status), unauth=$unauthorizedStatus"
    }
    $result.enterprise = [ordered]@{
        cache_redis = $cacheRedis
        state_redis = $stateRedis
        postgres = $postgres
        redisvl_index = "llm-semantic-cache"
        semantic_status = $semantic.status
        semantic_similarity = $semantic.similarity
        workspace_isolation_http = $isolatedStatus
        personalized = $bypass.status
        guest_scope = $guestLookup.status
        identity_provider = $health.dependencies.iam.provider
        unauthenticated_http = $unauthorizedStatus
        session_last_seq = $message.last_seq
        stale_cas_http = $casStatus
        invalidated = $invalidated.invalidated
        project_policy = $projectPolicy.policy_version
        project_rate_limit = $projectPolicy.requests_per_minute
        writeback_dlq = $dlqItems.Count
    }
}

$result | ConvertTo-Json -Depth 4
