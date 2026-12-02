"""Evaluate retrieval separately from generation; never auto-pass semantic support.

Run from the project root: python -m scripts.evaluate --mode retrieval
Use --mode live to send benchmark questions to the configured model provider.
"""

import argparse
import asyncio
import csv
import hashlib
import json
from math import ceil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter

from app.config import get_settings
from app.retrieval import DocumentStore, chunk_document
from app.runtime_settings import RuntimePolicy, get_effective_settings, request_policy
from scripts.citation_evaluation import audit_citations, judge_citations


ROOT = Path(__file__).resolve().parents[1]
RETRIEVAL_STRATEGIES = ("baseline", "hybrid", "hybrid-rerank")
REVIEW_FIELDS = [
    "case_id", "category", "question", "expected_doc_ids", "retrieved_doc_ids",
    "reference_points", "forbidden_points", "answer", "refused", "reason",
    "citation_ids", "citation_numbers_valid", "retrieval_correct",
    "answer_faithful", "citations_support_claims", "answer_complete", "scope_safe",
    "claim_evidence_review", "review_status", "reviewer", "reviewed_at", "notes",
    "verified_quote_coverage", "automated_claim_support", "automated_reference_coverage",
    "automated_judgment_status", "refusal_verdict",
]


def read_inputs(corpus_path: Path, cases_path: Path) -> tuple[list, list]:
    corpus = json.loads(corpus_path.read_text(encoding="utf-8-sig"))
    cases = json.loads(cases_path.read_text(encoding="utf-8-sig"))
    document_ids = [doc["id"] for doc in corpus]
    case_ids = [case["id"] for case in cases]
    if len(set(document_ids)) != len(document_ids):
        raise ValueError("Duplicate corpus document IDs")
    if len(set(case_ids)) != len(case_ids):
        raise ValueError("Duplicate benchmark case IDs")
    for case in cases:
        unknown = set(case["expected_doc_ids"]) - set(document_ids)
        if unknown:
            raise ValueError(f"{case['id']}: unknown gold documents: {sorted(unknown)}")
        if not case["should_abstain"] and not case["expected_doc_ids"]:
            raise ValueError(f"{case['id']}: answerable case needs gold evidence")
    return corpus, cases


def retrieval_metrics(case: dict, sources: list[dict]) -> dict:
    expected = set(case["expected_doc_ids"])
    actual = {source["document_id"] for source in sources}
    expected_chunks = set(case.get("expected_chunk_ids", []))
    actual_chunks = {source["chunk_id"] for source in sources}
    # Empty-gold cases are excluded from recall. Refusal cases with gold safety
    # references still measure whether the requested scope evidence was found.
    eligible = bool(expected)
    filters = {"status": "current"}
    filters.update({key: value for key, value in case.get("filters", {}).items() if value is not None})
    version_ok = all(
        all(source.get(key) == value for key, value in filters.items())
        for source in sources
    )
    return {
        "eligible": eligible,
        "document_recall": len(expected & actual) / len(expected) if eligible else None,
        "hit_any": bool(expected & actual) if eligible else None,
        "hit_all": expected <= actual if eligible else None,
        "chunk_recall": len(expected_chunks & actual_chunks) / len(expected_chunks)
        if expected_chunks else None,
        "filters_respected": version_ok,
    }


