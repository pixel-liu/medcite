from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.grounding import GroundedAnswer
from app.main import app
from app.models import ModelNotConfiguredError
from app.rag_api import RetrievalFilters, _answer_filters, get_document_store
from app.retrieval import DocumentStore, chunk_document
from scripts.seed_demo import seed_demo


def document(**updates):
    return {
        "id": "adult-current", "title": "流感预防资料", "text": "流感可以通过接种疫苗、洗手和通风来预防。",
        "source_url": "https://example.org/reviewed", "version": "2026", "population": "adult",
        **updates,
    }


@pytest.fixture
def store(tmp_path):
    return DocumentStore(tmp_path / "documents.db")


def test_persistence_stable_chunks_and_source_metadata(store):
    stored = store.upsert(document())
    reopened = DocumentStore(store.path)
    assert reopened.list_documents() == [stored]
    result = reopened.search("流感怎么预防")
    assert result[0]["document_id"] == "adult-current"
    assert result[0]["id"] == 1
    assert result[0]["chunk_id"] == chunk_document(stored)[0]["chunk_id"]
    assert result[0]["source_url"] == "https://example.org/reviewed"
    assert result[0]["version"] == "2026"
    assert result[0]["population"] == "adult"


def test_replacement_and_deletion_remove_old_retrievable_content(store):
    store.upsert(document(text="AMOXICILLIN"))
    old_id = store.search("AMOXICILLIN")[0]["chunk_id"]
    store.upsert(document(text="VACCINE"))
    assert store.search("AMOXICILLIN") == []
    assert store.search("VACCINE")[0]["chunk_id"] != old_id
    assert len(store.list_documents()) == 1
    assert store.delete("adult-current")
    assert store.search("VACCINE") == []
    assert not store.delete("adult-current")


def test_search_uses_persisted_chunks_instead_of_rechunking_documents(store):
    store.upsert(document(text="PERSISTEDCHUNK"))
    with patch("app.retrieval.chunk_document", side_effect=AssertionError("search must not rechunk")):
        result = store.search("PERSISTEDCHUNK")
    assert result[0]["document_id"] == "adult-current"


def test_legacy_json_is_migrated_once_without_deleting_source(tmp_path):
    legacy_path = tmp_path / "documents.json"
    legacy_path.write_text(json.dumps([document()], ensure_ascii=False), encoding="utf-8")
    database_path = tmp_path / "documents.db"

    first = DocumentStore(database_path)
    assert first.list_documents()[0]["id"] == "adult-current"
    assert first.search("流感预防")[0]["document_id"] == "adult-current"
    assert legacy_path.exists()

    reopened = DocumentStore(database_path)
    assert reopened.list_documents() == first.list_documents()
    assert len(reopened.list_documents()) == 1


def test_ingestion_job_state_survives_reopening_store(tmp_path):
    database_path = tmp_path / "documents.db"
    store = DocumentStore(database_path)
    created = store.create_ingestion_job(
        job_id="job-1",
        filename="guide.txt",
        document_id="guide",
        payload={"title": "Guide", "temporary_path": "pending/job-1.txt"},
    )
    assert created["status"] == "queued"

    processing = store.update_ingestion_job("job-1", status="processing")
    assert processing["status"] == "processing"
    completed = store.update_ingestion_job(
        "job-1",
        status="completed",
        document_id="guide",
        result={"chunk_count": 1},
    )
    assert completed["status"] == "completed"

    reopened = DocumentStore(database_path)
    persisted = reopened.get_ingestion_job("job-1")
    assert persisted["filename"] == "guide.txt"
    assert persisted["document_id"] == "guide"
    assert persisted["result"] == {"chunk_count": 1}


def test_version_population_and_archived_filters(store):
    store.upsert(document())
    store.upsert(document(id="child", population="child"))
    store.upsert(document(id="old", version="2020", metadata={"status": "archived"}))
    assert {x["document_id"] for x in store.search("流感预防")} == {"adult-current", "child"}
    assert [x["document_id"] for x in store.search("流感预防", filters={"population": "child"})] == ["child"]
    assert store.search("流感预防", filters={"version": "2020"}) == []
    assert [x["document_id"] for x in store.search("流感预防", filters={"status": "archived", "version": "2020"})] == ["old"]


