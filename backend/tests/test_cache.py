import pytest
from fastapi.testclient import TestClient
from app.main import app, service

client=TestClient(app)


def test_exact_hit_and_scope_isolation() -> None:
    service.entries.clear()
    service.cache_available=True
    write={"query":"fan alarm","answer":"check fan power","idempotency_key":"w1"}
    assert client.post('/api/v1/cache/write',json=write).status_code==202
    assert client.post('/api/v1/cache/lookup',json={"query":"fan alarm"}).json()["status"]=="exact_hit"
    isolated=client.post('/api/v1/cache/lookup',json={"query":"fan alarm","context":{"workspace_id":"other"}}).json()
    assert isolated["status"]=="miss"


def test_multiturn_bypasses_semantic_cache() -> None:
    body=client.post('/api/v1/cache/lookup',json={"query":"similar question","context":{"context_mode":"multiturn","context_digest":"d1"}}).json()
    assert body["status"]=="bypass"


def test_session_cas_and_owner() -> None:
    service.history_available=True
    service.state_available=True
    session=client.post('/api/v1/sessions',json={"owner_subject":"alice"}).json()
    sid=session["session_id"]
    good=client.post(f'/api/v1/sessions/{sid}/messages',json={"owner_subject":"alice","message_id":"m1","role":"user","content":"hello","expected_last_seq":0})
    assert good.status_code==200 and good.json()["last_seq"]==1
    conflict=client.post(f'/api/v1/sessions/{sid}/messages',json={"owner_subject":"alice","message_id":"m2","role":"user","content":"next","expected_last_seq":0})
    assert conflict.status_code==409
    forbidden=client.post(f'/api/v1/sessions/{sid}/messages',json={"owner_subject":"bob","message_id":"m3","role":"user","content":"read","expected_last_seq":1})
    assert forbidden.status_code==403


def test_session_metadata_listing_and_owner_scoped_delete() -> None:
    session=client.post('/api/v1/sessions',json={"app_id":"ops-rag","owner_subject":"local-user"}).json();sid=session["session_id"]
    appended=client.post(
        f'/api/v1/sessions/{sid}/messages',
        json={"owner_subject":"local-user","message_id":"answer-1","role":"assistant","content":"answer","expected_last_seq":0,"metadata":{"answer":{"status":"grounded"}}},
    )
    assert appended.status_code==200
    listed=client.get('/api/v1/sessions?app_id=ops-rag').json()
    stored=next(item for item in listed if item["session_id"]==sid)
    assert stored["messages"][0]["metadata"]["answer"]["status"]=="grounded"
    assert stored["messages"][0]["created_at"]
    with pytest.raises(PermissionError):
        service.delete_session(sid,"bob")
    deleted=client.delete(f'/api/v1/sessions/{sid}')
    assert deleted.status_code==204
    assert all(item["session_id"]!=sid for item in client.get('/api/v1/sessions?app_id=ops-rag').json())


def test_semantic_hit_and_embedding_cache() -> None:
    service.entries.clear();service.embedding_cache.clear();service.cache_available=True
    client.post('/api/v1/cache/write',json={"query":"fan power connector","answer":"inspect power","idempotency_key":"semantic-1"})
    response=client.post('/api/v1/cache/lookup',json={"query":"connector fan power"}).json()
    assert response["status"]=="semantic_hit"
    assert response["answer"]=="inspect power"
    assert len(service.embedding_cache)>=2


def test_result_fail_open_history_degrades_and_state_fails_closed() -> None:
    client.put('/api/v1/admin/availability',json={"cache":False,"history":True,"state":True})
    assert client.post('/api/v1/cache/lookup',json={"query":"anything"}).json()["status"]=="error"
    session=client.post('/api/v1/sessions',json={"owner_subject":"alice"}).json();sid=session["session_id"]
    client.put('/api/v1/admin/availability',json={"cache":True,"history":False,"state":True})
    blocked=client.post(f'/api/v1/sessions/{sid}/context',json={"owner_subject":"alice"})
    assert blocked.status_code==503
    degraded=client.post(f'/api/v1/sessions/{sid}/context',json={"owner_subject":"alice","allow_stateless":True})
    assert degraded.status_code==200 and degraded.json()["context_degraded"] is True
    client.put('/api/v1/admin/availability',json={"history":True,"state":False})
    state=client.put(f'/api/v1/sessions/{sid}/state/station_id',json={"owner_subject":"alice","value":"station-demo","expected_state_version":0})
    assert state.status_code==503
    client.put('/api/v1/admin/availability',json={"cache":True,"history":True,"state":True})


