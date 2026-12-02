"""Regression checks for benchmark metrics, including negative cases."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts.citation_evaluation import audit_citations, judge_citations
from scripts.build_medical_popularization_evaluation import build_evaluation
from scripts.evaluate import evaluate, read_inputs, retrieval_metrics, summarize, ROOT


def test_benchmark_has_valid_gold_references_and_explicit_human_reviews():
    corpus, cases = read_inputs(ROOT / "evaluations/corpus.json", ROOT / "evaluations/cases.json")
    assert 30 <= len(cases) <= 50
    assert {case["category"] for case in cases} == {
        "direct", "paraphrase", "synthesis", "unanswerable", "version_population",
    }
    for case in cases:
        review = case["human_review"]
        assert {"status", "reviewer", "notes"} <= review.keys()
        if review["status"] != "pending":
            assert review["reviewer"], "Completed human reviews must name a reviewer"
    assert any(doc.get("metadata", {}).get("status") == "archived" for doc in corpus)


def test_multi_document_recall_and_filter_leak_are_independent():
    case = {"expected_doc_ids": ["a", "b"], "should_abstain": False,
            "filters": {"version": "v2", "status": "current"}}
    scores = retrieval_metrics(case, [
        {"document_id": "a", "chunk_id": "a:0", "version": "v1", "status": "archived"},
    ])
    assert scores["document_recall"] == 0.5
    assert scores["hit_any"] is True and scores["hit_all"] is False
    assert scores["filters_respected"] is False


def test_empty_gold_does_not_inflate_recall_or_claim_semantic_pass():
    case = {"expected_doc_ids": [], "should_abstain": True}
    metrics = retrieval_metrics(case, [])
    assert metrics["eligible"] is False
    assert metrics["document_recall"] is None
    report = summarize([{
        "category": "unanswerable", "retrieval": metrics,
        "generation": {"citation_numbers_valid": True, "refused": True},
        "expected_should_abstain": True,
    }], "live")
    assert report["citation_number_passes"] == 0  # Refusals are not cited answers.
    assert report["abstention_decisions_matching_fixture"] == 1
    assert report["semantic_support"] == "pending_human_review"


def test_medical_popularization_builder_resolves_every_gold_quote_to_a_chunk(tmp_path):
    corpus, cases = build_evaluation(tmp_path)
    assert len(corpus) == 9
    assert len(cases) == 10
    assert all(case["expected_chunk_ids"] for case in cases)
    assert all(case["human_review"]["status"] == "pending" for case in cases)
    loaded_corpus, loaded_cases = read_inputs(tmp_path / "corpus.json", tmp_path / "cases.json")
    assert len(loaded_corpus) == len(corpus)
    assert len(loaded_cases) == len(cases)


def test_implicit_current_filter_rejects_archived_sources():
    metrics = retrieval_metrics(
        {"expected_doc_ids": ["guide"], "should_abstain": False},
        [{"document_id": "guide", "chunk_id": "guide:1", "status": "archived"}],
    )
    assert metrics["filters_respected"] is False


def test_judge_receives_only_exact_excerpts_and_cannot_credit_unsupported_claims():
    sources = [{"id": 1, "text": "现行上限是 12 条。未被引用的其他内容。"}]
    claims = [
        {"text": "现行上限是 12 条。", "evidence": [{"citation_id": 1, "quote": "现行上限是 12 条"}]},
        {"text": "团队共享同一额度。", "evidence": [{"citation_id": 1, "quote": "现行上限是 12 条"}]},
        {"text": "现行上限是 40 条。", "evidence": [{"citation_id": 1, "quote": "现行上限是 40 条"}]},
    ]
    audit = audit_citations(claims, sources)
    assert audit["quote_coverage"] == 2 / 3
    assert audit["automated_judgment"]["status"] == "not_run"
    response = {
        "claims": [{"id": 1, "status": "supported"}, {"id": 2, "status": "unsupported"}],
        "reference_points": [{"id": 1, "claim_ids": [1]}, {"id": 2, "claim_ids": [1, 2]}],
    }
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=SimpleNamespace(content=json.dumps(response))))
    result = asyncio.run(judge_citations(model, "上限与共享方式？", ["限定 12 条", "团队共享"], audit))
    sent = model.ainvoke.call_args.args[0][1]["content"]
    assert "未被引用的其他内容" not in sent
    assert "40 条" not in sent
    assert result["claim_support_rate"] == 1 / 3
    assert result["reference_coverage"] == 1 / 2
    assert result["claims"][2]["status"] == "unsupported"
    assert result["reference_points"][1]["supporting_claim_ids"] == []
    response["reference_points"][0]["claim_ids"] = [3]
    model.ainvoke.return_value = SimpleNamespace(content=json.dumps(response))
    with pytest.raises(ValueError, match="unknown supporting claim"):
        asyncio.run(judge_citations(model, "上限与共享方式？", ["限定 12 条", "团队共享"], audit))


def test_live_audit_distinguishes_refusal_errors_judge_errors_and_human_review():
    corpus = [{"id": "fixture", "title": "导出规则", "text": "每次最多导出 12 条结果。"}]
    cases = [
        {"id": "asked", "category": "direct", "question": "导出规则的上限？", "expected_doc_ids": ["fixture"],
         "should_abstain": False, "reference_points": ["每次上限 12 条"]},
        {"id": "missing", "category": "unanswerable", "question": "导出规则的总量？", "expected_doc_ids": [],
         "should_abstain": True, "reference_points": []},
    ]
    answer = '{"insufficient_evidence":false,"claims":[{"text":"每次最多导出 12 条结果。","support":"direct","evidence":[{"citation_id":1,"quote":"每次最多导出 12 条结果"}]}]}'
    model = SimpleNamespace(ainvoke=AsyncMock(side_effect=[
        SimpleNamespace(content='{"insufficient_evidence":true,"claims":[]}'),
        SimpleNamespace(content=answer),
    ]))
    judge = SimpleNamespace(ainvoke=AsyncMock(side_effect=RuntimeError("private provider details")))
    rows = asyncio.run(evaluate(corpus, cases, "live", 5, 1, answer_model=model, judge_model=judge))
    summary = summarize(rows, "live")
    assert rows[0]["generation"]["refusal_verdict"] == "unexpected_refusal"
    assert rows[1]["generation"]["refusal_verdict"] == "missed_refusal"
    assert rows[1]["generation"]["citation_audit"]["automated_judgment"] == {"status": "error", "error_type": "RuntimeError"}
    assert summary["missed_refusals"] == summary["unexpected_refusals"] == 1
    assert summary["generation_errors"] == 0
    assert summary["citation_audit"]["automated_judgment_errors"] == 1
    assert summary["citation_audit"]["quote_coverage"] == 1.0
    assert summary["semantic_support"] == "pending_human_review"
    assert all(row["human_review"]["status"] == "pending" for row in rows)


def test_holdout_resolves_synthesis_has_conflicting_versions_and_rejects_empty_gold_when_answerable(tmp_path):
    _, cases = build_evaluation(tmp_path, holdout=True)
    assert len(cases) == 15
    synthesis = [case for case in cases if case["category"] == "synthesis"]
    assert all(len(case["expected_doc_ids"]) >= 2 and len(case["expected_chunk_ids"]) >= 2 for case in synthesis)
    assert any(case["filters"]["status"] == "archived" for case in cases)
    assert all(case["should_abstain"] for case in cases if not case["expected_doc_ids"])
    read_inputs(tmp_path / "corpus.json", tmp_path / "cases.json")
