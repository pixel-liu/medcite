import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.rag_api import get_document_store, router
from app.retrieval import DocumentStore


@pytest.fixture
def store(tmp_path):
    return DocumentStore(tmp_path / "documents.db")


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_document_store] = lambda: store
    with TestClient(app) as client:
        yield client


def document(**updates):
    return {"id": "guide", "title": "预防资料", "text": "日常预防包括规律洗手和通风。", **updates}


def approve(client, saved):
    response = client.post("/api/documents/guide/reviews", json={
        "status": "approved", "reviewer": "审核人甲", "revision": saved["revision"],
    })
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("status", ["approved", "rejected", "not_applicable"])
def test_import_cannot_set_review_decision(client, store, status):
    assert client.post("/api/documents", json=document(medical_review=status)).status_code == 422
    assert store.list_documents() == []


def test_import_metadata_cannot_forge_review_or_reviewer(client, store):
    saved = client.post("/api/documents", json=document(metadata={
        "medical_review": "approved", "medical_reviewer": "伪造审核人",
        "medical_reviewed_at": "2026-01-01", "source_kind": "reference",
    })).json()
    assert saved["medical_review"] == "pending"
    assert saved["metadata"] == {"medical_review": "pending", "source_kind": "reference"}
    assert store.list_document_reviews("guide") == []
    assert store.search("洗手", filters={"medical_review": "approved"}) == []


@pytest.mark.parametrize("changes", [
    {"text": "新版预防资料说明需要规律洗手。"}, {"title": "另一份资料"},
    {"source_url": "https://example.org/new"}, {"source_date": "2026-11-28"},
    {"version": "v2"}, {"population": "children"},
    {"metadata": {"source_kind": "synthetic_project_policy"}},
])
def test_changed_content_requires_new_review_and_retains_history(client, store, changes):
    saved = client.post("/api/documents", json=document()).json()
    reviewed = approve(client, saved)
    payload = {key: value for key, value in reviewed.items() if key not in {"revision", "medical_review"}}
    updated = client.post("/api/documents", json={**payload, **changes}).json()
    assert updated["medical_review"] == "pending"
    assert updated["revision"] != reviewed["revision"]
    assert "medical_reviewer" not in updated["metadata"]
    assert "medical_reviewed_at" not in updated["metadata"]
    assert store.search("洗手", filters={"medical_review": "approved"}) == []
    history = client.get("/api/documents/guide/reviews").json()["reviews"]
    assert len(history) == 1
    assert history[0]["document_revision"] == reviewed["revision"]
    assert history[0]["is_current"] is False
    reviewed_again = approve(client, updated)
    assert reviewed_again["medical_review"] == "approved"
    assert len(store.list_document_reviews("guide")) == 2
    assert store.search("洗手", filters={"medical_review": "approved"})


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_noop_and_archive_preserve_server_review_and_identity(store, decision):
    saved = store.upsert(document())
    reviewed = store.review_document("guide", decision, "审核人甲", expected_revision=saved["revision"])
    for status in ("current", "archived", "current"):
        updated = store.upsert({**reviewed, "status": status, "medical_review": "approved", "metadata": {
            **reviewed["metadata"], "medical_review": "approved", "medical_reviewer": "伪造审核人", "status": status,
        }})
        assert updated["medical_review"] == decision
        assert updated["metadata"]["medical_reviewer"] == "审核人甲"
        assert updated["revision"] == reviewed["revision"]
    assert store.list_document_reviews("guide")[0]["is_current"] is True


def test_stale_review_is_rejected_without_changing_state_or_history(client, store):
    saved = client.post("/api/documents", json=document()).json()
    updated = client.post("/api/documents", json=document(text="正文已由另一位成员更新。"))
    response = client.post("/api/documents/guide/reviews", json={
        "status": "approved", "reviewer": "审核人甲", "revision": saved["revision"],
    })
    assert response.status_code == 409
    assert "重新加载" in response.json()["detail"]
    assert store.list_documents()[0] == updated.json()
    assert store.list_document_reviews("guide") == []


def test_review_requires_valid_revision(client):
    client.post("/api/documents", json=document())
    for extra in ({}, {"revision": "invalid"}):
        assert client.post("/api/documents/guide/reviews", json={
            "status": "approved", "reviewer": "审核人甲", **extra,
        }).status_code == 422


def test_replacement_is_excluded_from_approved_only_answers(client, monkeypatch):
    monkeypatch.setattr("app.rag_api.get_settings", lambda: SimpleNamespace(require_approved_medical_sources=True))
    saved = client.post("/api/documents", json=document()).json()
    reviewed = approve(client, saved)
    payload = {key: value for key, value in reviewed.items() if key not in {"revision", "medical_review"}}
    client.post("/api/documents", json={**payload, "text": "新版资料继续介绍洗手。"})
    with patch("app.grounding.create_model", new_callable=AsyncMock) as model:
        answer = client.post("/api/ask", json={"question": "如何洗手？"})
    assert answer.status_code == 200
    assert answer.json()["refused"] is True
    assert answer.json()["sources"] == []
    model.assert_not_called()


def test_legacy_reviews_are_preserved_but_require_content_bound_approval(store):
    store.upsert(document())
    store.review_document("guide", "approved", "旧审核人")
    with store._connection() as connection:
        connection.execute("ALTER TABLE document_review_events DROP COLUMN document_revision")
        connection.commit()
    reopened = DocumentStore(store.path)
    saved = reopened.list_documents()[0]
    assert saved["medical_review"] == "pending"
    assert saved["metadata"] == {"medical_review": "pending"}
    assert reopened.search("洗手", filters={"medical_review": "approved"}) == []
    history = reopened.list_document_reviews("guide")
    assert history[0]["reviewer"] == "旧审核人"
    assert history[0]["document_revision"] == ""
    assert history[0]["is_current"] is False
    assert DocumentStore(store.path).list_documents() == [saved]


def test_legacy_json_cannot_import_approved_status(tmp_path):
    legacy = tmp_path / "documents.json"
    legacy.write_text(json.dumps([document(metadata={"medical_review": "approved"})]), encoding="utf-8")
    assert DocumentStore(legacy).list_documents()[0]["medical_review"] == "pending"
