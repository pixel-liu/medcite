from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.accounts import get_account_store
from app.main import app
from app.rag_api import get_document_store
from app.retrieval import DocumentStore
from app.worker import run_once
from app import web

PASSWORD = "p1-testing-only-2026"


@dataclass
class Answer:
    answer: str = "Synthetic answer [1]"
    citation_ids: list = field(default_factory=lambda: [1])
    citation_check: dict = field(default_factory=lambda: {"valid": True})
    claims: list = field(default_factory=lambda: [{"text": "Synthetic claim", "evidence": [{"citation_id": 1, "quote": "evidence"}]}])
    refused: bool = False
    reason: str | None = None


async def fake_answer(question, sources):
    return Answer()


def login(client, username, password=PASSWORD):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return response.json()["user"]


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ACCESS_TOKEN", "")
    monkeypatch.setenv("APP_WORKSPACE_MEMBERS", "{}")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    documents = DocumentStore(tmp_path / "documents.db")
    app.dependency_overrides[get_document_store] = lambda: documents
    accounts = get_account_store()
    identities = {}
    for username, roles in [("admin", ["admin"]), ("reviewer", ["reviewer"]), ("curator", ["curator"]), ("alice", ["user"]), ("bob", ["user"])]:
        identities[username] = accounts.create(username, PASSWORD, username, roles)
    with TestClient(app) as admin:
        login(admin, "admin")
        yield admin, documents, accounts, identities
    app.dependency_overrides.pop(get_document_store, None)


def test_account_management_authorization_roles_revocation_and_audit(service):
    admin, _, accounts, users = service
    with TestClient(app) as alice:
        login(alice, "alice")
        assert alice.get("/api/admin/accounts").status_code == 403
        assert alice.patch(f"/api/admin/accounts/{users['alice']['id']}", json={"roles": ["admin"]}).status_code == 403
        changed = admin.patch(f"/api/admin/accounts/{users['alice']['id']}", json={"roles": ["curator"]})
        assert changed.status_code == 200
        assert alice.get("/api/auth/me").status_code == 401
        login(alice, "alice")
        assert alice.get("/api/documents").status_code == 200
        assert alice.get("/api/admin/accounts").status_code == 403
    created = admin.post("/api/admin/accounts", json={"username": "new-reviewer", "display_name": "New reviewer", "password": PASSWORD, "roles": ["reviewer"]})
    assert created.status_code == 201
    listed = admin.get("/api/admin/accounts", params={"q": "new-reviewer"}).json()
    assert listed["total"] == 1
    assert "password" not in str(listed)
    events = admin.get(f"/api/admin/accounts/{created.json()['id']}/events").json()["events"]
    assert events[0]["actor_id"] == users["admin"]["id"]
    assert PASSWORD not in str(events)


def test_last_admin_self_protection_and_disabled_accounts(service):
    admin, _, accounts, users = service
    for payload in [{"active": False}, {"roles": ["user"]}]:
        assert admin.patch(f"/api/admin/accounts/{users['admin']['id']}", json=payload).status_code == 409
    with pytest.raises(ValueError, match="管理员"):
        accounts.disable("admin")
    with TestClient(app) as curator:
        login(curator, "curator")
        assert admin.patch(f"/api/admin/accounts/{users['curator']['id']}", json={"active": False}).status_code == 200
        assert curator.get("/api/auth/me").status_code == 401
        assert curator.post("/api/auth/login", json={"username": "curator", "password": PASSWORD}).status_code == 401
    assert admin.get("/api/admin/accounts", params={"active": False}).json()["total"] == 1


def test_reset_links_are_one_time_expire_and_revoke_sessions(service):
    admin, _, accounts, users = service
    with TestClient(app) as alice:
        login(alice, "alice")
        response = admin.post(f"/api/admin/accounts/{users['alice']['id']}/password-reset")
        assert response.status_code == 200
        assert "#" in response.json()["reset_path"]
        token = response.json()["reset_path"].split("#")[1]
        with accounts.connection() as db:
            assert token not in str([dict(row) for row in db.execute("SELECT * FROM password_resets")])
        payload = {"token": token, "password": "new-p1-password-2026"}
        assert alice.post("/api/auth/reset-password", json=payload).status_code == 204
        assert alice.get("/api/auth/me").status_code == 401
        assert alice.post("/api/auth/reset-password", json=payload).status_code == 422
        assert alice.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 401
        login(alice, "alice", payload["password"])
    token = admin.post(f"/api/admin/accounts/{users['bob']['id']}/password-reset").json()["reset_path"].split("#")[1]
    with accounts.connection() as db:
        db.execute("UPDATE password_resets SET expires_at=0")
    assert admin.post("/api/auth/reset-password", json={"token": token, "password": PASSWORD}).status_code == 422


def test_in_flight_login_cannot_restore_access_after_password_reset(service):
    admin, _, accounts, users = service
    authenticated_before_reset = accounts.authenticate("alice", PASSWORD)
    token = admin.post(f"/api/admin/accounts/{users['alice']['id']}/password-reset").json()["reset_path"].split("#")[1]
    accounts.reset_password(token, "changed-during-login-2026")
    with pytest.raises(ValueError, match="重新登录"):
        accounts.create_session(users["alice"]["id"], 3600, authenticated_before_reset["_session_version"])


