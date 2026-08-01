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