def test_summary_and_business_state_use_independent_cas() -> None:
    service.history_available=True;service.state_available=True
    session=client.post('/api/v1/sessions',json={"owner_subject":"alice"}).json();sid=session["session_id"]
    client.post(f'/api/v1/sessions/{sid}/messages',json={"owner_subject":"alice","message_id":"sum-m1","role":"user","content":"inspect station","expected_last_seq":0})
    summary=client.put(f'/api/v1/sessions/{sid}/summary',json={"owner_subject":"alice","summary":"用户要求检查基站","through_seq":1,"expected_summary_version":0})
    assert summary.status_code==200 and summary.json()["summary_version"]==1
    stale=client.put(f'/api/v1/sessions/{sid}/summary',json={"owner_subject":"alice","summary":"stale","through_seq":1,"expected_summary_version":0})
    assert stale.status_code==409
    state=client.put(f'/api/v1/sessions/{sid}/state/station_id',json={"owner_subject":"alice","value":"station-demo","expected_state_version":0})
    assert state.status_code==200 and state.json()["state_version"]==1
    context=client.post(f'/api/v1/sessions/{sid}/context',json={"owner_subject":"alice"}).json()
    assert context["summary"]=="用户要求检查基站" and context["messages"]==[] and context["state"]["station_id"]=="station-demo"


def test_invalidation_event_is_idempotent_and_openapi_is_valid() -> None:
    service.entries.clear();service.invalidation_events.clear();service.cache_available=True
    client.post('/api/v1/cache/write',json={"query":"versioned","answer":"v1","idempotency_key":"versioned-1"})
    request={"app_id":"ops-rag","knowledge_version":"kb-v1","event_id":"knowledge-event-1"}
    assert client.post('/api/v1/cache/invalidate',json=request).json()["invalidated"]==1
    assert client.post('/api/v1/cache/invalidate',json=request).json()["invalidated"]==0
    assert "/api/v1/cache/lookup" in client.get('/openapi.json').json()["paths"]


def test_write_idempotency_rejects_payload_reuse() -> None:
    service.entries.clear();service.write_ids.clear();service.cache_available=True
    payload={"query":"idempotent fan","answer":"answer one","idempotency_key":"same-write-key"}
    first=client.post('/api/v1/cache/write',json=payload)
    replay=client.post('/api/v1/cache/write',json=payload)
    conflict=client.post('/api/v1/cache/write',json={**payload,"answer":"answer changed"})
    assert first.status_code==202 and replay.status_code==202
    assert first.json()["fingerprint"]==replay.json()["fingerprint"]
    assert conflict.status_code==409


def test_context_enforces_token_budget_and_summary_provenance() -> None:
    session=client.post('/api/v1/sessions',json={"owner_subject":"budget-user"}).json();sid=session["session_id"]
    seq=0
    for index in range(5):
        response=client.post(f'/api/v1/sessions/{sid}/messages',json={"owner_subject":"budget-user","message_id":f"budget-{index}","role":"user","content":"很长的基站上下文"*80,"expected_last_seq":seq})
        seq=response.json()["last_seq"]
    summary=client.put(f'/api/v1/sessions/{sid}/summary',json={"owner_subject":"budget-user","summary":"前两条消息摘要","through_seq":2,"covered_from_seq":1,"expected_summary_version":0}).json()
    assert summary["summary_source_digest"]
    context=client.post(f'/api/v1/sessions/{sid}/context',json={"owner_subject":"budget-user","token_budget":128}).json()
    assert context["truncated"] is True
    assert context["summary_covered_from_seq"]==1 and context["summary_through_seq"]==2


def test_knowledge_version_consumer_detects_gap_and_is_idempotent() -> None:
    service.version_cursors.clear();service.invalidation_events.clear()
    base={"event_type":"index_activate","kb_id":"basestation-ops","payload_digest":"a"*64}
    applied={**base,"event_id":"kv-1","previous_version_seq":1,"version_seq":2,"version_id":"rag-v2"}
    first=client.post('/internal/v1/knowledge-version-events',json=applied).json()
    duplicate=client.post('/internal/v1/knowledge-version-events',json=applied).json()
    gap=client.post('/internal/v1/knowledge-version-events',json={**base,"event_id":"kv-4","previous_version_seq":3,"version_seq":4,"version_id":"rag-v4"}).json()
    gap_replay=client.post('/internal/v1/knowledge-version-events',json={**base,"event_id":"kv-4","previous_version_seq":3,"version_seq":4,"version_id":"rag-v4"}).json()
    assert first["status"]=="applied"
    assert duplicate["status"]=="duplicate"
    assert gap["status"]=="gap" and gap["last_version_seq"]==2
    assert gap_replay["status"]=="gap"
    reconciled=client.post('/internal/v1/knowledge-version-reconcile',json={"kb_id":"basestation-ops","version_seq":4,"version_id":"rag-v4","snapshot_digest":"b"*64,"reason":"event_gap"})
    state=client.get('/internal/v1/knowledge-version-state/basestation-ops').json()
    regression=client.post('/internal/v1/knowledge-version-reconcile',json={"kb_id":"basestation-ops","version_seq":3,"version_id":"rag-v3","snapshot_digest":"c"*64,"reason":"manual_rebuild"})
    assert reconciled.status_code==200 and state["last_version_seq"]==4
    assert regression.status_code==409


