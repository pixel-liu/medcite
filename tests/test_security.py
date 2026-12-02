from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import Settings
from app.rag_api import get_document_store, router
from app.retrieval import DocumentStore
from app.security import AccessContextMiddleware, RequestContext, _current_context


def test_configured_token_is_required_and_request_id_is_returned():
    app = FastAPI()
    app.add_middleware(AccessContextMiddleware, settings=Settings(_env_file=None, app_access_token="secret-token"))

    @app.get("/api/protected")
    def protected():
        return {"ok": True}

    client = TestClient(app)
    denied = client.get("/api/protected")
    assert denied.status_code == 401
    accepted = client.get(
        "/api/protected",
        headers={"Authorization": "Bearer secret-token", "X-Request-ID": "trace-1"},
    )
    assert accepted.status_code == 200
    assert accepted.headers["X-Request-ID"] == "trace-1"
    denied_workspace = client.get(
        "/api/protected",
        headers={"Authorization": "Bearer secret-token", "X-Workspace-ID": "alpha"},
    )
    assert denied_workspace.status_code == 403


def test_member_token_only_accesses_assigned_workspaces(tmp_path):
    app = FastAPI()
    app.add_middleware(AccessContextMiddleware, settings=Settings(
        _env_file=None,
        app_workspace_members={
            "alice": {"token": "alice-token", "workspaces": ["alpha"], "roles": ["admin"]},
            "bob": {"token": "bob-token", "workspaces": ["beta"], "roles": ["admin"]},
        },
    ))
    store = DocumentStore(tmp_path / "documents.db")
    app.include_router(router)
    app.dependency_overrides[get_document_store] = lambda: store
    alice = {"Authorization": "Bearer alice-token", "X-Workspace-ID": "alpha"}
    bob = {"Authorization": "Bearer bob-token", "X-Workspace-ID": "beta"}
    with TestClient(app) as client:
        assert client.get("/api/documents").status_code == 401
        assert client.post("/api/documents", headers=alice, json={
            "id": "guide", "title": "Alpha", "text": "alpha-only",
        }).status_code == 200
        conversation = client.post("/api/conversations", headers=alice, json={}).json()["id"]

        forged = {**bob, "X-Workspace-ID": "alpha", "X-Request-ID": "trace-denied"}
        denied = client.delete("/api/documents/guide", headers=forged)
        assert denied.status_code == 403
        assert denied.headers["X-Request-ID"] == "trace-denied"
        assert client.get("/api/documents", headers=forged).status_code == 403
        assert client.delete("/api/documents/guide", headers=bob).status_code == 404
        assert client.get(f"/api/conversations/{conversation}", headers=bob).status_code == 404
        assert client.get("/api/documents", headers=bob).json()["documents"] == []
        assert client.get("/api/documents", headers=alice).json()["documents"][0]["id"] == "guide"


def test_local_mode_cannot_select_another_workspace():
    app = FastAPI()
    app.add_middleware(AccessContextMiddleware, settings=Settings(_env_file=None))
    with TestClient(app) as client:
        assert client.get("/api/documents", headers={"X-Workspace-ID": "alpha"}).status_code == 401


def test_duplicate_credentials_are_rejected_without_echoing_tokens():
    token = "example-secret-token"
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, app_access_token=token, app_workspace_members={
            "alice": {"token": token, "workspaces": ["alpha"], "roles": ["admin"]},
        })
    assert token not in str(error.value)


def test_documents_are_scoped_by_request_workspace(tmp_path: Path):
    store = DocumentStore(tmp_path / "documents.db")
    first = _current_context.set(RequestContext("alpha", "test", "", True))
    try:
        store.upsert({"id": "guide", "title": "Alpha", "text": "alpha-only"})
        assert [doc["title"] for doc in store.list_documents()] == ["Alpha"]
    finally:
        _current_context.reset(first)
    second = _current_context.set(RequestContext("beta", "test", "", True))
    try:
        assert store.list_documents() == []
        assert store.search("alpha-only") == []
    finally:
        _current_context.reset(second)


def test_workspace_delete_and_id_collision_leave_other_workspace_index_unchanged(tmp_path):
    store = DocumentStore(tmp_path / "documents.db")
    if not store._fts_available:
        pytest.skip("SQLite build lacks FTS5")
    original = store.upsert({"id": "guide", "title": "Alpha", "text": "ultraviolet"}, workspace_id="alpha")

    assert store.search("ultraviolet", workspace_id="alpha")[0]["retrieval"]["fts_rank"] == 1
    assert not store.delete("guide", workspace_id="beta")
    with pytest.raises(ValueError, match="文档 ID 已占用"):
        store.upsert({**original, "text": "overwrite"}, workspace_id="beta")
    assert store.list_documents(workspace_id="alpha") == [original]
    assert store.search("ultraviolet", workspace_id="alpha")[0]["retrieval"]["fts_rank"] == 1
    assert store.search("ultraviolet", workspace_id="beta") == []

    assert store.delete("guide", workspace_id="alpha")
    with store._connection() as connection:
        assert connection.execute("SELECT count(*) FROM chunks_fts").fetchone()[0] == 0
