"""SQLite-backed documents with structural chunks and hybrid local retrieval.

SQLite FTS5 and a Chinese/English lexical scorer are fused with reciprocal-rank
fusion (RRF). Deployments can add local vector candidates and candidate reranking.
"""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator
from uuid import uuid4

from app.security import current_workspace_id
from app.runtime_settings import get_runtime_policy, index_policy_hash


logger = logging.getLogger(__name__)
REVIEW_METADATA_KEYS = {"medical_review", "medical_reviewer", "medical_reviewed_at"}
PDF_METADATA_KEY = "_pdf"
REVIEW_CONTENT_FIELDS = ("title", "text", "source_url", "source_date", "version", "population")


class DocumentRevisionConflict(ValueError):
    """The document changed after the reviewer loaded it."""


def document_revision(document: dict) -> str:
    metadata = {
        key: value for key, value in document.get("metadata", {}).items()
        if key not in REVIEW_METADATA_KEYS and key != "status"
    }
    content = {key: document.get(key, "") for key in REVIEW_CONTENT_FIELDS}
    content["metadata"] = metadata
    return sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _terms(text: str) -> Counter:
    text = text.casefold()
    terms = re.findall(r"[a-z0-9]+", text)
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        terms.extend(run[index:index + 2] for index in range(len(run) - 1))
        # Characters retain some recall for short colloquial questions.
        terms.extend(run)
    return Counter(terms)


def _text_windows(text: str, start: int, size: int, overlap: int) -> list[tuple[str, int]]:
    """Split an oversized structural block, preserving the legacy overlap rule."""
    return [
        (text[offset:offset + size], start + offset)
        for offset in range(0, len(text), size - overlap)
        if text[offset:offset + size]
    ]


def _structural_blocks(text: str) -> list[tuple[str, int, str]]:
    """Return paragraph/table/list blocks with their approximate section and offset."""
    blocks: list[tuple[str, int, str]] = []
    section = ""
    cursor = 0
    for raw_block in re.split(r"(?:\r?\n){2,}", text):
        offset = text.find(raw_block, cursor)
        if offset < 0:
            offset = cursor
        cursor = offset + len(raw_block)
        block = raw_block.strip()
        if not block:
            continue
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        heading = lines[0]
        if re.match(r"^(?:#{1,6}\s+|[一二三四五六七八九十]+[、.．]|\d+[、.．])", heading):
            section = re.sub(r"^(?:#{1,6}\s+|[一二三四五六七八九十]+[、.．]|\d+[、.．])", "", heading).strip()
        # Keep table/list lines together; joining avoids splitting rows merely due to markup.
        blocks.append(("\n".join(lines), offset, section))
    return blocks or [(text, 0, "")]


def chunk_document(document: dict, size: int = 600, overlap: int = 100) -> list[dict]:
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("切片大小和重叠范围无效")
    text = document["text"].strip()
    pdf = document.get("metadata", {}).get(PDF_METADATA_KEY)
    ranges = pdf["pages"] if pdf else [(None, 0, len(text))]
    chunks = []
    for page, start, end in ranges:
        chunks.extend(_chunk_page(document, text[start:end], start, page, size, overlap, len(chunks)))
    return chunks