def test_project_control_plane_is_server_side_and_uses_cas() -> None:
    created = client.post('/api/v1/projects', json={"name":"告警归因助手","app_id":"alarm-assistant","owner":"智能运维组","environment":"测试"})
    assert created.status_code == 201
    project = created.json()
    assert project["workspace_id"] == "demo" and project["row_version"] == 1
    listed = client.get('/api/v1/projects').json()
    assert any(item["project_id"] == project["project_id"] for item in listed)
    updated = client.patch(f'/api/v1/projects/{project["project_id"]}', json={"expected_row_version":1,"enabled":False})
    assert updated.status_code == 200 and updated.json()["row_version"] == 2 and updated.json()["enabled"] is False
    stale = client.patch(f'/api/v1/projects/{project["project_id"]}', json={"expected_row_version":1,"enabled":True})
    assert stale.status_code == 409


def test_conversation_gateway_uses_optional_cache_and_fail_open() -> None:
    request = {
        "request_id":"model-request-1", "trace_id":"0123456789abcdef0123456789abcdef",
        "app_id":"ops-rag", "workspace_id":"demo", "model_alias":"ops-reasoning",
        "prompt_revision":"rag-v1", "output_contract_version":"text-v1",
        "messages":[{"role":"user","content":"定位风扇告警"}], "stream":False,
        "timeout_ms":30000, "cache_policy":{"mode":"exact","fail_mode":"open","policy_version":"policy-v1"}
    }
    first = client.post('/api/v1/model/invoke', json=request)
    assert first.status_code == 200 and first.json()["model_revision"] == "contract-fixture-v1"
    second = client.post('/api/v1/model/invoke', json={**request,"request_id":"model-request-2"})
    assert second.status_code == 200 and second.json()["cache_status"] == "exact_hit"
    service.cache_available = False
    fallback = client.post('/api/v1/model/invoke', json={**request,"request_id":"model-request-3"})
    assert fallback.status_code == 200 and fallback.json()["model_revision"] == "contract-fixture-v1"
    service.cache_available = True
    mismatch = client.post(
        "/api/v1/model/invoke",
        headers={"x-trace-id": "f" * 32},
        json={**request, "request_id": "model-request-4"},
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["detail"]["code"] == "TRACE_ID_MISMATCH"


def test_project_policy_enforces_cache_mode_quota_and_audit() -> None:
    created = client.post('/api/v1/projects', json={"name":"配额测试项目","app_id":"quota-test","owner":"平台组","environment":"测试"}).json()
    policy = client.get(f'/api/v1/projects/{created["project_id"]}/policy').json()
    updated = client.put(
        f'/api/v1/projects/{created["project_id"]}/policy',
        json={"expected_row_version":policy["row_version"],"allowed_cache_modes":["off"],"default_cache_mode":"off","requests_per_minute":1},
    )
    assert updated.status_code == 200 and updated.json()["policy_version"] == "policy-v2"
    base = {
        "trace_id":"abcdef0123456789abcdef0123456789", "app_id":"quota-test", "workspace_id":"demo",
        "model_alias":"ops-reasoning", "prompt_revision":"test-v1", "output_contract_version":"text-v1",
        "messages":[{"role":"user","content":"test"}], "stream":False, "max_output_tokens":32,
        "cache_policy":{"mode":"off","fail_mode":"open","policy_version":"client-value-is-overridden"},
    }
    first = client.post('/api/v1/model/invoke', json={**base,"request_id":"quota-1"})
    second = client.post('/api/v1/model/invoke', json={**base,"request_id":"quota-2"})
    denied_mode = client.post('/api/v1/model/invoke', json={**base,"request_id":"quota-3","cache_policy":{"mode":"exact"}})
    assert first.status_code == 200
    assert second.status_code == 429 and second.json()["detail"]["code"] == "PROJECT_RATE_LIMIT_EXCEEDED"
    assert denied_mode.status_code == 403 and denied_mode.json()["detail"]["code"] == "CACHE_MODE_NOT_ALLOWED"
    audit = client.get(f'/api/v1/projects/{created["project_id"]}/audit').json()
    assert {item["action"] for item in audit} == {"created", "policy_updated"}


def test_prometheus_metrics_expose_request_and_duration_counters() -> None:
    client.get("/health/live")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "baseops_http_requests_total" in response.text
    assert 'service="llm-cache-middleware"' in response.text
