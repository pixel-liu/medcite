"""Small SQLite-backed conversation transcript store.

Conversation state intentionally lives beside documents so a local deployment has
one durable database.  Retrieved sources are snapshotted on assistant messages:
editing a document later must not silently rewrite the evidence shown for an old
answer.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Iterator
from uuid import uuid4

from app.security import current_actor_id, current_workspace_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ConversationStore:
    def __init__(self, path: str | Path, workspace_id: str | None = None, owner_id: str | None = None):
        self.path = Path(path)
        self.workspace_id = workspace_id or current_workspace_id()
        self.owner_id = owner_id if owner_id is not None else current_actor_id()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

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
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_conversation_messages_conversation
                    ON conversation_messages(conversation_id, sequence);
            """)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(conversations)")}
            if "workspace_id" not in columns:
                connection.execute(
                    "ALTER TABLE conversations ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
                )
            if "owner_id" not in columns:
                # Preserve old transcripts without assigning them to an arbitrary new user.
                connection.execute("ALTER TABLE conversations ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local-developer'")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(workspace_id, owner_id, updated_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_workspace ON conversations(workspace_id, updated_at)"
            )
            connection.commit()

    @staticmethod
    def _message_from_row(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "role": row["role"],
            "content": row["content"],
            "sources": json.loads(row["sources_json"]),
            "metadata": json.loads(row["metadata_json"]),
            "created_at": row["created_at"],
        }

    def create(self, title: str = "") -> dict:
        conversation_id = uuid4().hex
        now = _utc_now()
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO conversations (id, workspace_id, owner_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation_id, self.workspace_id, self.owner_id, title.strip(), now, now),
            )
            connection.commit()
        return self.get(conversation_id)  # type: ignore[return-value]

    def get(self, conversation_id: str) -> dict | None:
        with self._connection() as connection:
            conversation = connection.execute(
                "SELECT * FROM conversations WHERE id = ? AND workspace_id = ? AND owner_id = ?", (conversation_id, self.workspace_id, self.owner_id)
            ).fetchone()
            if conversation is None:
                return None
            rows = connection.execute(
                "SELECT * FROM conversation_messages WHERE conversation_id = ? ORDER BY sequence",
                (conversation_id,),
            ).fetchall()
        return {
            "id": conversation["id"],
            "title": conversation["title"],
            "created_at": conversation["created_at"],
            "updated_at": conversation["updated_at"],
            "messages": [self._message_from_row(row) for row in rows],
        }

    def list(self) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT conversation.id, conversation.title, conversation.created_at, conversation.updated_at,
                COUNT(message.id) AS message_count
                FROM conversations AS conversation
                LEFT JOIN conversation_messages AS message ON message.conversation_id = conversation.id
                WHERE conversation.workspace_id = ? AND conversation.owner_id = ?
                GROUP BY conversation.id
                ORDER BY conversation.updated_at DESC, conversation.id DESC""",
                (self.workspace_id, self.owner_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_message(
        self,
        conversation_id: str,
        *,
        role: str,
        content: str,
        sources: list[dict] | None = None,
        metadata: dict | None = None,
    ) -> dict:
        if role not in {"user", "assistant"}:
            raise ValueError("会话消息角色无效")
        message_id = uuid4().hex
        now = _utc_now()
        with self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM conversations WHERE id = ? AND workspace_id = ? AND owner_id = ?", (conversation_id, self.workspace_id, self.owner_id)
            ).fetchone() is None:
                raise KeyError(conversation_id)
            connection.execute(
                """INSERT INTO conversation_messages
                (id, conversation_id, role, content, sources_json, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    message_id, conversation_id, role, content,
                    json.dumps(sources or [], ensure_ascii=False),
                    json.dumps(metadata or {}, ensure_ascii=False), now,
                ),
            )
            connection.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
            )
            connection.commit()
            row = connection.execute(
                "SELECT * FROM conversation_messages WHERE id = ?", (message_id,)
            ).fetchone()
        assert row is not None
        return self._message_from_row(row)

    def add_turn(
        self,
        conversation_id: str,
        *,
        user_content: str,
        assistant_content: str,
        user_metadata: dict | None = None,
        assistant_sources: list[dict] | None = None,
        assistant_metadata: dict | None = None,
    ) -> dict:
        """Persist one user question and its answer as an indivisible conversation turn."""
        now = _utc_now()
        user_message_id = uuid4().hex
        assistant_message_id = uuid4().hex
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if connection.execute(
                    "SELECT 1 FROM conversations WHERE id = ? AND workspace_id = ? AND owner_id = ?",
                    (conversation_id, self.workspace_id, self.owner_id),
                ).fetchone() is None:
                    raise KeyError(conversation_id)
                connection.execute(
                    """INSERT INTO conversation_messages
                    (id, conversation_id, role, content, sources_json, metadata_json, created_at)
                    VALUES (?, ?, 'user', ?, '[]', ?, ?)""",
                    (
                        user_message_id,
                        conversation_id,
                        user_content,
                        json.dumps(user_metadata or {}, ensure_ascii=False),
                        now,
                    ),
                )
                connection.execute(
                    """INSERT INTO conversation_messages
                    (id, conversation_id, role, content, sources_json, metadata_json, created_at)
                    VALUES (?, ?, 'assistant', ?, ?, ?, ?)""",
                    (
                        assistant_message_id,
                        conversation_id,
                        assistant_content,
                        json.dumps(assistant_sources or [], ensure_ascii=False),
                        json.dumps(assistant_metadata or {}, ensure_ascii=False),
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ? AND workspace_id = ?",
                    (now, conversation_id, self.workspace_id),
                )
                row = connection.execute(
                    "SELECT * FROM conversation_messages WHERE id = ?", (assistant_message_id,)
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        assert row is not None
        return self._message_from_row(row)

    def review_claim(
        self,
        conversation_id: str,
        message_id: str,
        claim_index: int,
        support: str,
        reviewer: str,
        notes: str = "",
    ) -> dict:
        """Append a human support decision and update the message review summary."""
        if support not in {"supported", "unsupported"}:
            raise ValueError("结论支持状态无效")
        reviewed_at = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """SELECT message.* FROM conversation_messages AS message
                    JOIN conversations AS conversation ON conversation.id = message.conversation_id
                    WHERE message.id = ? AND message.conversation_id = ?
                      AND message.role = 'assistant' AND conversation.workspace_id = ? AND conversation.owner_id = ?""",
                    (message_id, conversation_id, self.workspace_id, self.owner_id),
                ).fetchone()
                if row is None:
                    raise KeyError(message_id)
                metadata = json.loads(row["metadata_json"])
                claims = metadata.get("claims")
                if not isinstance(claims, list) or not 0 <= claim_index < len(claims):
                    raise ValueError("结论编号不存在，无法审核")
                reviews = metadata.get("claim_reviews", [])
                if not isinstance(reviews, list):
                    reviews = []
                review = {
                    "claim_index": claim_index,
                    "support": support,
                    "reviewer": reviewer,
                    "notes": notes.strip(),
                    "reviewed_at": reviewed_at,
                }
                reviews.append(review)
                metadata["claim_reviews"] = reviews
                latest = {}
                for item in reviews:
                    if isinstance(item, dict) and isinstance(item.get("claim_index"), int):
                        latest[item["claim_index"]] = item.get("support")
                citation_check = metadata.get("citation_check")
                if not isinstance(citation_check, dict):
                    citation_check = {}
                if any(latest.get(index) == "unsupported" for index in range(len(claims))):
                    semantic_support = "human_review_found_unsupported"
                elif all(latest.get(index) == "supported" for index in range(len(claims))):
                    semantic_support = "human_reviewed_supported"
                else:
                    semantic_support = "requires_human_review"
                citation_check["semantic_support"] = semantic_support
                metadata["citation_check"] = citation_check
                connection.execute(
                    "UPDATE conversation_messages SET metadata_json = ? WHERE id = ?",
                    (json.dumps(metadata, ensure_ascii=False), message_id),
                )
                updated = connection.execute(
                    "SELECT * FROM conversation_messages WHERE id = ?", (message_id,)
                ).fetchone()
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        assert updated is not None
        return self._message_from_row(updated)
