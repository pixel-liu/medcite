from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.accounts import get_account_store
from app.config import get_settings
from app.jobs import JobQueue, LeaseLost
from app.main import app
from app.rag_api import get_document_store
from app.retrieval import DocumentStore, document_revision
from app.runtime_settings import RuntimePolicy, get_runtime_store
from app.worker import run_once, process_job
from app import web

PASSWORD = "p2-tests-only-2026"


@pytest.fixture
def service(tmp_path,monkeypatch):
    monkeypatch.setenv("APP_ACCESS_TOKEN", "")
    monkeypatch.setenv("APP_WORKSPACE_MEMBERS", "{}")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    store = DocumentStore(tmp_path / "documents.db")
    app.dependency_overrides[get_document_store] = lambda:store
    accounts=get_account_store()
    for name,roles in [("admin",["admin"]),("curator",["curator"]),("user",["user"])]:
        accounts.create(name,PASSWORD,name,roles)
    with TestClient(app) as admin:
        response=admin.post('/api/auth/login',json={"username":"admin","password":PASSWORD})
        admin.headers['X-CSRF-Token']=response.json()['csrf_token']
        yield admin,store
    app.dependency_overrides.pop(get_document_store,None)


def upload(client,name='example.txt',text=b'example content',key='request-key-0001',data=None):
    return client.post('/api/documents/upload',files={'file':(name,text)},data=data or {},headers={'Idempotency-Key':key})


def test_settings_auth_validation_revision_reset_and_secrets(service):
    admin,store=service
    saved=admin.get('/api/admin/settings').json()
    assert 'deepseek_api_key' not in str(saved)
    assert saved['worker']['online_workers']==0
    values={**saved['values'],'retrieval_top_k':8,'chunk_size':400,'chunk_overlap':80}
    changed=admin.put('/api/admin/settings',json={'revision':saved['revision'],'values':values})
    assert changed.status_code==200
    assert changed.json()['values']['retrieval_top_k']==8
    assert admin.put('/api/admin/settings',json={'revision':saved['revision'],'values':values}).status_code==409
    assert admin.put('/api/admin/settings',json={'revision':changed.json()['revision'],'values':{**values,'chunk_overlap':500}}).status_code==422
    with TestClient(app) as user:
        login=user.post('/api/auth/login',json={'username':'curator','password':PASSWORD})
        user.headers['X-CSRF-Token']=login.json()['csrf_token']
        assert user.get('/api/admin/settings').status_code==403
    reset=admin.post('/api/admin/settings/reset',json={'revision':changed.json()['revision']})
    assert reset.status_code==200
    assert reset.json()['values']['retrieval_top_k']==5


def test_upload_is_queued_and_idempotent_before_and_after_processing(service):
    admin,store=service
    first=upload(admin)
    assert first.status_code==202
    job=first.json()
    assert store.list_documents()==[]
    assert job['status']=='queued'
    repeated=upload(admin)
    assert repeated.json()['job_id']==job['job_id']
    assert upload(admin,text=b'different content').status_code==409
    run_once(store,web.INGESTION_DIR)
    assert store.get_ingestion_job(job['job_id'])['status']=='completed'
    assert upload(admin).json()['job_id']==job['job_id']
    assert len(store.list_documents())==1
    assert list(web.INGESTION_DIR.iterdir())==[]


def test_multiple_workers_enforce_global_concurrency_and_fence_expired_owner(service):
    admin,store=service
    for i in range(5):
        upload(admin,key=f'queue-request-{i}')
    queue=JobQueue(store)
    with ThreadPoolExecutor(max_workers=5) as pool:
        claimed=list(pool.map(lambda _:queue.claim(concurrency=2),range(5)))
    jobs=[job for job in claimed if job]
    assert len(jobs)==2
    with store._connection() as db:
        db.execute('UPDATE ingestion_jobs SET lease_until=0 WHERE job_id=?',(jobs[0]['job_id'],))
        db.commit()
    replacement=queue.claim(concurrency=2)
    assert replacement['job_id']==jobs[0]['job_id']
    assert replacement['lease_token']!=jobs[0]['lease_token']
    with pytest.raises(LeaseLost):
        queue.complete(jobs[0],{'id':'forged','title':'stale','text':'stale'})
    assert store.list_documents()==[]
    process_job(store,replacement,web.INGESTION_DIR)
    assert len(store.list_documents())==1


