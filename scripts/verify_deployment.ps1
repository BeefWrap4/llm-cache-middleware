param([switch]$Enterprise)

$ErrorActionPreference = "Stop"

$frontend = Invoke-WebRequest -UseBasicParsing "http://localhost:3102/"
$health = Invoke-RestMethod "http://localhost:3102/health/ready"
$key = "deploy-" + [guid]::NewGuid().ToString("N")
$write = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "http://localhost:3102/api/v1/cache/write" `
    -ContentType "application/json" `
    -Body (@{ query = "deployment smoke fan alarm"; answer = "inspect fan connector"; idempotency_key = $key } | ConvertTo-Json)
$lookup = Invoke-RestMethod -Method Post -Uri "http://localhost:3102/api/v1/cache/lookup" `
    -ContentType "application/json" `
    -Body (@{ query = "deployment smoke fan alarm" } | ConvertTo-Json)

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
    $result.enterprise = [ordered]@{ cache_redis = $cacheRedis; state_redis = $stateRedis; postgres = $postgres }
}

$result | ConvertTo-Json -Depth 4