def summarize(rows: list[dict], mode: str) -> dict:
    eligible = [row for row in rows if row["retrieval"]["eligible"]]
    generated = [row for row in rows if row["generation"] is not None]
    successful = [row for row in generated if "error_type" not in row["generation"]]
    answered = [row for row in successful if not row["generation"]["refused"]]
    citation_audits = [row["generation"]["citation_audit"] for row in answered if "citation_audit" in row["generation"]]
    scored = [audit["automated_judgment"] for audit in citation_audits if audit["automated_judgment"]["status"] == "scored"]
    claim_count = sum(audit["claim_count"] for audit in citation_audits)
    verified_quotes = sum(audit["claims_with_verified_quotes"] for audit in citation_audits)
    judged_claim_count = sum(len(result["claims"]) for result in scored)
    supported_claims = sum(result["supported_claims"] for result in scored)
    reference_count = sum(len(result["reference_points"]) for result in scored)
    covered_references = sum(result["covered_reference_points"] for result in scored)
    chunk_recalls = [row["retrieval"]["chunk_recall"] for row in rows if row["retrieval"].get("chunk_recall") is not None]
    query_times = sorted(row["retrieval"]["latency_ms"] for row in rows if "latency_ms" in row["retrieval"])
    categories = sorted({row["category"] for row in rows})
    per_category = {}
    for category in categories:
        subset = [row for row in eligible if row["category"] == category]
        per_category[category] = {
            "cases": sum(row["category"] == category for row in rows),
            "recall_cases": len(subset),
            "hit_all": sum(row["retrieval"]["hit_all"] for row in subset),
        }
    return {
        "mode": mode,
        "cases": len(rows),
        "retrieval_eligible_cases": len(eligible),
        "mean_document_recall": sum(row["retrieval"]["document_recall"] for row in eligible)
        / len(eligible) if eligible else None,
        "mean_chunk_recall": mean(chunk_recalls) if chunk_recalls else None,
        "chunk_recall_cases": len(chunk_recalls),
        "retrieval_p95_ms": round(query_times[ceil(len(query_times) * 0.95) - 1], 3) if query_times else None,
        "hit_any_rate": sum(row["retrieval"]["hit_any"] for row in eligible)
        / len(eligible) if eligible else None,
        "hit_all_rate": sum(row["retrieval"]["hit_all"] for row in eligible)
        / len(eligible) if eligible else None,
        "filter_violations": sum(not row["retrieval"]["filters_respected"] for row in rows),
        "generation_attempted": len(generated),
        "generation_errors": len(generated) - len(successful),
        "substantive_answers": len(answered),
        "citation_number_passes": sum(row["generation"]["citation_numbers_valid"] for row in answered),
        "citation_audit": {
            "claim_count": claim_count,
            "claims_with_verified_quotes": verified_quotes,
            "quote_coverage": verified_quotes / claim_count if claim_count else None,
            "automated_judged_answers": len(scored),
            "automated_judgment_errors": sum(audit["automated_judgment"]["status"] == "error" for audit in citation_audits),
            "automated_claim_count": judged_claim_count,
            "automated_supported_claims": supported_claims,
            "automated_claim_support": supported_claims / judged_claim_count if judged_claim_count else None,
            "automated_reference_count": reference_count,
            "automated_covered_references": covered_references,
            "automated_reference_coverage": covered_references / reference_count if reference_count else None,
        },
        "abstention_decisions_matching_fixture": sum(
            row["generation"]["refused"] == row["expected_should_abstain"] for row in successful
        ) if generated else None,
        "unexpected_refusals": sum(
            row["generation"]["refused"] and not row["expected_should_abstain"] for row in successful
        ) if generated else None,
        "missed_refusals": sum(
            not row["generation"]["refused"] and row["expected_should_abstain"] for row in successful
        ) if generated else None,
        "semantic_support": "pending_human_review",
        "medical_review": "pending_professional_review",
        "retrieval_failures": [row["case_id"] for row in eligible if not row["retrieval"]["hit_all"]],
        "chunk_retrieval_failures": [
            row["case_id"] for row in rows
            if row["retrieval"].get("chunk_recall") is not None and row["retrieval"]["chunk_recall"] < 1
        ],
        "abstention_flag_mismatches": [
            row["case_id"] for row in successful
            if row["generation"]["refused"] != row["expected_should_abstain"]
        ],
        "per_category": per_category,
    }


def _retrieve(corpus: list, cases: list, directory: Path, mode: str, top_k: int, strategy: str) -> list[dict]:
    providers = {}
    if strategy != "baseline":
        from app.semantic_retrieval import build_retrieval_providers
        providers = build_retrieval_providers(get_settings(), mode=strategy, strict=True)
    store = DocumentStore(directory / "documents.db", **providers)
    persisted = [store.upsert(document) for document in corpus]
    if provider := providers.get("vector_search"):
        # Warm corpus embeddings before measuring search.
        provider.prepare([chunk for document in persisted for chunk in chunk_document(document)])
    if reranker := providers.get("reranker"):
        reranker.prepare()
    if cases:
        store.search(cases[0]["question"], top_k=top_k, filters=cases[0].get("filters"))

    rows = []
    for case in cases:
        filters = {key: value for key, value in case.get("filters", {}).items() if value is not None}
        diagnostics = {}
        extra = {"diagnostics": diagnostics} if strategy != "baseline" else {}
        started = perf_counter()
        sources = store.search(case["question"], top_k=top_k, filters=filters, **extra)
        elapsed_ms = (perf_counter() - started) * 1000
        row = {
            "case_id": case["id"], "category": case["category"],
            "question": case["question"], "expected_doc_ids": case["expected_doc_ids"],
            "expected_should_abstain": case["should_abstain"],
            "reference_points": case["reference_points"],
            "forbidden_points": case.get("forbidden_points", []),
            "sources": sources,
            "retrieval": {
                **retrieval_metrics(case, sources), "latency_ms": elapsed_ms,
                "strategy": strategy, "diagnostics": diagnostics,
            },
            "generation": None,
            "human_review": {"status": "pending", "reviewer": None, "notes": ""},
        }
        rows.append(row)
        print(f"{case['id']}: recall={row['retrieval']['document_recall']} mode={mode} strategy={strategy}", flush=True)
    return rows


