"""Durable SQLite queue with leases, fencing, retries and atomic index commits."""

from datetime import datetime, timezone
import json
import sqlite3
import time
from uuid import uuid4

from app.runtime_settings import RuntimePolicy, get_runtime_policy, get_runtime_store, index_policy_hash


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LeaseLost(RuntimeError):
    pass


class IdempotencyConflict(ValueError):
    pass


def initialize_jobs(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(ingestion_jobs)")}
    additions = {"kind": "TEXT NOT NULL DEFAULT 'ingestion'", "attempts": "INTEGER NOT NULL DEFAULT 0",
                 "max_attempts": "INTEGER NOT NULL DEFAULT 3", "lease_token": "TEXT", "lease_until": "REAL",
                 "available_at": "REAL NOT NULL DEFAULT 0", "idempotency_key": "TEXT", "request_fingerprint": "TEXT",
                 "started_at": "TEXT", "completed_at": "TEXT", "config_json": "TEXT NOT NULL DEFAULT '{}'",
                 "expected_revision": "TEXT"}
    for column, declaration in additions.items():
        if column not in columns:
            db.execute(f"ALTER TABLE ingestion_jobs ADD COLUMN {column} {declaration}")
    db.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_job_idempotency ON ingestion_jobs(workspace_id,idempotency_key) WHERE idempotency_key IS NOT NULL;
        CREATE TABLE IF NOT EXISTS index_manifests (
            workspace_id TEXT NOT NULL, document_id TEXT NOT NULL, policy_hash TEXT NOT NULL,
            chunk_count INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(workspace_id,document_id)
        );
        CREATE TABLE IF NOT EXISTS task_alerts (
            job_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, message TEXT NOT NULL,
            created_at TEXT NOT NULL, acknowledged_at TEXT, acknowledged_by TEXT
        );
        INSERT OR IGNORE INTO task_alerts(job_id,workspace_id,message,created_at)
            SELECT job_id,workspace_id,COALESCE(error,'任务处理失败，请查看任务详情。'),updated_at FROM ingestion_jobs WHERE status='failed';
    """)


class JobQueue:
    def __init__(self, store):
        self.store = store

    def find_request(self, key, fingerprint, workspace_id):
        with self.store._connection() as db:
            row = db.execute("SELECT * FROM ingestion_jobs WHERE workspace_id=? AND idempotency_key=?", (workspace_id, key)).fetchone()
        if row is None:
            return None
        if row["request_fingerprint"] != fingerprint:
            raise IdempotencyConflict("相同请求编号对应了不同内容，请重新选择文件后提交。")
        return self.store._job_from_row(row)

    def enqueue(self, *, job_id, filename, document_id, payload, workspace_id=None, actor_id=None, parent_job_id=None,
                kind="ingestion", idempotency_key=None, request_fingerprint=None, expected_revision=None, policy=None):
        workspace_id = self.store._workspace(workspace_id)
        policy = policy or get_runtime_policy()
        if not job_id.strip() or not filename.strip() or not isinstance(payload, dict):
            raise ValueError("任务信息无效。")
        try:
            with self.store._connection() as db:
                db.execute("""INSERT INTO ingestion_jobs(job_id,workspace_id,filename,document_id,status,payload_json,created_at,updated_at,
                    actor_id,parent_job_id,kind,max_attempts,idempotency_key,request_fingerprint,expected_revision,config_json)
                    VALUES(?,?,?,?,'queued',?,?,?,?,?,?,?,?,?,?,?)""", (job_id,workspace_id,filename,document_id,json.dumps(payload,ensure_ascii=False),
                    now_iso(),now_iso(),actor_id,parent_job_id,kind,policy.task_max_attempts,idempotency_key,request_fingerprint,expected_revision,policy.model_dump_json()))
                db.commit()
        except sqlite3.IntegrityError as exc:
            if idempotency_key:
                found = self.find_request(idempotency_key, request_fingerprint, workspace_id)
                if found:
                    return found
            raise ValueError("任务编号已存在。") from exc
        return self.store.get_ingestion_job(job_id, workspace_id)

    @staticmethod
    def _alert(db, job_id, workspace_id, message):
        db.execute("INSERT OR IGNORE INTO task_alerts(job_id,workspace_id,message,created_at) VALUES(?,?,?,?)", (job_id,workspace_id,message,now_iso()))

    def claim(self, concurrency=2, lease_seconds=120):
        current = time.time()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            expired = db.execute("SELECT * FROM ingestion_jobs WHERE status='processing' AND (lease_until IS NULL OR lease_until<=?)", (current,)).fetchall()
            for job in expired:
                terminal = job["attempts"] >= job["max_attempts"]
                message = "任务执行中断且已达到尝试上限，请重新上传或重建索引。" if terminal else "执行进程中断，等待重新处理。"
                db.execute("UPDATE ingestion_jobs SET status=?,lease_token=NULL,lease_until=NULL,error=?,updated_at=?,completed_at=? WHERE job_id=?",
                           ("failed" if terminal else "queued",message,now_iso(),now_iso() if terminal else None,job["job_id"]))
                if terminal:
                    self._alert(db, job["job_id"], job["workspace_id"], message)
            active = db.execute("SELECT count(*) FROM ingestion_jobs WHERE status='processing' AND lease_until>?", (current,)).fetchone()[0]
            if active >= concurrency:
                db.commit()
                return None
            row = db.execute("SELECT * FROM ingestion_jobs WHERE status='queued' AND available_at<=? ORDER BY created_at,job_id LIMIT 1", (current,)).fetchone()
            if row is None:
                db.commit()
                return None
            token = uuid4().hex
            db.execute("UPDATE ingestion_jobs SET status='processing',attempts=attempts+1,lease_token=?,lease_until=?,started_at=COALESCE(started_at,?),updated_at=? WHERE job_id=?",
                       (token,current+lease_seconds,now_iso(),now_iso(),row["job_id"]))
            saved = db.execute("SELECT * FROM ingestion_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            db.commit()
        return self.store._job_from_row(saved)

    @staticmethod
    def _leased(db, job, require_unexpired=True):
        row = db.execute("SELECT * FROM ingestion_jobs WHERE job_id=? AND workspace_id=? AND status='processing' AND lease_token=?" + (" AND lease_until>?" if require_unexpired else ""),
                         [job["job_id"], job["workspace_id"], job["lease_token"]]+([time.time()] if require_unexpired else [])).fetchone()
        if row is None:
            raise LeaseLost("任务租约已失效。")
        return row

    def renew(self, job, seconds=120):
        with self.store._connection() as db:
            # An expired owner cannot regain a lease, even if no new owner has claimed it yet.
            db.execute("UPDATE ingestion_jobs SET lease_until=? WHERE job_id=? AND status='processing' AND lease_token=? AND lease_until>?",
                       (time.time()+seconds, job["job_id"], job["lease_token"], time.time()))
            db.commit()

    def complete(self, job, document=None, *, original_pdf=None, pdf_metadata=None):
        from app.retrieval import DocumentRevisionConflict, document_revision, PDF_METADATA_KEY, REVIEW_METADATA_KEYS
        policy = RuntimePolicy(**job["config"])
        workspace = job["workspace_id"]
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                leased = self._leased(db, job)
                if job["kind"] == "rebuild":
                    rows = db.execute("SELECT * FROM documents WHERE workspace_id=?", (workspace,)).fetchall()
                    count = 0
                    for row in rows:
                        saved = self.store._document_from_row(row)
                        if self.store._fts_available_for(db):
                            db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE workspace_id=? AND document_id=?)", (workspace,saved["id"]))
                        db.execute("DELETE FROM chunks WHERE workspace_id=? AND document_id=?", (workspace,saved["id"]))
                        self.store._insert_chunks(db,saved,workspace,policy)
                        count += 1
                    document_id = None
                else:
                    normalized = self.store._normalize(document)
                    if original_pdf is not None:
                        normalized["metadata"][PDF_METADATA_KEY] = pdf_metadata
                    previous = db.execute("SELECT * FROM documents WHERE workspace_id=? AND id=?", (workspace,normalized["id"])).fetchone()
                    actual_revision = document_revision(self.store._document_from_row(previous)) if previous else ""
                    if previous and leased["expected_revision"] and ":" in leased["expected_revision"]:
                        actual_revision += ":" + previous["status"]
                    if previous and leased["expected_revision"] is None:
                        raise DocumentRevisionConflict("旧任务未记录资料版本，请核对最新资料后重新上传。")
                    if leased["expected_revision"] is not None and actual_revision != leased["expected_revision"]:
                        raise DocumentRevisionConflict("资料在排队后已更新，请核对最新资料后重新上传。")
                    if previous:
                        old = self.store._document_from_row(previous)
                        if old["revision"] == document_revision(normalized):
                            normalized["medical_review"] = old["medical_review"]
                            for key in REVIEW_METADATA_KEYS:
                                if key in old["metadata"]:
                                    normalized["metadata"][key] = old["metadata"][key]
                    self.store._insert_document(db,normalized,workspace,policy,original_pdf=original_pdf)
                    document_id, count = normalized["id"], 1
                chunks = db.execute("SELECT count(*) FROM chunks WHERE workspace_id=?" + (" AND document_id=?" if document_id else ""),
                                    [workspace] + ([document_id] if document_id else [])).fetchone()[0]
                # All writes and the final queue transition share one transaction.
                self._leased(db, job, require_unexpired=False)
                db.execute("UPDATE ingestion_jobs SET status='completed',document_id=?,chunk_count=?,result_json=?,error=NULL,lease_token=NULL,lease_until=NULL,completed_at=?,updated_at=? WHERE job_id=?",
                           (document_id,chunks,json.dumps({"documents":count,"policy_hash":index_policy_hash(policy)}),now_iso(),now_iso(),job["job_id"]))
                db.commit()
            except Exception:
                db.rollback()
                raise

    def fail(self, job, message, retryable=False):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._leased(db, job)
                retry = retryable and row["attempts"] < row["max_attempts"]
                db.execute("UPDATE ingestion_jobs SET status=?,error=?,lease_token=NULL,lease_until=NULL,available_at=?,updated_at=?,completed_at=? WHERE job_id=?",
                           ("queued" if retry else "failed",message,time.time()+min(60,2**row["attempts"]) if retry else 0,now_iso(),None if retry else now_iso(),job["job_id"]))
                if not retry:
                    self._alert(db,job["job_id"],job["workspace_id"],message)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return not retry

    def heartbeat(self, worker_id, process_id):
        # A long index write must not block the worker's liveness heartbeat.
        get_runtime_store().worker_heartbeat(worker_id,process_id)

    def status(self, workspace_id=None):
        workspace = self.store._workspace(workspace_id)
        with self.store._connection() as db:
            counts = dict(db.execute("SELECT status,count(*) FROM ingestion_jobs WHERE workspace_id=? GROUP BY status", (workspace,)).fetchall())
            unread = db.execute("SELECT count(*) FROM task_alerts WHERE workspace_id=? AND acknowledged_at IS NULL", (workspace,)).fetchone()[0]
        return {"online_workers":get_runtime_store().online_workers(),"counts":counts,"unacknowledged_alerts":unread}

    def alerts(self, workspace_id=None):
        with self.store._connection() as db:
            rows = db.execute("SELECT * FROM task_alerts WHERE workspace_id=? ORDER BY created_at DESC,job_id LIMIT 50", (self.store._workspace(workspace_id),)).fetchall()
        return [dict(row) for row in rows]

    def acknowledge(self, job_id, actor_id):
        with self.store._connection() as db:
            cursor = db.execute("UPDATE task_alerts SET acknowledged_at=COALESCE(acknowledged_at,?),acknowledged_by=COALESCE(acknowledged_by,?) WHERE job_id=? AND workspace_id=?",
                                (now_iso(),actor_id,job_id,self.store._workspace()))
            db.commit()
        if not cursor.rowcount:
            raise KeyError(job_id)