def test_slicing_preserves_overlap_and_empty_search(store):
    chunks = chunk_document(document(text="A" * 500 + "B" * 300))
    assert len(chunks) == 2
    assert chunks[0]["text"][-100:] == chunks[1]["text"][:100]
    assert store.search("???") == []
    with pytest.raises(ValueError):
        store.upsert(document(text=" "))
    store.upsert(document())
    with pytest.raises(ValueError):
        store.search("流感", filters={"unknown": "value"})


def test_structural_chunks_preserve_section_metadata(store):
    text = "# 接种建议\n\n疫苗可用于预防。\n\n## 日常防护\n\n洗手和通风也有帮助。"
    chunks = chunk_document(document(text=text), size=30, overlap=5)
    assert chunks
    assert all("chunk" in chunk["metadata"] for chunk in chunks)
    assert chunks[0]["metadata"]["chunk"]["start_offset"] == 0
    assert any(chunk["metadata"]["chunk"]["section"] == "日常防护" for chunk in chunks)
    store.upsert(document(text=text))
    result = store.search("日常防护")
    assert result[0]["retrieval"]["strategy"] == "rrf"


def test_optional_vector_candidate_hook_can_extend_local_hybrid_retrieval(tmp_path):
    def vector_candidate(_question, chunks, _limit):
        return {chunks[0]["chunk_id"]: 0.9}

    vector_store = DocumentStore(tmp_path / "documents.db", vector_search=vector_candidate)
    vector_store.upsert(document(text="与问题没有词面重合的内容"))
    result = vector_store.search("unmatchedterm")
    assert result[0]["document_id"] == "adult-current"
    assert result[0]["retrieval"]["vector_rank"] == 1


@pytest.fixture
def client(store):
    app.dependency_overrides[get_document_store] = lambda: store
    with TestClient(app, headers={"Authorization": "Bearer offline-tests-only"}) as client:
        yield client
    app.dependency_overrides.pop(get_document_store, None)


def test_document_routes_replace_delete_and_validate(client):
    created = client.post("/api/documents", json=document())
    assert created.status_code == 200
    assert len(client.get("/api/documents").json()["documents"]) == 1
    review = client.post(
        "/api/documents/adult-current/reviews",
        json={"status": "approved", "reviewer": "审核人甲", "notes": "完成范围核对", "revision": created.json()["revision"]},
    )
    assert review.status_code == 200
    assert review.json()["medical_review"] == "approved"
    assert client.get("/api/documents/adult-current/reviews").json()["reviews"][0]["reviewer"] == "token-operator"
    response = client.post("/api/retrieve", json={"question": "流感预防", "filters": {"population": "adult"}})
    assert response.status_code == 200
    assert response.json()["sources"][0]["document_id"] == "adult-current"
    debug = client.post("/api/retrieve?include_diagnostics=true", json={"question": "no-matching-term"}).json()
    assert debug["sources"] == []
    assert debug["diagnostics"]["strategy"] == "baseline"
    assert debug["diagnostics"]["latency_ms"] >= 0
    assert client.post("/api/documents", json=document(title="VACCINE", text="VACCINE")).status_code == 200
    assert client.post("/api/retrieve", json={"question": "流感"}).json() == {"sources": []}
    assert client.delete("/api/documents/adult-current").status_code == 200
    assert client.delete("/api/documents/adult-current").status_code == 404
    assert client.post("/api/ask", json={"question": " "}).status_code == 422
    assert client.post("/api/retrieve", json={"question": "流感", "top_k": 21}).status_code == 422
    assert client.post("/api/retrieve", json={"question": "流感", "filters": {"wrong": "x"}}).status_code == 422


def test_ask_supplies_selected_sources_to_grounding(client, store):
    store.upsert(document())
    generated = GroundedAnswer(answer="可以接种疫苗。[1]", citation_ids=[1], refused=False, reason=None, citation_check={"valid": True})
    with patch("app.rag_api.generate_grounded_answer", new_callable=AsyncMock, return_value=generated) as generate:
        response = client.post("/api/ask", json={"question": "流感怎么预防？"})
    assert response.status_code == 200
    data = response.json()
    assert data["answer"] == asdict(generated)["answer"]
    assert data["sources"][0]["id"] == 1
    assert generate.await_args.args[1] == data["sources"]


def test_document_id_with_slash_can_be_deleted_from_browser(client):
    assert client.post("/api/documents", json=document(id="guide/2026")).status_code == 200
    assert client.delete("/api/documents/guide%2F2026").status_code == 200
    assert client.get("/api/documents").json() == {"documents": []}


