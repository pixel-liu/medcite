"""User-authorized, immutable one-turn evidence shared with reviewers."""

import json
from uuid import uuid4

from app.conversations import ConversationStore, _utc_now


class FeedbackConflict(ValueError):
    pass


class FeedbackStore:
    def __init__(self, conversations: ConversationStore):
        self.conversations = conversations
        with conversations._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS answer_feedback (
                    id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, owner_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL, message_id TEXT NOT NULL,
                    category TEXT NOT NULL, notes TEXT NOT NULL, snapshot_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', version INTEGER NOT NULL DEFAULT 1,
                    decision TEXT, reply TEXT, reviewer_id TEXT, reviewer_name TEXT,
                    created_at TEXT NOT NULL, reviewed_at TEXT,
                    UNIQUE(workspace_id, owner_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_feedback_queue ON answer_feedback(workspace_id,status,created_at);
                CREATE INDEX IF NOT EXISTS idx_feedback_owner ON answer_feedback(workspace_id,owner_id,created_at);
            """)
            db.commit()

    @staticmethod
    def _public(row, snapshot=False):
        keys = ("id", "conversation_id", "message_id", "category", "notes", "status", "version", "decision", "reply", "reviewer_name", "created_at", "reviewed_at")
        result = {key: row[key] for key in keys}
        saved = json.loads(row["snapshot_json"])
        result["question"] = saved["question"]
        if snapshot:
            result["snapshot"] = saved
        return result

    def submit(self, conversation_id, message_id, category, notes):
        store = self.conversations
        with store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                message = db.execute("""SELECT m.* FROM conversation_messages m JOIN conversations c ON c.id=m.conversation_id
                    WHERE m.id=? AND m.conversation_id=? AND m.role='assistant' AND c.workspace_id=? AND c.owner_id=?""",
                    (message_id, conversation_id, store.workspace_id, store.owner_id)).fetchone()
                if message is None:
                    raise KeyError(message_id)
                if db.execute("SELECT 1 FROM answer_feedback WHERE workspace_id=? AND owner_id=? AND message_id=?",
                              (store.workspace_id, store.owner_id, message_id)).fetchone():
                    raise FeedbackConflict("该回答已提交反馈，请在“我的反馈”查看处理进度。")
                question = db.execute("SELECT content FROM conversation_messages WHERE conversation_id=? AND role='user' AND sequence<? ORDER BY sequence DESC LIMIT 1",
                                      (conversation_id, message["sequence"])).fetchone()
                metadata = json.loads(message["metadata_json"])
                snapshot = {"question": question["content"] if question else "", "answer": message["content"],
                            "sources": json.loads(message["sources_json"]), "claims": metadata.get("claims", []),
                            "refused": bool(metadata.get("refused")), "answer_created_at": message["created_at"]}
                feedback_id = uuid4().hex
                db.execute("""INSERT INTO answer_feedback(id,workspace_id,owner_id,conversation_id,message_id,category,notes,snapshot_json,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""", (feedback_id, store.workspace_id, store.owner_id, conversation_id, message_id,
                    category, notes.strip(), json.dumps(snapshot, ensure_ascii=False), _utc_now()))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(feedback_id)

    def list(self, *, reviewer=False, status="", page=1, page_size=20):
        store = self.conversations
        clauses, values = ["workspace_id=?"], [store.workspace_id]
        if not reviewer:
            clauses.append("owner_id=?")
            values.append(store.owner_id)
        if status:
            clauses.append("status=?")
            values.append(status)
        where = " AND ".join(clauses)
        with store._connection() as db:
            total = db.execute(f"SELECT count(*) FROM answer_feedback WHERE {where}", values).fetchone()[0]
            rows = db.execute(f"SELECT * FROM answer_feedback WHERE {where} ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                              [*values, page_size, (page - 1) * page_size]).fetchall()
        return {"feedback": [self._public(row) for row in rows], "total": total, "page": page, "page_size": page_size}

    def get(self, feedback_id, *, reviewer=False):
        store = self.conversations
        with store._connection() as db:
            row = db.execute("SELECT * FROM answer_feedback WHERE id=? AND workspace_id=?" + ("" if reviewer else " AND owner_id=?"),
                             [feedback_id, store.workspace_id] + ([] if reviewer else [store.owner_id])).fetchone()
        if row is None:
            raise KeyError(feedback_id)
        return self._public(row, snapshot=True)

    def resolve(self, feedback_id, *, version, decision, reply, reviewer_id, reviewer_name):
        with self.conversations._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT status,version FROM answer_feedback WHERE id=? AND workspace_id=?",
                                 (feedback_id, self.conversations.workspace_id)).fetchone()
                if row is None:
                    raise KeyError(feedback_id)
                if row["status"] != "pending" or row["version"] != version:
                    raise FeedbackConflict("该反馈已被处理或更新，请刷新后查看最新结果。")
                db.execute("""UPDATE answer_feedback SET status='resolved',version=version+1,decision=?,reply=?,reviewer_id=?,reviewer_name=?,reviewed_at=?
                    WHERE id=? AND workspace_id=?""", (decision, reply.strip(), reviewer_id, reviewer_name, _utc_now(), feedback_id, self.conversations.workspace_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get(feedback_id, reviewer=True)
