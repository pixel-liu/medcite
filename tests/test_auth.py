"""Integration checks for account boundaries on the actual application middleware."""

import sqlite3
import time
from dataclasses import dataclass, field
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.accounts import COOKIE_NAME, get_account_store, token_hash
from app.conversations import ConversationStore
from app.main import app
from app.rag_api import get_document_store
from app.retrieval import DocumentStore

PASSWORD = "only-for-tests-2026"


@dataclass
class Answer:
    answer: str = "A source-based explanation. [1]"
    citation_ids: list = field(default_factory=lambda: [1])
    citation_check: dict = field(default_factory=lambda: {"valid": True})
    claims: list = field(default_factory=lambda: [{"text": "Explanation", "citation_ids": [1]}])
    refused: bool = False
    reason: str | None = None


async def _grounded_answer(_question, _sources):
    return Answer()


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ACCESS_TOKEN", "")
    monkeypatch.setenv("APP_WORKSPACE_MEMBERS", "{}")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "true")
    documents = DocumentStore(tmp_path / "documents.db")
    app.dependency_overrides[get_document_store] = lambda: documents
    with TestClient(app) as anonymous:
        yield anonymous, documents, get_account_store()
    app.dependency_overrides.pop(get_document_store, None)


def register(client, username):
    response = client.post("/api/auth/register", json={
        "username": username, "display_name": username, "password": PASSWORD,
    })
    assert response.status_code == 201, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return response


def login(client, username):
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return response.json()["user"]


