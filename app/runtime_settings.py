"""Versioned operational settings and server-only model credentials."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.config import get_settings

request_policy = ContextVar("request_policy", default=None)


class RuntimePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deepseek_model: str = Field(default="deepseek-chat", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
    model_timeout_seconds: float = Field(default=60, ge=5, le=300)
    agent_recursion_limit: int = Field(default=10, ge=2, le=100)
    require_approved_medical_sources: bool = False
    retrieval_top_k: int = Field(default=5, ge=1, le=20)
    chunk_size: int = Field(default=600, ge=200, le=4000)
    chunk_overlap: int = Field(default=100, ge=0, le=1000)
    worker_concurrency: int = Field(default=2, ge=1, le=8)
    task_max_attempts: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def overlap_within_size(self):
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("重叠长度必须小于切片长度。")
        return self


def default_policy():
    settings = get_settings()
    return RuntimePolicy(**{name: getattr(settings, name) for name in (
        "deepseek_model", "model_timeout_seconds", "agent_recursion_limit", "require_approved_medical_sources")})


def index_policy_hash(policy: RuntimePolicy):
    return hashlib.sha256(f"structural-v2:{policy.chunk_size}:{policy.chunk_overlap}".encode()).hexdigest()


class SettingsConflict(ValueError):
    pass


class RuntimeSettingsStore:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runtime_configuration (
                    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
                    overrides_json TEXT NOT NULL, updated_at TEXT, updated_by TEXT
                );
                INSERT OR IGNORE INTO runtime_configuration VALUES(1,1,'{}',NULL,NULL);
                CREATE TABLE IF NOT EXISTS configuration_events (
                    revision INTEGER PRIMARY KEY, changed_json TEXT NOT NULL,
                    actor_id TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worker_heartbeats (
                    id TEXT PRIMARY KEY, last_seen REAL NOT NULL, process_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS model_credentials (
                    id INTEGER PRIMARY KEY CHECK(id=1), api_key TEXT NOT NULL
                );
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def read(self):
        with self.connection() as db:
            row = db.execute("SELECT * FROM runtime_configuration WHERE id=1").fetchone()
        values = {**default_policy().model_dump(), **json.loads(row["overrides_json"])}
        return {"revision": row["revision"], "values": RuntimePolicy(**values).model_dump(),
                "updated_at": row["updated_at"], "updated_by": row["updated_by"],
                "overridden_fields": sorted(json.loads(row["overrides_json"]))}

    def model_key(self):
        with self.connection() as db:
            row = db.execute("SELECT api_key FROM model_credentials WHERE id=1").fetchone()
        return SecretStr(row["api_key"]) if row else get_settings().deepseek_api_key

    def save(self, revision: int, values: RuntimePolicy, actor_id: str, reset=False, model_key: SecretStr | None = None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM runtime_configuration WHERE id=1").fetchone()
            if row["revision"] != revision:
                raise SettingsConflict("设置已被其他管理员更新，请重新加载后再保存。")
            old = {**default_policy().model_dump(), **json.loads(row["overrides_json"])}
            selected = default_policy().model_dump() if reset else values.model_dump()
            changed = {key: {"before": old[key], "after": value} for key, value in selected.items() if old[key] != value}
            if model_key is not None:
                db.execute("INSERT INTO model_credentials VALUES(1,?) ON CONFLICT(id) DO UPDATE SET api_key=excluded.api_key",
                           (model_key.get_secret_value().strip(),))
                changed["model_key"] = {"before": "不显示", "after": "已更新"}
            updated = datetime.now(timezone.utc).isoformat(timespec="seconds")
            db.execute("UPDATE runtime_configuration SET revision=revision+1,overrides_json=?,updated_at=?,updated_by=? WHERE id=1",
                       (json.dumps({} if reset else selected), updated, actor_id))
            db.execute("INSERT INTO configuration_events VALUES(?,?,?,?)", (revision+1, json.dumps(changed), actor_id, updated))
        return self.read()

    def history(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM configuration_events ORDER BY revision DESC LIMIT 30").fetchall()
        return [{"revision": row["revision"], "changes": json.loads(row["changed_json"]),
                 "actor_id": row["actor_id"], "created_at": row["created_at"]} for row in rows]

    def worker_heartbeat(self, worker_id, process_id):
        with self.connection() as db:
            db.execute("DELETE FROM worker_heartbeats WHERE last_seen<?", (time.time()-86400,))
            db.execute("INSERT INTO worker_heartbeats VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen,process_id=excluded.process_id",
                       (worker_id,time.time(),process_id))

    def online_workers(self):
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM worker_heartbeats WHERE last_seen>?", (time.time()-20,)).fetchone()[0]

    def remove_worker(self, worker_id):
        with self.connection() as db:
            db.execute("DELETE FROM worker_heartbeats WHERE id=?", (worker_id,))


@lru_cache
def get_runtime_store():
    return RuntimeSettingsStore(get_settings().runtime_database_path)


def get_runtime_policy():
    return RuntimePolicy(**get_configuration_snapshot()["values"])


def get_configuration_snapshot():
    return request_policy.get() or get_runtime_store().read()


def get_effective_settings():
    policy = get_runtime_policy()
    return get_settings().model_copy(update={
        **{name: getattr(policy, name) for name in (
            "deepseek_model", "model_timeout_seconds", "agent_recursion_limit", "require_approved_medical_sources")},
        "deepseek_api_key": get_runtime_store().model_key(),
    })
