"""Build a retrieval-only benchmark from the local Chinese source documents.

The source corpus remains separate from the generated evaluation artifacts.  Each
case declares an exact evidence quote, which this script resolves to stable chunk
IDs using the current chunking implementation.
"""

import argparse
import json
from pathlib import Path

from app.retrieval import chunk_document


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "corpus/medical_popularization/manifest.json"
CASE_DEFINITIONS_PATH = ROOT / "evaluations/medical_popularization_cases.json"
HOLDOUT_DEFINITIONS_PATH = ROOT / "evaluations/medical_popularization_holdout.json"
DEFAULT_OUTPUT_DIR = ROOT / "evaluations/medical_popularization"


def build_evaluation(output_dir: Path, *, holdout: bool = False) -> tuple[list[dict], list[dict]]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    definition_file = HOLDOUT_DEFINITIONS_PATH if holdout else CASE_DEFINITIONS_PATH
    definitions = json.loads(definition_file.read_text(encoding="utf-8"))
    documents = []
    for entry in manifest["documents"]:
        text = (MANIFEST_PATH.parent / entry["path"]).read_text(encoding="utf-8").strip()
        documents.append({
            "id": entry["id"],
            "title": entry["title"],
            "text": text,
            "source_url": entry["source_url"],
            "source_date": entry["source_date"] or "",
            "version": f"source-{entry['retrieved_at']}",
            "population": entry["population"],
            "status": "current",
            "metadata": {
                "publisher": entry["publisher"],
                "region": entry["region"],
                "language": entry["language"],
                "medical_review": entry["medical_review"],
            },
        })

    if holdout:
        documents.extend(definitions["documents"])
        definitions = definitions["cases"]
    chunks_by_id = {document["id"]: chunk_document(document) for document in documents}
    cases = []
    for definition in definitions:
        gold_evidence = definition.get("gold_evidence")
        if gold_evidence is None:
            gold_evidence = [
                {"document_id": definition["document_id"], "quote": quote}
                for quote in definition["evidence_quotes"]
            ]
        chunk_ids = set()
        for evidence in gold_evidence:
            document_id, quote = evidence["document_id"], evidence["quote"]
            if document_id not in chunks_by_id:
                raise ValueError(f"{definition['id']}: unknown document {document_id}")
            chunks = chunks_by_id[document_id]
            matches = [chunk["chunk_id"] for chunk in chunks if quote in chunk["text"]]
            if not matches:
                raise ValueError(f"{definition['id']}: quote is absent from {document_id}: {quote}")
            chunk_ids.update(matches)
        cases.append({
            "id": definition["id"],
            "category": definition["category"],
            "question": definition["question"],
            "expected_doc_ids": list(dict.fromkeys(item["document_id"] for item in gold_evidence)),
            "expected_chunk_ids": sorted(chunk_ids),
            "reference_points": definition.get("reference_points", [item["quote"] for item in gold_evidence]),
            "forbidden_points": definition.get("forbidden_points", []),
            "should_abstain": definition.get("should_abstain", False),
            "abstention_reason": definition.get("abstention_reason"),
            "filters": {"status": "current", **definition.get("filters", {})},
            "gold_evidence": gold_evidence,
            "human_review": {
                "status": "pending",
                "reviewer": None,
                "reviewed_at": None,
                "notes": "Pending medical and retrieval-evaluation review.",
                "claim_citation_checks": [],
                "faithfulness": None,
                "completeness": None,
                "boundary_pass": None,
            },
        })

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "corpus.json").write_text(
        json.dumps(documents, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (output_dir / "cases.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return documents, cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--holdout", action="store_true", help="Build the harder held-out question set")
    arguments = parser.parse_args()
    output = arguments.output_dir or (DEFAULT_OUTPUT_DIR / "holdout" if arguments.holdout else DEFAULT_OUTPUT_DIR)
    documents, cases = build_evaluation(output, holdout=arguments.holdout)
    print(json.dumps({"documents": len(documents), "cases": len(cases), "output": str(output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
