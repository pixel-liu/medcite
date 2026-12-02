import pytest

from app.retrieval import DocumentStore


def test_vector_and_reranker_receive_only_authorized_candidates(tmp_path):
    allowed = {"first", "second"}

    def vectors(question, chunks, limit):
        assert {chunk["document_id"] for chunk in chunks} == allowed
        return {chunk["chunk_id"]: 1.0 for chunk in chunks}

    def rerank(question, chunks):
        assert {chunk["document_id"] for chunk in chunks} == allowed
        return {chunk["chunk_id"]: float(chunk["document_id"] == "second") for chunk in chunks}

    store = DocumentStore(tmp_path / "documents.db", vector_search=vectors, reranker=rerank, strict_retrieval=True)
    for document_id in (*sorted(allowed), "unapproved", "another-workspace"):
        workspace = "private" if document_id == "another-workspace" else "default"
        saved = store.upsert({"id": document_id, "title": document_id, "text": "防护知识"}, workspace)
        if document_id != "unapproved":
            store.review_document(document_id, "approved", "reviewer", "", expected_revision=saved["revision"], workspace_id=workspace)

    diagnostics = {}
    rows = store.search("未出现过的说法", top_k=2, filters={"medical_review": "approved"}, diagnostics=diagnostics)
    assert [row["document_id"] for row in rows] == ["second", "first"]
    assert rows[0]["retrieval"]["fused_rank"] == 2
    assert rows[0]["retrieval"]["rerank_rank"] == 1
    assert diagnostics["strategy"] == "hybrid-rerank"


def test_optional_model_failure_preserves_baseline_results_and_reports_fallback(tmp_path):
    def unavailable(*args):
        raise RuntimeError("model unavailable")

    path = tmp_path / "documents.db"
    fallback = DocumentStore(path, vector_search=unavailable, reranker=unavailable)
    fallback.upsert({"id": "topic", "title": "防护知识", "text": "洗手"})
    baseline = DocumentStore(path).search("洗手")
    diagnostics = {}
    results = fallback.search("洗手", diagnostics=diagnostics)
    assert [row["chunk_id"] for row in results] == [row["chunk_id"] for row in baseline]
    assert diagnostics["strategy"] == "baseline"
    assert diagnostics["embedding_status"] == diagnostics["rerank_status"] == "fallback"

    strict = DocumentStore(path, vector_search=unavailable, strict_retrieval=True)
    with pytest.raises(RuntimeError, match="model unavailable"):
        strict.search("洗手")