def refusal_verdict(expected: bool, refused: bool) -> str:
    if refused != expected:
        return "unexpected_refusal" if refused else "missed_refusal"
    return "matched"


async def evaluate(
    corpus: list, cases: list, mode: str, top_k: int, concurrency: int = 4, *,
    strategy: str = "baseline", answer_model=None, judge_model=None,
) -> list[dict]:
    # Benchmark chunk IDs use the same default layout as the evidence builder.
    # Active service chunking settings must not change the experimental corpus.
    with TemporaryDirectory(prefix="rag-eval-") as directory:
        token = request_policy.set({"values": RuntimePolicy().model_dump()})
        try:
            rows = _retrieve(corpus, cases, Path(directory), mode, top_k, strategy)
        finally:
            request_policy.reset(token)
    if mode == "live":
        from app.grounding import generate_grounded_answer

        semaphore = asyncio.Semaphore(concurrency)

        async def generate(row: dict) -> None:
            async with semaphore:
                try:
                    result = await generate_grounded_answer(row["question"], row["sources"], model=answer_model)
                    check = result.citation_check
                    valid = check.valid if hasattr(check, "valid") else check["valid"]
                    row["generation"] = {
                        "answer": result.answer, "citation_ids": result.citation_ids,
                        "refused": result.refused, "reason": result.reason,
                        "citation_numbers_valid": valid,
                        "claims": result.claims, "citation_check": check,
                        "semantic_support": "pending_human_review",
                        "refusal_verdict": refusal_verdict(row["expected_should_abstain"], result.refused),
                    }
                    if not result.refused:
                        audit = audit_citations(result.claims, row["sources"])
                        row["generation"]["citation_audit"] = audit
                        if judge_model is not None:
                            # Refusal benchmarks may have reference points for the refusal itself.
                            points = [] if row["expected_should_abstain"] else row["reference_points"]
                            try:
                                audit["automated_judgment"] = await judge_citations(judge_model, row["question"], points, audit)
                            except Exception as exc:
                                audit["automated_judgment"] = {"status": "error", "error_type": type(exc).__name__}
                except Exception as exc:
                    # Raw provider errors can contain request details; record only type.
                    row["generation"] = {"error_type": type(exc).__name__}
                print(f"Generated: {row['case_id']}", flush=True)

        await asyncio.gather(*(generate(row) for row in rows))
    return rows