def test_anonymous_boundaries_and_distinct_pages(service):
    anonymous, _, _ = service
    response = anonymous.get("/")
    assert response.status_code == 200
    assert 'data-surface="user"' in response.text
    assert 'id="app-sidebar"' not in response.text
    assert anonymous.get("/login").status_code == 200
    redirect = anonymous.get("/admin", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/login?next=/admin"
    for path in ["/api/auth/me", "/api/documents", "/api/conversations", "/metrics", "/openapi.json"]:
        assert anonymous.get(path).status_code == 401
    assert anonymous.post("/api/ask", json={"question": "test"}).status_code == 401


def test_registration_cannot_grant_roles_and_credentials_are_not_stored_plaintext(service):
    client, _, accounts = service
    rejected = client.post("/api/auth/register", json={
        "username": "attacker", "display_name": "x", "password": PASSWORD, "roles": ["admin"],
    })
    assert rejected.status_code == 422
    response = register(client, "alice")
    assert response.json()["user"]["roles"] == ["user"]
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=lax" in response.headers["set-cookie"].lower()
    token = client.cookies[COOKIE_NAME]
    with accounts.connection() as db:
        row = db.execute("SELECT * FROM accounts").fetchone()
        assert PASSWORD not in row["password_hash"]
        assert db.execute("SELECT token_hash FROM account_sessions").fetchone()[0] == token_hash(token)
    me = client.get("/api/auth/me")
    assert me.json()["user"]["username"] == "alice"
    assert me.headers["cache-control"] == "no-store"
    assert "password" not in me.text
    for path in ["/admin", "/api/documents", "/api/evaluations", "/metrics", "/api/ingestion-jobs/test", "/openapi.json"]:
        assert client.get(path).status_code == 403
    assert client.post("/api/documents", json={"title": "x", "text": "x"}).status_code == 403
    assert client.post("/api/retrieve", json={"question": "x"}).status_code == 403


def test_csrf_origin_session_rotation_and_logout_revocation(service):
    client, _, _ = service
    register(client, "alice")
    old_token = client.cookies[COOKIE_NAME]
    old_csrf = client.headers.pop("X-CSRF-Token")
    assert client.post("/api/conversations", json={}).status_code == 403
    client.headers["X-CSRF-Token"] = old_csrf
    assert client.post("/api/conversations", json={}, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post("/api/conversations", json={}).status_code == 200
    assert client.post("/api/auth/login", data={"username": "alice", "password": PASSWORD}).status_code == 415
    login(client, "alice")
    assert client.cookies[COOKIE_NAME] != old_token
    with TestClient(app) as replay:
        replay.cookies.set(COOKIE_NAME, old_token)
        assert replay.get("/api/auth/me").status_code == 401
    new_token = client.cookies[COOKIE_NAME]
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/auth/me").status_code == 401
    client.cookies.set(COOKIE_NAME, new_token)
    assert client.get("/api/auth/me").status_code == 401


def test_same_workspace_users_cannot_read_write_stream_or_review_each_others_history(service):
    alice, _, accounts = service
    register(alice, "alice")
    conversation_id = alice.post("/api/conversations", json={"title": "Private A"}).json()["id"]
    with patch("app.rag_api.generate_grounded_answer", _grounded_answer):
        sent = alice.post(f"/api/conversations/{conversation_id}/messages", json={"message": "question"})
    assert sent.status_code == 200
    with TestClient(app) as bob:
        register(bob, "bob")
        assert bob.get("/api/conversations").json() == {"conversations": []}
        assert bob.get(f"/api/conversations/{conversation_id}").status_code == 404
        for suffix in ["messages", "messages/stream"]:
            assert bob.post(f"/api/conversations/{conversation_id}/{suffix}", json={"message": "forged"}).status_code == 404
        assert bob.post(f"/api/conversations/{conversation_id}/messages/{sent.json()['message']['id']}/claim-reviews",
                        json={"claim_index": 0, "support": "supported"}).status_code == 403
    accounts.create("admin", PASSWORD, "Admin", ["admin"])
    with TestClient(app) as administrator:
        login(administrator, "admin")
        assert administrator.get(f"/api/conversations/{conversation_id}").status_code == 404
        assert administrator.post(f"/api/conversations/{conversation_id}/messages/{sent.json()['message']['id']}/claim-reviews",
                                  json={"claim_index": 0, "support": "supported"}).status_code == 404
    assert len(alice.get(f"/api/conversations/{conversation_id}").json()["messages"]) == 2


def test_public_qa_cannot_select_unapproved_or_archived_sources_including_stream(service):
    user, documents, _ = service
    register(user, "alice")
    for document_id in ["approved", "pending", "archived"]:
        doc = documents.upsert({"id": document_id, "title": document_id, "text": "washing hands prevents illness"})
        if document_id != "pending":
            doc = documents.review_document(document_id, "approved", "reviewer", expected_revision=doc["revision"])
        if document_id == "archived":
            documents.upsert({**doc, "status": "archived"})
    with patch("app.rag_api.generate_grounded_answer", _grounded_answer) as model:
        for path, payload in [("/api/ask", {"question": "washing hands"})]:
            result = user.post(path, json=payload)
            assert [s["document_id"] for s in result.json()["sources"]] == ["approved"]
        forged = user.post("/api/ask", json={"question": "washing hands", "filters": {
            "status": "archived", "medical_review": "pending", "document_id": "pending",
        }})
        assert forged.json()["sources"] == []
        conversation_id = user.post("/api/conversations", json={}).json()["id"]
        streamed = user.post(f"/api/conversations/{conversation_id}/messages/stream", json={"message": "washing hands"})
        assert streamed.status_code == 200
        assert '"document_id": "pending"' not in streamed.text
        assert '"document_id": "archived"' not in streamed.text
        assert '"document_id": "approved"' in streamed.text
        history = user.get(f"/api/conversations/{conversation_id}").json()
        for message in history["messages"]:
            assert message["metadata"]["filters"]["medical_review"] == "approved"
            assert message["metadata"]["filters"]["status"] == "current"


def test_staff_roles_and_reviewer_identity_are_enforced(service):
    _, documents, accounts = service
    accounts.create("curator", PASSWORD, "Curator", ["curator"])
    reviewer = accounts.create("reviewer", PASSWORD, "Reviewer", ["reviewer"])
    with TestClient(app) as curator, TestClient(app) as clinician:
        login(curator, "curator")
        assert curator.get("/admin").status_code == 200
        created = curator.post("/api/documents", json={"id": "guide", "title": "Guide", "text": "washing hands"})
        assert created.status_code == 200
        review_payload = {"status": "approved", "revision": created.json()["revision"], "reviewer": "forged"}
        assert curator.post("/api/documents/guide/reviews", json=review_payload).status_code == 403
        login(clinician, "reviewer")
        assert clinician.get("/api/documents").status_code == 200
        assert clinician.post("/api/documents", json={"title": "x", "text": "x"}).status_code == 403
        assert clinician.delete("/api/documents/guide").status_code == 403
        assert clinician.delete("/api/documents/guide/reviews").status_code == 403
        reviewed = clinician.post("/api/documents/guide/reviews", json=review_payload)
        assert reviewed.status_code == 200
        assert documents.list_document_reviews("guide")[0]["reviewer"] == reviewer["id"]
        assert reviewed.json()["metadata"]["medical_reviewer"] == reviewer["id"]
        assert clinician.get("/metrics").status_code == 403


def test_expired_disabled_and_invalid_sessions_fail_closed(service):
    client, _, accounts = service
    register(client, "alice")
    with accounts.connection() as db:
        db.execute("UPDATE account_sessions SET expires_at=?", (time.time() - 1,))
    assert client.get("/api/auth/me").status_code == 401
    login(client, "alice")
    accounts.disable("alice")
    assert client.get("/api/conversations").status_code == 401
    assert client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 401
    client.cookies.set(COOKIE_NAME, "forged-session")
    assert client.get("/api/auth/me").status_code == 401


def test_login_throttle_persists_and_registration_can_be_disabled(service, monkeypatch):
    client, _, accounts = service
    accounts.create("alice", PASSWORD, "Alice")
    for _ in range(10):
        assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 429
    with TestClient(app) as another_client:
        assert another_client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 429
    monkeypatch.setenv("AUTH_ALLOW_REGISTRATION", "false")
    from app.config import get_settings
    get_settings.cache_clear()
    assert client.post("/api/auth/register", json={"username": "bob", "display_name": "Bob", "password": PASSWORD}).status_code == 403


def test_legacy_conversations_remain_preserved_without_becoming_public(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT, created_at TEXT, updated_at TEXT)")
        db.execute("INSERT INTO conversations VALUES ('legacy', 'old', '2026', '2026')")
    assert ConversationStore(path, owner_id="new-user").get("legacy") is None
    assert ConversationStore(path, owner_id="local-developer").get("legacy")["title"] == "old"