def _chunk_page(document, text, offset, page, size, overlap, first_ordinal):
    prepared: list[tuple[str, int, str]] = []
    pending = ""
    pending_start = 0
    pending_section = ""
    for block, start, section in _structural_blocks(text):
        if len(block) > size:
            if pending:
                prepared.append((pending, pending_start, pending_section))
                pending = ""
            prepared.extend((excerpt, offset, section) for excerpt, offset in _text_windows(block, start, size, overlap))
            continue
        separator = "\n\n" if pending else ""
        if pending and len(pending) + len(separator) + len(block) > size:
            prepared.append((pending, pending_start, pending_section))
            pending = block
            pending_start = start
            pending_section = section
        else:
            if not pending:
                pending_start = start
                pending_section = section
            pending += separator + block
    if pending:
        prepared.append((pending, pending_start, pending_section))

    chunks = []
    source_metadata = dict(document.get("metadata", {}))
    pdf = source_metadata.pop(PDF_METADATA_KEY, None)
    for ordinal, (excerpt, start, section) in enumerate(prepared, first_ordinal):
        start += offset
        fingerprint = sha256(f"{start}:{excerpt}".encode("utf-8")).hexdigest()[:16]
        metadata = {
            **source_metadata,
            "chunk": {"ordinal": ordinal, "start_offset": start, "section": section},
        }
        if pdf:
            metadata["pdf"] = {"asset": pdf["asset"], "page": page}
        chunks.append({
            "chunk_id": f"{document['id']}:{fingerprint}",
            "document_id": document["id"],
            "title": document["title"],
            "text": excerpt,
            "source_url": document.get("source_url", ""),
            "source": document.get("source_url", ""),
            "source_date": document.get("source_date", ""),
            "version": document.get("version", ""),
            "population": document.get("population", "general"),
            "audience": document.get("population", "general"),
            "status": document.get("status", "current"),
            "medical_review": document.get("medical_review", "pending"),
            "metadata": metadata,
        })
    return chunks


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DocumentStore:
    """Transactional SQLite store for documents, chunks, and ingestion jobs.

    Passing the old ``documents.json`` path is supported: the database is created
    beside it as ``documents.db`` and a non-empty JSON snapshot is imported once.
    The legacy file is intentionally preserved for rollback.
    """

    def __init__(
        self,
        path: str | Path = "data/documents.db",
        *,
        vector_search: Callable[[str, list[dict], int], dict[str, float]] | None = None,
        reranker: Callable[[str, list[dict]], dict[str, float]] | None = None,
        strict_retrieval: bool = False,
    ):
        requested = Path(path)
        if requested.suffix.casefold() == ".json":
            self.legacy_path = requested
            self.path = requested.with_suffix(".db")
        else:
            self.path = requested
            self.legacy_path = requested.with_name("documents.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._vector_search = vector_search
        self._reranker = reranker
        self._strict_retrieval = strict_retrieval
        self._fts_available = False
        self._initialize()
        self._migrate_legacy_json()

    def set_vector_search(
        self, provider: Callable[[str, list[dict], int], dict[str, float]] | None,
    ) -> None:
        """Install an optional ``chunk_id -> similarity`` candidate provider."""
        self._vector_search = provider

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    source_date TEXT NOT NULL DEFAULT '',
                    version TEXT NOT NULL DEFAULT '',
                    population TEXT NOT NULL DEFAULT 'general',
                    status TEXT NOT NULL DEFAULT 'current'
                        CHECK (status IN ('current', 'archived')),
                    medical_review TEXT NOT NULL DEFAULT 'pending'
                        CHECK (medical_review IN ('pending', 'approved', 'rejected', 'not_applicable')),
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    document_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    source_date TEXT NOT NULL DEFAULT '',
                    version TEXT NOT NULL DEFAULT '',
                    population TEXT NOT NULL DEFAULT 'general',
                    status TEXT NOT NULL DEFAULT 'current',
                    medical_review TEXT NOT NULL DEFAULT 'pending',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS document_pdfs (
                    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
                    asset TEXT NOT NULL,
                    content BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_document ON chunks(document_id);
                CREATE INDEX IF NOT EXISTS idx_chunks_filters
                    ON chunks(status, population, version, document_id);
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ingestion_jobs (
                    job_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    filename TEXT NOT NULL,
                    document_id TEXT,
                    status TEXT NOT NULL
                        CHECK (status IN ('queued', 'processing', 'completed', 'failed')),
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT,
                    chunk_count INTEGER,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_status
                    ON ingestion_jobs(status, created_at);
                CREATE TABLE IF NOT EXISTS document_review_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    document_id TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('approved', 'rejected')),
                    reviewer TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_document_review_events_document
                    ON document_review_events(workspace_id, document_id, sequence);
            """)
            self._ensure_workspace_columns(connection)
            job_columns = {row["name"] for row in connection.execute("PRAGMA table_info(ingestion_jobs)")}
            for name in ("actor_id", "parent_job_id"):
                if name not in job_columns:
                    connection.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN {name} TEXT")
            from app.jobs import initialize_jobs
            initialize_jobs(connection)
            self._ensure_review_revisions(connection)
            self._fts_available = self._create_fts(connection)
            if self._fts_available:
                self._backfill_fts(connection)
            connection.commit()
        self._migrate_chunk_layout()

    @staticmethod
    def _ensure_review_revisions(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(document_review_events)")}
        if "document_revision" in columns:
            return
        connection.execute("SAVEPOINT review_revisions")
        try:
            connection.execute("ALTER TABLE document_review_events ADD COLUMN document_revision TEXT NOT NULL DEFAULT ''")
            # Older approvals were not bound to the content that was reviewed.
            # Keep their history, but require a fresh decision for the current content.
            for table in ("documents", "chunks"):
                for row in connection.execute(f"SELECT rowid AS record_id, metadata_json FROM {table}").fetchall():
                    metadata = json.loads(row["metadata_json"])
                    metadata = {key: value for key, value in metadata.items() if key not in REVIEW_METADATA_KEYS}
                    metadata["medical_review"] = "pending"
                    connection.execute(
                        f"UPDATE {table} SET medical_review = 'pending', metadata_json = ? WHERE rowid = ?",
                        (json.dumps(metadata, ensure_ascii=False), row["record_id"]),
                    )
            connection.execute("RELEASE SAVEPOINT review_revisions")
        except Exception:
            connection.execute("ROLLBACK TO SAVEPOINT review_revisions")
            connection.execute("RELEASE SAVEPOINT review_revisions")
            raise

    @staticmethod
    def _ensure_workspace_columns(connection: sqlite3.Connection) -> None:
        """Backfill the original single-workspace database without data loss."""
        for table in ("documents", "chunks", "ingestion_jobs"):
            columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "workspace_id" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
                )
        for table in ("documents", "chunks"):
            columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "medical_review" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN medical_review TEXT NOT NULL DEFAULT 'pending'"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_documents_workspace ON documents(workspace_id, sequence)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_workspace ON chunks(workspace_id, document_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_medical_review ON chunks(workspace_id, medical_review)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_workspace ON ingestion_jobs(workspace_id, created_at)"
        )

    @staticmethod
    def _create_fts(connection: sqlite3.Connection) -> bool:
        """Create a local full-text index when this SQLite build supports FTS5."""
        try:
            # Trigram helps substring-style Chinese matching; old SQLite builds
            # may not have it, in which case unicode61 is still useful for words.
            try:
                connection.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
                    USING fts5(chunk_id UNINDEXED, document_id UNINDEXED, title, text,
                               tokenize='trigram')
                """)
            except sqlite3.OperationalError:
                connection.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
                    USING fts5(chunk_id UNINDEXED, document_id UNINDEXED, title, text,
                               tokenize='unicode61')
                """)
            return True
        except sqlite3.OperationalError:
            return False

    @staticmethod
    def _fts_available_for(connection: sqlite3.Connection) -> bool:
        return bool(connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'"
        ).fetchone())

    def _backfill_fts(self, connection: sqlite3.Connection) -> None:
        if not self._fts_available_for(connection):
            return
        marker = connection.execute(
            "SELECT value FROM schema_meta WHERE key = 'chunks_fts_v1'"
        ).fetchone()
        indexed = connection.execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
        chunk_count = connection.execute("SELECT count(*) FROM chunks").fetchone()[0]
        if marker and indexed == chunk_count:
            return
        connection.execute("DELETE FROM chunks_fts")
        connection.execute("""
            INSERT INTO chunks_fts (chunk_id, document_id, title, text)
            SELECT chunk_id, document_id, title, text FROM chunks
        """)
        connection.execute("""
            INSERT INTO schema_meta (key, value) VALUES ('chunks_fts_v1', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (_utc_now(),))

    def _migrate_chunk_layout(self) -> None:
        """Rebuild pre-P1 chunks once so old databases receive structural metadata."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                migrated = connection.execute(
                    "SELECT 1 FROM schema_meta WHERE key = 'chunk_layout_v2'"
                ).fetchone()
                if migrated:
                    connection.commit()
                    return
                rows = connection.execute("SELECT * FROM documents ORDER BY sequence").fetchall()
                if self._fts_available_for(connection):
                    connection.execute("DELETE FROM chunks_fts")
                connection.execute("DELETE FROM chunks")
                for row in rows:
                    self._insert_chunks(connection, self._document_from_row(row), row["workspace_id"])
                connection.execute(
                    "INSERT INTO schema_meta (key, value) VALUES ('chunk_layout_v2', ?)",
                    (_utc_now(),),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def _migrate_legacy_json(self) -> None:
        if not self.legacy_path.is_file() or self.legacy_path.resolve() == self.path.resolve():
            return
        with self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM schema_meta WHERE key = 'legacy_json_imported'"
            ).fetchone():
                return
        data = json.loads(self.legacy_path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ValueError("文档存储格式错误：需要文档数组")
        normalized = [self._normalize(document) for document in data]
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # A second process may have migrated while this one read JSON.
                migrated = connection.execute(
                    "SELECT 1 FROM schema_meta WHERE key = 'legacy_json_imported'"
                ).fetchone()
                if not migrated:
                    if not connection.execute("SELECT 1 FROM documents LIMIT 1").fetchone():
                        for document in normalized:
                            self._insert_document(connection, document, "default")
                    connection.execute(
                        "INSERT INTO schema_meta (key, value) VALUES ('legacy_json_imported', ?)",
                        (_utc_now(),),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _normalize(document: dict) -> dict:
        document = dict(document)
        document_id = document.get("id") or document.get("document_id") or uuid4().hex
        if not isinstance(document_id, str) or not document_id.strip():
            raise ValueError("文档 ID 不能为空")
        if not isinstance(document.get("text"), str) or not document["text"].strip():
            raise ValueError("文档内容不能为空")
        if not isinstance(document.get("title"), str) or not document["title"].strip():
            raise ValueError("文档标题不能为空")
        metadata = document.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("文档 metadata 必须是对象")
        metadata = {key: value for key, value in metadata.items()
                    if key not in REVIEW_METADATA_KEYS and key not in {PDF_METADATA_KEY, "pdf", "chunk"}}
        metadata["medical_review"] = "pending"
        normalized = {
            "id": document_id,
            "title": document["title"].strip(),
            "text": document["text"].strip(),
            "source_url": document.get("source_url") or document.get("source", ""),
            "source_date": document.get("source_date", ""),
            "version": document.get("version", ""),
            "population": document.get("population") or document.get("audience") or "general",
            "status": document.get("status") or metadata.get("status", "current"),
            "medical_review": "pending",
            "metadata": metadata,
        }
        if normalized["status"] not in {"current", "archived"}:
            raise ValueError("文档状态只能为 current 或 archived")
        return normalized

    @staticmethod
    def _delete_document(connection: sqlite3.Connection, document_id: str, workspace_id: str) -> bool:
        connection.execute("DELETE FROM index_manifests WHERE workspace_id=? AND document_id=?", (workspace_id,document_id))
        if DocumentStore._fts_available_for(connection):
            connection.execute("""
                DELETE FROM chunks_fts WHERE chunk_id IN (
                    SELECT chunk_id FROM chunks WHERE workspace_id = ? AND document_id = ?
                )
            """, (workspace_id, document_id))
        cursor = connection.execute(
            "DELETE FROM documents WHERE workspace_id = ? AND id = ?", (workspace_id, document_id)
        )
        return cursor.rowcount > 0

    @staticmethod
    def _insert_document(connection: sqlite3.Connection, document: dict, workspace_id: str, policy=None, original_pdf=None) -> None:
        now = _utc_now()
        DocumentStore._delete_document(connection, document["id"], workspace_id)
        cursor = connection.execute("""
            INSERT INTO documents (
                workspace_id, id, title, text, source_url, source_date, version, population,
                status, medical_review, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO NOTHING
        """, (
            workspace_id, document["id"], document["title"], document["text"], document["source_url"],
            document["source_date"], document["version"], document["population"],
            document["status"], document["medical_review"], json.dumps(document["metadata"], ensure_ascii=False), now, now,
        ))
        if cursor.rowcount == 0:
            raise ValueError("文档 ID 已占用，请使用其他 ID。")
        if original_pdf is not None:
            connection.execute("INSERT INTO document_pdfs VALUES (?,?,?)",
                               (document["id"], document["metadata"][PDF_METADATA_KEY]["asset"], original_pdf))
        DocumentStore._insert_chunks(connection, document, workspace_id, policy)

    @staticmethod
    def _insert_chunks(connection: sqlite3.Connection, document: dict, workspace_id: str, policy=None) -> None:
        policy = policy or get_runtime_policy()
        has_fts = DocumentStore._fts_available_for(connection)
        chunks = chunk_document(document, size=policy.chunk_size, overlap=policy.chunk_overlap)
        for ordinal, chunk in enumerate(chunks):
            connection.execute("""
                INSERT INTO chunks (
                    chunk_id, workspace_id, document_id, ordinal, title, text, source_url,
                    source_date, version, population, status, medical_review, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                chunk["chunk_id"], workspace_id, chunk["document_id"], ordinal, chunk["title"], chunk["text"],
                chunk["source_url"], chunk["source_date"], chunk["version"], chunk["population"],
                chunk["status"], chunk["medical_review"], json.dumps(chunk["metadata"], ensure_ascii=False),
            ))
            if has_fts:
                connection.execute("""
                    INSERT INTO chunks_fts (chunk_id, document_id, title, text)
                    VALUES (?, ?, ?, ?)
                """, (chunk["chunk_id"], chunk["document_id"], chunk["title"], chunk["text"]))
        connection.execute("INSERT OR REPLACE INTO index_manifests VALUES(?,?,?,?,?)",
                           (workspace_id,document["id"],index_policy_hash(policy),len(chunks),_utc_now()))

    def index_status(self):
        policy_hash = index_policy_hash(get_runtime_policy())
        with self._connection() as db:
            row = db.execute("""SELECT count(*) total,COALESCE(sum(CASE WHEN i.policy_hash=? THEN 0 ELSE 1 END),0) stale
                FROM documents d LEFT JOIN index_manifests i ON i.workspace_id=d.workspace_id AND i.document_id=d.id
                WHERE d.workspace_id=?""", (policy_hash,self._workspace())).fetchone()
        return {"documents":row["total"],"stale_documents":row["stale"],"needs_rebuild":bool(row["stale"]),"policy_hash":policy_hash}

    @staticmethod
    def _document_from_row(row: sqlite3.Row) -> dict:
        document = {
            "id": row["id"], "title": row["title"], "text": row["text"],
            "source_url": row["source_url"], "source_date": row["source_date"],
            "version": row["version"], "population": row["population"],
            "status": row["status"], "medical_review": row["medical_review"],
            "metadata": json.loads(row["metadata_json"]),
        }
        return {**document, "revision": document_revision(document)}

    @staticmethod
    def _workspace(workspace_id: str | None = None) -> str:
        return workspace_id or current_workspace_id()

    def list_documents(self, workspace_id: str | None = None) -> list[dict]:
        workspace_id = self._workspace(workspace_id)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM documents WHERE workspace_id = ? ORDER BY sequence", (workspace_id,)
            ).fetchall()
        return [self._document_from_row(row) for row in rows]

    def get_document(self, document_id, workspace_id=None):
        with self._connection() as db:
            row = db.execute("SELECT * FROM documents WHERE workspace_id=? AND id=?", (self._workspace(workspace_id),document_id)).fetchone()
        return self._document_from_row(row) if row else None

    def document_fragments(self, document_id):
        workspace = self._workspace()
        with self._connection() as db:
            db.execute("BEGIN")
            document = db.execute("SELECT * FROM documents WHERE workspace_id=? AND id=?", (workspace, document_id)).fetchone()
            if not document:
                return None
            rows = db.execute("SELECT * FROM chunks WHERE workspace_id=? AND document_id=? ORDER BY ordinal",
                              (workspace, document_id)).fetchall()
            return self._document_from_row(document), [self._chunk_from_row(row) for row in rows]

    def pdf_page_source(self, document_id, asset, page, chunk_id, *, approved_only):
        workspace = self._workspace()
        with self._connection() as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT d.status,d.medical_review,d.metadata_json,p.content
                FROM documents d JOIN document_pdfs p ON p.document_id=d.id
                WHERE d.workspace_id=? AND d.id=? AND p.asset=?""", (workspace, document_id, asset)).fetchone()
            if not row or (approved_only and (row["status"], row["medical_review"]) != ("current", "approved")):
                return None
            pdf = json.loads(row["metadata_json"]).get(PDF_METADATA_KEY)
            if not pdf or not 1 <= page <= pdf["page_count"]:
                return None
            fragment = db.execute("SELECT text,metadata_json FROM chunks WHERE workspace_id=? AND document_id=? AND chunk_id=?",
                                  (workspace, document_id, chunk_id)).fetchone() if chunk_id else None
            text = fragment["text"] if fragment and json.loads(fragment["metadata_json"]).get("pdf", {}).get("page") == page else ""
            return row["content"], text

    def upsert(self, document: dict, workspace_id: str | None = None) -> dict:
        workspace_id = self._workspace(workspace_id)
        normalized = self._normalize(document)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM documents WHERE workspace_id = ? AND id = ?",
                    (workspace_id, normalized["id"]),
                ).fetchone()
                original_pdf = None
                if row is not None:
                    previous = self._document_from_row(row)
                    pdf = previous["metadata"].get(PDF_METADATA_KEY)
                    if pdf and previous["text"] == normalized["text"]:
                        original = connection.execute("SELECT content FROM document_pdfs WHERE document_id=?", (normalized["id"],)).fetchone()
                        if original:
                            original_pdf = original["content"]
                            normalized["metadata"][PDF_METADATA_KEY] = pdf
                    if previous["revision"] == document_revision(normalized):
                        normalized["medical_review"] = previous["medical_review"]
                        for key in REVIEW_METADATA_KEYS:
                            if key in previous["metadata"]:
                                normalized["metadata"][key] = previous["metadata"][key]
                self._insert_document(connection, normalized, workspace_id, original_pdf=original_pdf)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {**normalized, "revision": document_revision(normalized)}

    def list_document_reviews(self, document_id: str, workspace_id: str | None = None) -> list[dict]:
        workspace_id = self._workspace(workspace_id)
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT status, reviewer, notes, reviewed_at, document_revision
                FROM document_review_events
                WHERE workspace_id = ? AND document_id = ?
                ORDER BY sequence""",
                (workspace_id, document_id),
            ).fetchall()
            current = connection.execute(
                "SELECT * FROM documents WHERE workspace_id = ? AND id = ?", (workspace_id, document_id),
            ).fetchone()
        revision = self._document_from_row(current)["revision"] if current is not None else None
        return [{**dict(row), "is_current": row["document_revision"] == revision} for row in rows]

    def review_document(
        self,
        document_id: str,
        status: str,
        reviewer: str,
        notes: str = "",
        workspace_id: str | None = None,
        *,
        expected_revision: str | None = None,
    ) -> dict:
        if status not in {"approved", "rejected"}:
            raise ValueError("医学审核状态只能为 approved 或 rejected")
        workspace_id = self._workspace(workspace_id)
        reviewed_at = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM documents WHERE workspace_id = ? AND id = ?",
                    (workspace_id, document_id),
                ).fetchone()
                if row is None:
                    raise KeyError(document_id)
                revision = self._document_from_row(row)["revision"]
                if expected_revision is not None and revision != expected_revision:
                    raise DocumentRevisionConflict("资料已更新，请重新加载并核对全文后再提交审核。")
                metadata = json.loads(row["metadata_json"])
                metadata.update({
                    "medical_review": status,
                    "medical_reviewer": reviewer,
                    "medical_reviewed_at": reviewed_at,
                })
                connection.execute(
                    """UPDATE documents
                    SET medical_review = ?, metadata_json = ?, updated_at = ?
                    WHERE workspace_id = ? AND id = ?""",
                    (status, json.dumps(metadata, ensure_ascii=False), reviewed_at, workspace_id, document_id),
                )
                chunk_rows = connection.execute(
                    "SELECT chunk_id, metadata_json FROM chunks WHERE workspace_id = ? AND document_id = ?",
                    (workspace_id, document_id),
                ).fetchall()
                for chunk_row in chunk_rows:
                    chunk_metadata = json.loads(chunk_row["metadata_json"])
                    chunk_metadata.update({
                        "medical_review": status,
                        "medical_reviewer": reviewer,
                        "medical_reviewed_at": reviewed_at,
                    })
                    connection.execute(
                        "UPDATE chunks SET medical_review = ?, metadata_json = ? WHERE chunk_id = ?",
                        (status, json.dumps(chunk_metadata, ensure_ascii=False), chunk_row["chunk_id"]),
                    )
                connection.execute(
                    """INSERT INTO document_review_events
                    (workspace_id, document_id, status, reviewer, notes, reviewed_at, document_revision)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (workspace_id, document_id, status, reviewer, notes.strip(), reviewed_at, revision),
                )
                updated = connection.execute(
                    "SELECT * FROM documents WHERE workspace_id = ? AND id = ?",
                    (workspace_id, document_id),
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        assert updated is not None
        return self._document_from_row(updated)

    def delete(self, document_id: str, workspace_id: str | None = None) -> bool:
        workspace_id = self._workspace(workspace_id)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                deleted = self._delete_document(connection, document_id, workspace_id)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return deleted

    @staticmethod
    def _chunk_from_row(row: sqlite3.Row) -> dict:
        return {
            "chunk_id": row["chunk_id"], "document_id": row["document_id"],
            "title": row["title"], "text": row["text"], "source_url": row["source_url"],
            "source": row["source_url"], "source_date": row["source_date"],
            "version": row["version"], "population": row["population"],
            "audience": row["population"], "status": row["status"],
            "medical_review": row["medical_review"],
            "metadata": json.loads(row["metadata_json"]),
        }

    @staticmethod
    def _fts_query(question: str) -> str | None:
        """Build a conservative FTS expression without exposing FTS syntax input."""
        terms = re.findall(r"[a-z0-9]{2,}|[\u3400-\u9fff]{3,}", question.casefold())
        if not terms:
            return None
        return " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:16])

    def _fts_ranks(
        self, connection: sqlite3.Connection, question: str, clauses: list[str], parameters: list[object],
    ) -> dict[str, int]:
        if not self._fts_available_for(connection):
            return {}
        query = self._fts_query(question)
        if not query:
            return {}
        where = ["chunks_fts MATCH ?", *[f"c.{clause}" for clause in clauses]]
        try:
            rows = connection.execute(
                f"""SELECT c.chunk_id, bm25(chunks_fts) AS rank
                    FROM chunks_fts JOIN chunks AS c ON c.chunk_id = chunks_fts.chunk_id
                    WHERE {' AND '.join(where)}
                    ORDER BY rank, c.chunk_id LIMIT 80""",
                [query, *parameters],
            ).fetchall()
        except sqlite3.OperationalError:
            # An SQLite build can expose FTS5 but not a selected tokenizer/query form.
            return {}
        return {row["chunk_id"]: index for index, row in enumerate(rows, start=1)}

    def search(
        self, question: str, top_k: int = 5, filters: dict | None = None, workspace_id: str | None = None,
        *, diagnostics: dict | None = None,
    ) -> list[dict]:
        workspace_id = self._workspace(workspace_id)
        details = {
            "requested_mode": "hybrid-rerank" if self._reranker else "hybrid" if self._vector_search else "baseline",
            "strategy": "baseline",
            "embedding_status": "not_run" if self._vector_search else "disabled",
            "rerank_status": "not_run" if self._reranker else "disabled",
            "candidate_count": 0,
        }
        if diagnostics is not None:
            diagnostics.update(details)
        query_terms = _terms(question)
        if not query_terms and (self._vector_search is None or not any(char.isalnum() for char in question)):
            return []
        if not 1 <= top_k <= 20:
            raise ValueError("top_k 必须介于 1 和 20")
        filters = {"status": "current", **(filters or {})}
        allowed_filters = {"version", "population", "status", "document_id", "medical_review"}
        if set(filters) - allowed_filters:
            raise ValueError("存在不支持的检索过滤条件")
        clauses: list[str] = ["workspace_id = ?"]
        parameters: list[object] = [workspace_id]
        for key, value in filters.items():
            if value is not None:
                clauses.append(f"{key} = ?")
                parameters.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT * FROM chunks {where} ORDER BY document_id, ordinal", parameters
            ).fetchall()
            fts_ranks = self._fts_ranks(connection, question, clauses, parameters)
        chunks = [self._chunk_from_row(row) for row in rows]
        if not chunks:
            return []
        frequencies = [_terms(chunk["title"] + " " + chunk["text"]) for chunk in chunks]
        document_frequency = Counter(term for counts in frequencies for term in counts)
        lexical_ranked = []
        for chunk, counts in zip(chunks, frequencies):
            score = sum(
                min(counts[term], 3)
                * (math.log((len(chunks) + 1) / (document_frequency[term] + 1)) + 1)
                * (2 if len(term) > 1 else 0.15)
                for term in query_terms if term in counts
            )
            if score > 0:
                lexical_ranked.append({**chunk, "lexical_score": score})
        lexical_ranked.sort(key=lambda chunk: (-chunk["lexical_score"], chunk["chunk_id"]))
        lexical_ranks = {chunk["chunk_id"]: index for index, chunk in enumerate(lexical_ranked, start=1)}
        by_id = {chunk["chunk_id"]: chunk for chunk in chunks}

        vector_scores: dict[str, float] = {}
        if self._vector_search:
            try:
                supplied = self._vector_search(question, chunks, max(40, top_k * 4)) or {}
                vector_scores = {
                    key: float(score) for key, score in supplied.items()
                    if key in by_id and math.isfinite(score)
                }
                details.update(strategy="hybrid", embedding_status="applied")
            except Exception as exc:
                if self._strict_retrieval:
                    raise
                logger.warning("Vector retrieval fell back: %s", type(exc).__name__)
                details["embedding_status"] = "fallback"
        vector_ranks = {
            chunk_id: index
            for index, (chunk_id, _score) in enumerate(
                sorted(vector_scores.items(), key=lambda item: (-item[1], item[0])), start=1
            )
        }

        # RRF combines ranks rather than mixing scores from different models.
        candidate_ids = set(lexical_ranks) | set(fts_ranks) | set(vector_ranks)
        fused = []
        for chunk_id in candidate_ids:
            chunk = by_id.get(chunk_id)
            if not chunk:
                continue
            score = sum(1 / (60 + rank) for rank in (
                lexical_ranks.get(chunk_id), fts_ranks.get(chunk_id), vector_ranks.get(chunk_id)
            ) if rank is not None)
            fused.append((score, lexical_ranks.get(chunk_id, 10_000), chunk))
        fused.sort(key=lambda item: (-item[0], item[1], item[2]["chunk_id"]))
        fused_ranks = {item[2]["chunk_id"]: rank for rank, item in enumerate(fused, start=1)}
        rerank_scores = {}
        if self._reranker and fused:
            rerank_limit = min(40, max(12, top_k * 3))
            candidates = fused[:rerank_limit]
            try:
                scores = self._reranker(question, [item[2] for item in candidates])
                rerank_scores = {
                    item[2]["chunk_id"]: float(scores[item[2]["chunk_id"]]) for item in candidates
                }
                if not all(map(math.isfinite, rerank_scores.values())):
                    raise ValueError("Non-finite rerank score")
                candidates.sort(key=lambda item: -rerank_scores[item[2]["chunk_id"]])
                fused[:rerank_limit] = candidates
                strategy = "hybrid-rerank" if details["embedding_status"] == "applied" else "baseline-rerank"
                details.update(strategy=strategy, rerank_status="applied")
            except Exception as exc:
                if self._strict_retrieval:
                    raise
                logger.warning("Reranking fell back: %s", type(exc).__name__)
                rerank_scores = {}
                details["rerank_status"] = "fallback"
        details["candidate_count"] = len(fused)
        if diagnostics is not None:
            diagnostics.update(details)
        return [
            {
                **chunk,
                "score": round(score, 6),
                "retrieval": {
                    "strategy": "rrf+rerank" if rerank_scores else "rrf",
                    "lexical_rank": lexical_ranks.get(chunk["chunk_id"]),
                    "fts_rank": fts_ranks.get(chunk["chunk_id"]),
                    "fused_rank": fused_ranks[chunk["chunk_id"]],
                    "vector_rank": vector_ranks.get(chunk["chunk_id"]),
                    "vector_score": vector_scores.get(chunk["chunk_id"]),
                    "rerank_rank": index if chunk["chunk_id"] in rerank_scores else None,
                    "rerank_score": rerank_scores.get(chunk["chunk_id"]),
                    "embedding_status": details["embedding_status"],
                    "rerank_status": details["rerank_status"],
                },
                "id": index,
            }
            for index, (score, _lexical_rank, chunk) in enumerate(fused[:top_k], start=1)
        ]

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> dict:
        return {
            "job_id": row["job_id"], "workspace_id": row["workspace_id"], "filename": row["filename"],
            "document_id": row["document_id"], "status": row["status"],
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "chunk_count": row["chunk_count"], "error": row["error"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "actor_id": row["actor_id"], "parent_job_id": row["parent_job_id"],
            **{key: row[key] for key in ("kind","attempts","max_attempts","lease_token","lease_until","available_at","started_at","completed_at","expected_revision")},
            "config": json.loads(row["config_json"]),
        }

    def list_recoverable_ingestion_jobs(self) -> list[dict]:
        """Return interrupted jobs from every workspace for process-start recovery."""
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT * FROM ingestion_jobs
                WHERE status IN ('queued', 'processing')
                ORDER BY created_at, job_id"""
            ).fetchall()
        return [self._job_from_row(row) for row in rows]

    def list_ingestion_jobs(self, *, status="", query="", page=1, page_size=20) -> dict:
        workspace_id = self._workspace()
        clauses, values = ["workspace_id=?"], [workspace_id]
        if status:
            clauses.append("status=?")
            values.append(status)
        if query:
            clauses.append("(instr(lower(filename),?)>0 OR instr(job_id,?)>0)")
            values.extend([query.lower(), query])
        where = " AND ".join(clauses)
        with self._connection() as db:
            total = db.execute(f"SELECT count(*) FROM ingestion_jobs WHERE {where}", values).fetchone()[0]
            rows = db.execute(f"SELECT * FROM ingestion_jobs WHERE {where} ORDER BY created_at DESC,job_id DESC LIMIT ? OFFSET ?",
                              [*values, page_size, (page - 1) * page_size]).fetchall()
            counts = {row["status"]: row["n"] for row in db.execute("SELECT status,count(*) n FROM ingestion_jobs WHERE workspace_id=? GROUP BY status", (workspace_id,))}
        return {"jobs": [self._job_from_row(row) for row in rows], "total": total, "page": page, "page_size": page_size,
                "counts": {state: counts.get(state, 0) for state in ("queued", "processing", "completed", "failed")}}

    def create_ingestion_job(
        self, *, job_id: str, filename: str, document_id: str | None, payload: dict,
        workspace_id: str | None = None, actor_id: str | None = None, parent_job_id: str | None = None,
        **options,
    ) -> dict:
        from app.jobs import JobQueue
        return JobQueue(self).enqueue(job_id=job_id,filename=filename,document_id=document_id,payload=payload,workspace_id=workspace_id,
                                      actor_id=actor_id,parent_job_id=parent_job_id,**options)

    def get_ingestion_job(self, job_id: str, workspace_id: str | None = None) -> dict | None:
        workspace_id = self._workspace(workspace_id)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM ingestion_jobs WHERE job_id = ? AND workspace_id = ?", (job_id, workspace_id)
            ).fetchone()
        return self._job_from_row(row) if row else None

    def update_ingestion_job(
        self, job_id: str, *, status: str, document_id: str | None = None,
        error: str | None = None, result: dict | None = None, chunk_count: int | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        workspace_id = self._workspace(workspace_id)
        if status not in {"queued", "processing", "completed", "failed"}:
            raise ValueError("任务状态无效")
        assignments = ["status = ?", "error = ?", "updated_at = ?"]
        values: list[object] = [status, error, _utc_now()]
        if document_id is not None:
            assignments.append("document_id = ?")
            values.append(document_id)
        if result is not None:
            assignments.append("result_json = ?")
            values.append(json.dumps(result, ensure_ascii=False))
        if chunk_count is not None:
            assignments.append("chunk_count = ?")
            values.append(chunk_count)
        values.extend((job_id, workspace_id))
        with self._connection() as connection:
            cursor = connection.execute(
                f"UPDATE ingestion_jobs SET {', '.join(assignments)} WHERE job_id = ? AND workspace_id = ?", values
            )
            connection.commit()
        if cursor.rowcount == 0:
            raise KeyError(job_id)
        job = self.get_ingestion_job(job_id, workspace_id)
        assert job is not None
        return job