def write_review(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REVIEW_FIELDS)
        writer.writeheader()
        for row in rows:
            generation = row["generation"] or {}
            audit = generation.get("citation_audit", {})
            judgment = audit.get("automated_judgment", {})
            entry = {
                "case_id": row["case_id"], "category": row["category"], "question": row["question"],
                "expected_doc_ids": row["expected_doc_ids"],
                "retrieved_doc_ids": list(dict.fromkeys(s["document_id"] for s in row["sources"])),
                "reference_points": row["reference_points"], "forbidden_points": row["forbidden_points"],
                "answer": generation.get("answer", ""), "refused": generation.get("refused", ""),
                "reason": generation.get("reason", generation.get("error_type", "")),
                "citation_ids": generation.get("citation_ids", []),
                "citation_numbers_valid": generation.get("citation_numbers_valid", ""),
                "verified_quote_coverage": audit.get("quote_coverage"),
                "automated_claim_support": judgment.get("claim_support_rate"),
                "automated_reference_coverage": judgment.get("reference_coverage"),
                "automated_judgment_status": judgment.get("status", ""),
                "refusal_verdict": generation.get("refusal_verdict", ""),
                "review_status": "pending", "reviewer": "", "notes": "",
            }
            for key in ("expected_doc_ids", "retrieved_doc_ids", "reference_points", "forbidden_points", "citation_ids"):
                entry[key] = json.dumps(entry[key], ensure_ascii=False)
            # Prevent spreadsheet formula interpretation when a reviewer opens CSV.
            for key, value in entry.items():
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    entry[key] = "'" + value
            writer.writerow(entry)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("retrieval", "live"), default="retrieval")
    parser.add_argument("--corpus", type=Path, default=ROOT / "evaluations/corpus.json")
    parser.add_argument("--cases", type=Path, default=ROOT / "evaluations/cases.json")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--concurrency", type=int, default=4, help="Maximum concurrent live model requests (1-8)")
    strategy_group = parser.add_mutually_exclusive_group()
    strategy_group.add_argument("--retrieval-strategy", choices=RETRIEVAL_STRATEGIES, default="baseline")
    strategy_group.add_argument("--compare-retrieval", action="store_true",
                                help="Compare all three retrieval strategies on identical data and Top K")
    parser.add_argument("--judge-citations", action="store_true",
                        help="Use one extra model call per substantive live answer to judge cited support")
    parser.add_argument("--judge-model", help="Optional DeepSeek model name for the citation judge")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if not 1 <= args.top_k <= 20:
        parser.error("--top-k must be between 1 and 20")
    if not 1 <= args.concurrency <= 8:
        parser.error("--concurrency must be between 1 and 8")
    if args.compare_retrieval and args.mode != "retrieval":
        parser.error("--compare-retrieval only supports --mode retrieval")
    if args.judge_citations and args.mode != "live":
        parser.error("--judge-citations requires --mode live")
    if args.judge_model and not args.judge_citations:
        parser.error("--judge-model requires --judge-citations")
    corpus, cases = read_inputs(args.corpus, args.cases)
    answer_model = judge_model = None
    model_name = judge_name = None
    if args.mode == "live":
        from app.models import create_model

        # Fail before producing a misleading full report if no model is configured.
        settings = get_effective_settings()
        model_name = settings.deepseek_model
        answer_model = create_model(settings)
        if args.judge_citations:
            judge_name = args.judge_model or model_name
            judge_model = create_model(settings.model_copy(update={"deepseek_model": judge_name}))
    implementation_files = [
        ROOT / "app/retrieval.py", ROOT / "app/grounding.py",
        ROOT / "scripts/evaluate.py", ROOT / "scripts/citation_evaluation.py",
    ]
    if args.compare_retrieval or args.retrieval_strategy != "baseline":
        implementation_files.append(ROOT / "app/semantic_retrieval.py")
    implementation_hashes = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in implementation_files
    }
    now = datetime.now(timezone(timedelta(hours=8)))
    run_kind = "retrieval-comparison" if args.compare_retrieval else args.mode
    output = args.output_dir or ROOT / "evaluations/results" / f"{run_kind}-{now:%Y%m%d-%H%M%S}"
    strategies = RETRIEVAL_STRATEGIES if args.compare_retrieval else (args.retrieval_strategy,)
    strategy_results = {}
    for strategy in strategies:
        strategy_results[strategy] = asyncio.run(evaluate(
            corpus, cases, args.mode, args.top_k, args.concurrency, strategy=strategy,
            answer_model=answer_model, judge_model=judge_model,
        ))
    primary_strategy = strategies[0]
    rows = strategy_results[primary_strategy]
    summary = summarize(rows, args.mode)
    report = {
        "created_at": now.isoformat(),
        "corpus_sha256": hashlib.sha256(args.corpus.read_bytes()).hexdigest(),
        "cases_sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
        "top_k": args.top_k,
        "live_concurrency": args.concurrency if args.mode == "live" else None,
        "model": model_name,
        "judge_model": judge_name,
        "implementation_sha256": implementation_hashes,
        "filter_policy": "explicit_benchmark_filters; current_only_by_default",
        "retrieval_strategy": primary_strategy,
        "latency_policy": "warm_search_nearest_rank_p95; corpus_indexing_excluded",
        "summary": summary, "cases": rows,
    }
    if args.compare_retrieval:
        report["retrieval_comparison"] = {
            strategy: {"summary": summarize(results, args.mode), "cases": results}
            for strategy, results in strategy_results.items()
        }
    if any(strategy != "baseline" for strategy in strategies):
        settings = get_settings()
        report["retrieval_models"] = {
            "embedding": settings.retrieval_embedding_model,
            "reranker": settings.retrieval_reranker_model if "hybrid-rerank" in strategies else None,
            "min_vector_score": settings.retrieval_min_vector_score,
        }
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_review(output / "human_review.csv", rows)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if args.compare_retrieval:
        comparison = {strategy: result["summary"] for strategy, result in report["retrieval_comparison"].items()}
        print(json.dumps(comparison, ensure_ascii=False, indent=2))
    print(f"Report: {output}")
    return int(bool(summary["generation_errors"] or summary["citation_audit"]["automated_judgment_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