@pytest.mark.parametrize("document_id", [".", "..", "guide/../2026"])
def test_document_ids_that_browsers_normalize_are_rejected(client, document_id):
    assert client.post("/api/documents", json=document(id=document_id)).status_code == 422


def test_no_sources_refuses_without_model_and_missing_model_is_503(client, store):
    response = client.post("/api/ask", json={"question": "流感怎么预防？"})
    assert response.status_code == 200
    assert response.json()["refused"]
    assert response.json()["sources"] == []
    store.upsert(document())
    with patch("app.rag_api.generate_grounded_answer", side_effect=ModelNotConfiguredError("请配置密钥")):
        assert client.post("/api/ask", json={"question": "流感预防"}).status_code == 503


def test_seed_demo_merges_real_fixture_without_reactivating_archived_documents(store):
    store.upsert(document(id="existing-personal-document"))
    corpus_path = Path(__file__).resolve().parents[1] / "evaluations/corpus.json"
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    archived_ids = {item["id"] for item in corpus if item["metadata"]["status"] == "archived"}
    assert archived_ids, "真实语料应覆盖归档版本"
    report = seed_demo(corpus_path, store.path)
    assert report == {"imported": len(corpus), "archived": len(archived_ids), "total": len(corpus) + 1}
    saved = {item["id"]: item for item in store.list_documents()}
    assert "existing-personal-document" in saved
    assert all(saved[document_id]["status"] == "archived" for document_id in archived_ids)
    assert all(isinstance(item["source_url"], str) for item in saved.values())
    assert all("doc_id" not in item for item in saved.values())
    assert not archived_ids.intersection(item["document_id"] for item in store.search("版本资料", top_k=20))
    assert seed_demo(corpus_path, store.path) == report


def test_medical_review_history_updates_document_and_search_filter(store):
    saved = store.upsert(document())
    assert saved["medical_review"] == "pending"
    assert store.search("接种疫苗", filters={"medical_review": "approved"}) == []

    reviewed = store.review_document("adult-current", "approved", "医生甲", "核对资料范围")

    assert reviewed["medical_review"] == "approved"
    assert reviewed["metadata"]["medical_reviewer"] == "医生甲"
    history = store.list_document_reviews("adult-current")
    assert history[0]["status"] == "approved"
    source = store.search("接种疫苗", filters={"medical_review": "approved"})[0]
    assert source["medical_review"] == "approved"
    assert source["metadata"]["medical_review"] == "approved"


def test_answer_filter_can_require_approved_medical_sources(monkeypatch):
    monkeypatch.setattr(
        "app.rag_api.get_settings",
        lambda: SimpleNamespace(require_approved_medical_sources=True),
    )
    selected = _answer_filters(RetrievalFilters(medical_review="pending"))
    assert selected["medical_review"] == "approved"


def test_evaluation_report_routes_expose_only_safe_summary_fields(client, tmp_path, monkeypatch):
    results = tmp_path / "results"
    report_dir = results / "retrieval-fixture"
    report_dir.mkdir(parents=True)
    report_dir.joinpath("report.json").write_text(json.dumps({
        "created_at": "2026-11-24T16:00:00+08:00",
        "top_k": 5,
        "summary": {
            "mode": "retrieval", "cases": 1, "mean_document_recall": 1.0,
            "hit_all_rate": 1.0, "filter_violations": 0, "generation_attempted": 0,
            "generation_errors": 0, "retrieval_failures": [],
            "semantic_support": "pending_human_review", "medical_review": "pending_professional_review",
        },
        "cases": [{
            "case_id": "case-1", "category": "direct", "question": "测试问题",
            "expected_should_abstain": False,
            "retrieval": {"eligible": True, "document_recall": 1.0, "hit_all": True, "filters_respected": True},
            "generation": {"answer": "不应暴露", "error_type": None, "refused": False, "citation_numbers_valid": True},
            "human_review": {"status": "pending", "reviewer": "不应暴露"},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr("app.evaluation_reports.RESULTS_DIR", results)

    listed = client.get("/api/evaluations")
    assert listed.status_code == 200
    assert listed.json()["reports"][0]["id"] == "retrieval-fixture"

    detail = client.get("/api/evaluations/retrieval-fixture")
    assert detail.status_code == 200
    case = detail.json()["cases"][0]
    assert case["generation"] == {"error_type": None, "refused": False, "citation_numbers_valid": True}
    assert case["human_review"] == {"status": "pending"}
    assert "answer" not in case
    assert client.get("/api/evaluations/../report.json").status_code == 404