def test_task_listing_filtering_reupload_provenance_and_permissions(service):
    admin, documents, _, _ = service
    original = admin.post("/api/documents/upload", files={"file": ("empty.txt", b"   ")}, data={"title": "Original"})
    assert original.status_code == 202
    job_id = original.json()["job_id"]
    run_once(documents, web.INGESTION_DIR)
    listed = admin.get("/api/ingestion-jobs", params={"status": "failed", "q": "empty"}).json()
    assert listed["total"] == 1
    assert listed["counts"]["failed"] == 1
    assert "payload" not in listed["jobs"][0]
    assert listed["jobs"][0]["recovery"] == "reupload"
    assert "admin" in listed["jobs"][0]["actor_name"]
    retry = admin.post("/api/documents/upload", files={"file": ("fixed.txt", b"actual text")}, data={"retry_of": job_id, "title": "Original"})
    assert retry.status_code == 202
    run_once(documents, web.INGESTION_DIR)
    assert retry.json()["parent_job_id"] == job_id
    assert admin.get(f"/api/ingestion-jobs/{job_id}").json()["status"] == "failed"
    assert admin.get(f"/api/ingestion-jobs/{retry.json()['job_id']}").json()["status"] == "completed"
    assert admin.post("/api/documents/upload", files={"file": ("again.txt", b"text")}, data={"retry_of": retry.json()["job_id"]}).status_code == 409
    documents.create_ingestion_job(job_id="other-workspace", filename="secret.txt", document_id=None, payload={}, workspace_id="other")
    assert admin.get("/api/ingestion-jobs", params={"q": "secret"}).json()["total"] == 0
    with TestClient(app) as user:
        login(user, "alice")
        assert user.get("/api/ingestion-jobs").status_code == 403


def test_feedback_consent_owner_scope_immutable_snapshot_and_review_roundtrip(service):
    admin, _, _, users = service
    with TestClient(app) as alice, TestClient(app) as bob, TestClient(app) as reviewer, TestClient(app) as curator:
        for client, name in [(alice,"alice"), (bob,"bob"), (reviewer,"reviewer"), (curator,"curator")]:
            login(client, name)
        conversation_id = alice.post("/api/conversations", json={}).json()["id"]
        with patch("app.rag_api.generate_grounded_answer", fake_answer):
            answer = alice.post(f"/api/conversations/{conversation_id}/messages", json={"message": "Shared question"}).json()
            alice.post(f"/api/conversations/{conversation_id}/messages", json={"message": "PRIVATE OTHER TURN"})
        payload = {"conversation_id": conversation_id, "message_id": answer["message"]["id"], "category": "citation", "notes": "Please check", "consent": True}
        assert alice.post("/api/feedback", json={**payload, "consent": False}).status_code == 422
        assert bob.post("/api/feedback", json=payload).status_code == 404
        shared = alice.post("/api/feedback", json=payload)
        assert shared.status_code == 201
        feedback_id = shared.json()["id"]
        assert alice.post("/api/feedback", json=payload).status_code == 409
        assert bob.get(f"/api/feedback/{feedback_id}").status_code == 404
        assert curator.get("/api/review-feedback").status_code == 403
        assert alice.get("/api/review-feedback").status_code == 403
        detail = reviewer.get(f"/api/review-feedback/{feedback_id}")
        assert detail.status_code == 200
        assert "PRIVATE OTHER TURN" not in detail.text
        assert detail.json()["snapshot"]["question"] == "Shared question"
        assert reviewer.get(f"/api/conversations/{conversation_id}").status_code == 404
        assert admin.get(f"/api/conversations/{conversation_id}").status_code == 404
        resolution = {"version": 1, "decision": "insufficient_evidence", "reply": "We need more evidence."}
        assert curator.post(f"/api/review-feedback/{feedback_id}/resolve", json=resolution).status_code == 403
        assert reviewer.post(f"/api/review-feedback/{feedback_id}/resolve", json=resolution).status_code == 200
        assert admin.post(f"/api/review-feedback/{feedback_id}/resolve", json=resolution).status_code == 409
        result = alice.get(f"/api/feedback/{feedback_id}").json()
        assert result["status"] == "resolved"
        assert result["reviewer_name"] == "reviewer"
        assert result["reply"] == resolution["reply"]
        assert alice.get("/api/feedback").json()["total"] == 1
        assert bob.get("/api/feedback").json()["total"] == 0


def test_feedback_snapshot_stays_fixed_and_other_workspaces_are_excluded(service):
    admin, documents, _, users = service
    from app.conversations import ConversationStore
    from app.feedback import FeedbackStore
    owner = ConversationStore(documents.path, workspace_id="alpha", owner_id=users["alice"]["id"])
    conversation_id = owner.create()["id"]
    message = owner.add_turn(conversation_id, user_content="Original question", assistant_content="Original answer",
                             assistant_sources=[{"id": 1, "title": "Original source", "text": "Original evidence"}])
    feedback = FeedbackStore(owner).submit(conversation_id, message["id"], "citation", "Check")
    with owner._connection() as db:
        db.execute("UPDATE conversation_messages SET content='Changed answer',sources_json='[]' WHERE id=?", (message["id"],))
        db.commit()
    shared = FeedbackStore(owner).get(feedback["id"])
    assert shared["snapshot"]["answer"] == "Original answer"
    assert shared["snapshot"]["sources"][0]["text"] == "Original evidence"
    assert admin.get("/api/review-feedback").json()["total"] == 0
    assert admin.get(f"/api/review-feedback/{feedback['id']}").status_code == 404