def test_worker_heartbeat_is_not_blocked_by_a_document_write_transaction(service):
    _,store=service
    with store._connection() as db:
        db.execute('BEGIN IMMEDIATE')
        JobQueue(store).heartbeat('independent-heartbeat',1234)
        assert get_runtime_store().online_workers()==1
        db.rollback()
    with get_runtime_store().connection() as db:
        db.execute('UPDATE worker_heartbeats SET last_seen=0')
    assert get_runtime_store().online_workers()==0


def test_transient_retry_keeps_input_but_terminal_failure_alerts_and_cleans(service):
    admin,store=service
    job_id=upload(admin).json()['job_id']
    with patch('app.web.extract_text',side_effect=OSError('transient private path')):
        run_once(store,web.INGESTION_DIR)
    retry=store.get_ingestion_job(job_id)
    assert retry['status']=='queued'
    assert retry['attempts']==1
    assert len(list(web.INGESTION_DIR.iterdir()))==1
    with store._connection() as db:
        db.execute('UPDATE ingestion_jobs SET available_at=0,max_attempts=2 WHERE job_id=?',(job_id,))
        db.commit()
    with patch('app.web.extract_text',side_effect=OSError('transient private path')):
        run_once(store,web.INGESTION_DIR)
    assert store.get_ingestion_job(job_id)['status']=='failed'
    assert list(web.INGESTION_DIR.iterdir())==[]
    alerts=admin.get('/api/task-alerts').json()['alerts']
    assert len(alerts)==1
    assert 'private path' not in str(alerts)
    assert admin.post('/api/task-alerts/'+job_id+'/acknowledge').status_code==204
    assert admin.get('/api/task-alerts').json()['worker']['unacknowledged_alerts']==0


def test_rebuild_is_atomic_preserves_approval_and_historical_sources(service):
    admin,store=service
    original=store.upsert({'id':'guide','title':'Source','text':'long example content ' * 200})
    approved=store.review_document('guide','approved','reviewer',expected_revision=original['revision'])
    old_chunks=store.search('example',top_k=20)
    saved=admin.get('/api/admin/settings').json()
    values={**saved['values'],'chunk_size':300,'chunk_overlap':40}
    changed=admin.put('/api/admin/settings',json={'revision':saved['revision'],'values':values}).json()
    assert changed['index']['needs_rebuild']
    response=admin.post('/api/index/rebuild',headers={'Idempotency-Key':'index-rebuild-one'})
    assert response.status_code==202
    assert store.search('example',top_k=20)==old_chunks
    assert admin.post('/api/index/rebuild',headers={'Idempotency-Key':'index-rebuild-one'}).json()['job_id']==response.json()['job_id']
    run_once(store,web.INGESTION_DIR)
    assert not store.index_status()['needs_rebuild']
    assert store.list_documents()[0]['revision']==approved['revision']
    assert store.list_documents()[0]['medical_review']=='approved'
    assert store.search('example',top_k=20)!=old_chunks


def test_queued_replacement_cannot_overwrite_newer_edit(service):
    admin,store=service
    store.upsert({'id':'guide','title':'old','text':'old text'})
    job=upload(admin,data={'document_id':'guide'}).json()
    store.upsert({'id':'guide','title':'newer edit','text':'do not overwrite'})
    run_once(store,web.INGESTION_DIR)
    assert store.get_ingestion_job(job['job_id'])['status']=='failed'
    assert store.list_documents()[0]['text']=='do not overwrite'


