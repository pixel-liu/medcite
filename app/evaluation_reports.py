"""Read-only access to locally generated evaluation reports."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT


RESULTS_DIR = PROJECT_ROOT / "evaluations" / "results"
REPORT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,119}$")


def _report_path(report_id: str) -> Path:
    if not REPORT_ID.fullmatch(report_id):
        raise ValueError("评估报告标识无效")
    return RESULTS_DIR / report_id / "report.json"


def _read_report(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("summary"), dict) else None


def _summary(report_id: str, report: dict[str, Any]) -> dict[str, Any]:
    summary = report["summary"]
    audit = summary.get("citation_audit") or {}
    return {
        "id": report_id,
        "created_at": report.get("created_at", ""),
        "mode": summary.get("mode", "unknown"),
        "top_k": report.get("top_k"),
        "cases": summary.get("cases", 0),
        "mean_document_recall": summary.get("mean_document_recall"),
        "mean_chunk_recall": summary.get("mean_chunk_recall"),
        "retrieval_p95_ms": summary.get("retrieval_p95_ms"),
        "retrieval_strategy": report.get("retrieval_strategy"),
        "has_retrieval_comparison": bool(report.get("retrieval_comparison")),
        "hit_all_rate": summary.get("hit_all_rate"),
        "filter_violations": summary.get("filter_violations", 0),
        "generation_attempted": summary.get("generation_attempted", 0),
        "generation_errors": summary.get("generation_errors", 0),
        "retrieval_failures": summary.get("retrieval_failures", []),
        "chunk_retrieval_failures": summary.get("chunk_retrieval_failures", []),
        "missed_refusals": summary.get("missed_refusals"),
        "unexpected_refusals": summary.get("unexpected_refusals"),
        "citation_audit": {
            key: audit.get(key)
            for key in ("quote_coverage", "automated_judged_answers", "automated_judgment_errors",
                        "automated_claim_support", "automated_reference_coverage")
        },
        "semantic_support": summary.get("semantic_support", "pending_human_review"),
        "medical_review": summary.get("medical_review", "pending_professional_review"),
    }


def list_reports() -> list[dict[str, Any]]:
    if not RESULTS_DIR.is_dir():
        return []
    reports: list[dict[str, Any]] = []
    for path in RESULTS_DIR.glob("*/report.json"):
        report = _read_report(path)
        if report is not None:
            reports.append(_summary(path.parent.name, report))
    return sorted(reports, key=lambda item: (item["created_at"], item["id"]), reverse=True)


def _case_summary(case: dict[str, Any]) -> dict[str, Any]:
    retrieval = case.get("retrieval") if isinstance(case.get("retrieval"), dict) else {}
    generation = case.get("generation") if isinstance(case.get("generation"), dict) else None
    audit = (generation or {}).get("citation_audit") or {}
    judgment = audit.get("automated_judgment") or {}
    generation_summary = None if generation is None else {
        key: generation.get(key) for key in ("error_type", "refused", "citation_numbers_valid")
    }
    if generation_summary is not None and "refusal_verdict" in generation:
        generation_summary["refusal_verdict"] = generation["refusal_verdict"]
    if generation_summary is not None and audit:
        generation_summary["citation_audit"] = {
            "quote_coverage": audit.get("quote_coverage"),
            "judgment_status": judgment.get("status"),
            "claim_support": judgment.get("claim_support_rate"),
            "reference_coverage": judgment.get("reference_coverage"),
        }
    review = case.get("human_review") if isinstance(case.get("human_review"), dict) else {}
    return {
        "case_id": case.get("case_id", ""),
        "category": case.get("category", ""),
        "question": case.get("question", ""),
        "expected_should_abstain": bool(case.get("expected_should_abstain")),
        "retrieval": {
            "eligible": bool(retrieval.get("eligible")),
            "document_recall": retrieval.get("document_recall"),
            "chunk_recall": retrieval.get("chunk_recall"),
            "hit_all": retrieval.get("hit_all"),
            "filters_respected": retrieval.get("filters_respected"),
        },
        "generation": generation_summary,
        "human_review": {"status": review.get("status", "pending")},
    }


def get_report(report_id: str) -> dict[str, Any] | None:
    report = _read_report(_report_path(report_id))
    if report is None:
        return None
    return {
        **_summary(report_id, report),
        "per_category": report["summary"].get("per_category", {}),
        "retrieval_comparison": {
            strategy: {
                key: result["summary"].get(key)
                for key in ("mean_document_recall", "mean_chunk_recall", "retrieval_p95_ms", "filter_violations")
            }
            for strategy, result in (report.get("retrieval_comparison") or {}).items()
        },
        "cases": [_case_summary(case) for case in report.get("cases", []) if isinstance(case, dict)],
    }
