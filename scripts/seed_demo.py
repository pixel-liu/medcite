"""Merge the local demonstration corpus into the local document store.

Run from the project root: python -m scripts.seed_demo
This imports local fixture text only; it never downloads linked source pages.
"""

import argparse
import json
from pathlib import Path

from app.retrieval import DocumentStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def seed_demo(
    corpus_path: str | Path = PROJECT_ROOT / "evaluations/corpus.json",
    store_path: str | Path = PROJECT_ROOT / "data/documents.db",
) -> dict[str, int]:
    corpus = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
    if not isinstance(corpus, list) or not all(isinstance(item, dict) for item in corpus):
        raise ValueError("演示语料必须是文档对象数组")
    documents = []
    seen_ids = set()
    for item in corpus:
        document_id = item.get("id") or item.get("doc_id")
        if not isinstance(document_id, str) or not document_id.strip() or document_id in seen_ids:
            raise ValueError("演示语料中的文档 ID 必须非空且唯一")
        if not all(isinstance(item.get(key), str) and item[key].strip() for key in ("title", "text")):
            raise ValueError(f"文档 {document_id} 缺少标题或正文")
        metadata = item.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError(f"文档 {document_id} 的 metadata 必须是对象")
        status = item.get("status") or metadata.get("status", "current")
        if status not in {"current", "archived"}:
            raise ValueError(f"文档 {document_id} 的状态无效")
        documents.append({
            "id": document_id,
            "title": item["title"],
            "text": item["text"],
            "source_url": item.get("source_url") or "",
            "source_date": item.get("source_date") or "",
            "version": item.get("version") or "",
            "population": item.get("population") or "general",
            "status": status,
            "metadata": metadata,
        })
        seen_ids.add(document_id)
    store = DocumentStore(store_path)
    for document in documents:
        store.upsert(document)
    return {
        "imported": len(documents),
        "archived": sum(document["status"] == "archived" for document in documents),
        "total": len(store.list_documents()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="将本地演示语料合并到文档库；相同 ID 替换，其他文档保留。")
    parser.add_argument("--corpus", type=Path, default=PROJECT_ROOT / "evaluations/corpus.json")
    parser.add_argument("--store", type=Path, default=PROJECT_ROOT / "data/documents.db")
    arguments = parser.parse_args()
    result = seed_demo(arguments.corpus, arguments.store)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