def test_queued_upload_cannot_restore_a_document_archived_after_submission(service):
    admin,store=service
    original=store.upsert({'id':'guide','title':'old','text':'old text'})
    job=upload(admin,data={'document_id':'guide'}).json()
    store.upsert({**original,'status':'archived'})
    run_once(store,web.INGESTION_DIR)
    assert store.get_ingestion_job(job['job_id'])['status']=='failed'
    assert store.list_documents()[0]['status']=='archived'


def test_actual_separate_worker_process_reads_durable_queue(service):
    admin,store=service
    job=upload(admin,key='subprocess-request').json()
    env={**os.environ,'DOCUMENTS_DATABASE_PATH':str(store.path),'INGESTION_DIRECTORY':str(web.INGESTION_DIR),
         'RUNTIME_DATABASE_PATH':str(get_settings().runtime_database_path)}
    result=subprocess.run([str(Path('.venv/Scripts/python.exe').resolve()),'-m','app.worker','--once'],env=env,capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stderr
    assert store.get_ingestion_job(job['job_id'])['status']=='completed'
    assert len(store.list_documents())==1


def test_crashed_process_is_recovered_by_a_new_process_without_duplicate_documents(service):
    admin,store=service
    job=upload(admin,key='crash-recovery-request').json()
    env={**os.environ,'DOCUMENTS_DATABASE_PATH':str(store.path),'INGESTION_DIRECTORY':str(web.INGESTION_DIR),
         'RUNTIME_DATABASE_PATH':str(get_settings().runtime_database_path)}
    python=str(Path('.venv/Scripts/python.exe').resolve())
    code='from app.config import get_settings; from app.retrieval import DocumentStore; from app.jobs import JobQueue; import os; JobQueue(DocumentStore(get_settings().documents_database_path)).claim(lease_seconds=.2); os._exit(17)'
    crashed=subprocess.run([python,'-c',code],env=env,capture_output=True,timeout=30)
    assert crashed.returncode==17
    assert store.get_ingestion_job(job['job_id'])['status']=='processing'
    time.sleep(.3)
    recovered=subprocess.run([python,'-m','app.worker','--once'],env=env,capture_output=True,text=True,timeout=30)
    assert recovered.returncode==0,recovered.stderr
    saved=store.get_ingestion_job(job['job_id'])
    assert saved['status']=='completed'
    assert saved['attempts']==2
    assert len(store.list_documents())==1


def test_rebuild_rollback_leaves_all_original_chunks_intact(service):
    admin,store=service
    for key in ('first','second'):
        store.upsert({'id':key,'title':key,'text':'example reference '*150})
    original=store.search('example',top_k=20)
    response=admin.post('/api/index/rebuild',headers={'Idempotency-Key':'failed-rebuild-request'})
    real=store._insert_chunks
    calls=0
    def fail_after_first(*args,**kwargs):
        nonlocal calls
        calls+=1
        if calls==2:
            raise RuntimeError('synthetic failure')
        return real(*args,**kwargs)
    with patch.object(store,'_insert_chunks',side_effect=fail_after_first):
        run_once(store,web.INGESTION_DIR)
    assert store.get_ingestion_job(response.json()['job_id'])['status']=='failed'
    assert store.search('example',top_k=20)==original


def test_new_requests_use_saved_defaults_and_in_flight_answers_keep_configuration_snapshot(service):
    admin,store=service
    for i in range(9):
        doc=store.upsert({'id':f'guide-{i}','title':f'Guide {i}','text':'example reference evidence'})
        store.review_document(doc['id'],'approved','reviewer',expected_revision=doc['revision'])
    settings=admin.get('/api/admin/settings').json()
    values={**settings['values'],'retrieval_top_k':3,'deepseek_model':'deepseek-chat'}
    saved=admin.put('/api/admin/settings',json={'revision':settings['revision'],'values':values}).json()
    @dataclass
    class Answer:
        answer:str='Synthetic answer [1]'
        claims:list=field(default_factory=list)
    changed=False
    async def generate(question,sources):
        nonlocal changed
        if not changed:
            changed=True
            get_runtime_store().save(saved['revision'],RuntimePolicy(**{**values,'retrieval_top_k':10,'deepseek_model':'deepseek-reasoner'}),'test-operator')
        return Answer()
    with TestClient(app) as user:
        login=user.post('/api/auth/login',json={'username':'user','password':PASSWORD})
        user.headers['X-CSRF-Token']=login.json()['csrf_token']
        conversation_id=user.post('/api/conversations',json={}).json()['id']
        with patch('app.rag_api.generate_grounded_answer',generate):
            first=user.post(f'/api/conversations/{conversation_id}/messages',json={'message':'example reference'}).json()
            second=user.post(f'/api/conversations/{conversation_id}/messages',json={'message':'example reference'}).json()
        assert len(first['sources'])==3
        assert first['message']['metadata']['configuration']=={'revision':saved['revision'],'model':'deepseek-chat'}
        assert len(second['sources'])==9
        assert second['message']['metadata']['configuration']['model']=='deepseek-reasoner'
        assert second['message']['metadata']['top_k']==10


def test_model_key_persists_without_leaking_or_resetting(service):
    from app.runtime_settings import RuntimeSettingsStore, get_effective_settings
    admin, _ = service
    saved = admin.get('/api/admin/settings').json()
    key = 'sk-runtime-test-only'
    updated = admin.put('/api/admin/settings', json={
        'revision': saved['revision'], 'values': saved['values'], 'model_api_key': key,
    })
    assert updated.status_code == 200
    assert updated.json()['model_key_configured']
    assert key not in updated.text
    assert get_effective_settings().deepseek_api_key.get_secret_value() == key
    assert RuntimeSettingsStore(get_runtime_store().path).model_key().get_secret_value() == key
    # An outdated editor cannot replace the credential.
    assert admin.put('/api/admin/settings', json={
        'revision': saved['revision'], 'values': saved['values'], 'model_api_key': 'sk-stale',
    }).status_code == 409
    updated = updated.json()
    kept = admin.put('/api/admin/settings', json={'revision': updated['revision'], 'values': updated['values']})
    reset = admin.post('/api/admin/settings/reset', json={'revision': kept.json()['revision']})
    assert reset.status_code == 200
    assert get_effective_settings().deepseek_api_key.get_secret_value() == key
    assert key not in reset.text
    with get_runtime_store().connection() as db:
        assert key not in str([tuple(row) for row in db.execute('SELECT * FROM configuration_events')])
        assert key not in str([tuple(row) for row in db.execute('SELECT * FROM runtime_configuration')])
    # Both validation paths must omit the secret input.
    for bad in ['', 'sk-secret with-space', 'x' * 4097]:
        response = admin.post('/api/admin/settings/test-connection', json={'model_api_key': bad})
        assert response.status_code == 422
        if bad:
            assert bad not in response.text


def test_model_connection_uses_draft_or_saved_key_without_saving(service, monkeypatch):
    from app.runtime_settings import get_effective_settings
    admin, _ = service
    monkeypatch.setenv('DEEPSEEK_API_KEY', '')
    get_settings.cache_clear()
    before = admin.get('/api/admin/settings').json()
    assert admin.post('/api/admin/settings/test-connection', json={}).status_code == 400
    with patch('app.system_api.create_model') as factory:
        factory.return_value.ainvoke = AsyncMock(return_value=object())
        response = admin.post('/api/admin/settings/test-connection', json={
            'model_api_key': 'sk-draft-only', 'deepseek_model': 'deepseek-chat', 'model_timeout_seconds': 60,
        })
        assert response.status_code == 200
        assert response.json()['ok']
        assert response.json()['latency_ms'] >= 0
        assert 'sk-draft-only' not in response.text
        config = factory.call_args.args[0]
        assert config.deepseek_api_key.get_secret_value() == 'sk-draft-only'
        assert config.model_timeout_seconds == 30
        assert factory.call_args.kwargs['max_retries'] == 0
    assert admin.get('/api/admin/settings').json()['revision'] == before['revision']
    assert not get_effective_settings().deepseek_api_key.get_secret_value()
    admin.put('/api/admin/settings', json={
        'revision': before['revision'], 'values': before['values'], 'model_api_key': 'sk-saved-only',
    })
    with patch('app.system_api.create_model') as factory:
        factory.return_value.ainvoke = AsyncMock(return_value=object())
        assert admin.post('/api/admin/settings/test-connection', json={}).status_code == 200
        assert factory.call_args.args[0].deepseek_api_key.get_secret_value() == 'sk-saved-only'
    with TestClient(app) as curator:
        login = curator.post('/api/auth/login', json={'username': 'curator', 'password': PASSWORD})
        curator.headers['X-CSRF-Token'] = login.json()['csrf_token']
        assert curator.post('/api/admin/settings/test-connection', json={}).status_code == 403


@pytest.mark.parametrize('status', [400, 401, 402, 403, 404, 429, 500])
def test_model_connection_sanitizes_provider_errors(service, status):
    import httpx
    from openai import APIStatusError
    admin, _ = service
    response = httpx.Response(status, request=httpx.Request('POST', 'https://api.deepseek.com/chat/completions'))
    failure = APIStatusError('sk-provider-secret', response=response, body={'error': 'sk-provider-secret'})
    with patch('app.system_api.create_model') as factory:
        factory.return_value.ainvoke = AsyncMock(side_effect=failure)
        result = admin.post('/api/admin/settings/test-connection', json={'model_api_key': 'sk-draft'})
    assert result.status_code == 502
    assert 'sk-provider-secret' not in result.text
    assert 'sk-draft' not in result.text


def test_model_connection_timeout_and_agent_key_rotation(service):
    from pydantic import SecretStr
    from app.agent import get_agent, _configured_agent
    admin, _ = service
    with patch('app.system_api.create_model') as factory:
        factory.return_value.ainvoke = AsyncMock(side_effect=TimeoutError)
        assert admin.post('/api/admin/settings/test-connection', json={'model_api_key': 'sk-test'}).status_code == 504
    saved = admin.get('/api/admin/settings').json()
    _configured_agent.cache_clear()
    try:
        with patch('app.agent.create_model') as factory, patch('app.agent.build_agent', side_effect=lambda model: object()):
            first = get_agent()
            assert admin.put('/api/admin/settings', json={
                'revision': saved['revision'], 'values': saved['values'], 'model_api_key': 'sk-rotated',
            }).status_code == 200
            second = get_agent()
            assert first is not second
            assert factory.call_args.args[0].deepseek_api_key == SecretStr('sk-rotated')
    finally:
        _configured_agent.cache_clear()


@pytest.mark.parametrize('failure_kind', ['connection', 'response'])
def test_model_connection_network_and_response_errors_are_safe(service, failure_kind):
    import httpx
    from openai import APIConnectionError, APIError
    admin, _ = service
    request = httpx.Request('POST', 'https://api.deepseek.com/chat/completions')
    failure = (APIConnectionError(message='sk-private-network-detail', request=request)
               if failure_kind == 'connection' else
               APIError('sk-private-network-detail', request, body=None))
    with patch('app.system_api.create_model') as factory:
        factory.return_value.ainvoke = AsyncMock(side_effect=failure)
        response = admin.post('/api/admin/settings/test-connection', json={'model_api_key': 'sk-test'})
    assert response.status_code == 502
    assert 'sk-private-network-detail' not in response.text
