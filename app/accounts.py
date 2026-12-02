"""Password accounts and revocable, opaque browser sessions stored in SQLite."""

from contextlib import contextmanager
from functools import lru_cache
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
import time
from uuid import uuid4

from app.config import get_settings

ROLES = frozenset({"user", "admin", "curator", "reviewer"})
COOKIE_NAME = "medcite_session"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return f"scrypt${salt}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, salt, expected = encoded.split("$")
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(token: str) -> str:
    return hashlib.sha256(f"medcite-csrf:{token}".encode()).hexdigest()


# Equal-cost password checking also for unknown usernames.
_DUMMY_PASSWORD = hash_password(secrets.token_urlsafe(32))


class AccountStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL, password_hash TEXT NOT NULL,
                    roles TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_sessions (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_account_sessions_expiry ON account_sessions(expires_at);
                CREATE TABLE IF NOT EXISTS auth_attempts (
                    bucket TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS password_resets (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS account_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id TEXT NOT NULL,
                    account_id TEXT NOT NULL, action TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at REAL NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(accounts)")}
            if "session_version" not in columns:
                db.execute("ALTER TABLE accounts ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def public_account(row) -> dict:
        return {
            "id": row["id"], "username": row["username"],
            "display_name": row["display_name"], "roles": row["roles"].split(","),
        }

    def create(self, username: str, password: str, display_name: str, roles=("user",), actor_id: str = "server-console") -> dict:
        username = username.strip().lower()
        if not 3 <= len(username) <= 64 or not all(c.isascii() and (c.isalnum() or c in "_.-") for c in username):
            raise ValueError("账号须为 3–64 位字母、数字、点、下划线或短横线。")
        if not 10 <= len(password) <= 128:
            raise ValueError("密码须为 10–128 位。")
        if not display_name.strip() or len(display_name.strip()) > 80:
            raise ValueError("显示名称须为 1–80 个字符。")
        if not roles or not set(roles) <= ROLES:
            raise ValueError("账号角色无效。")
        account_id = uuid4().hex
        encoded = hash_password(password)
        try:
            with self.connection() as db:
                db.execute("INSERT INTO accounts(id,username,display_name,password_hash,roles,active,created_at) VALUES (?, ?, ?, ?, ?, 1, ?)", (
                    account_id, username, display_name.strip(), encoded, ",".join(sorted(set(roles))), time.time(),
                ))
                row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
                self._event(db, actor_id, account_id, "create", {"roles": sorted(set(roles))})
        except sqlite3.IntegrityError as exc:
            raise ValueError("账号不可用，请更换账号名称。") from exc
        return self.public_account(row)

    def authenticate(self, username: str, password: str) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM accounts WHERE username=?", (username.strip().lower(),)).fetchone()
        valid = verify_password(password, row["password_hash"] if row else _DUMMY_PASSWORD)
        return {**self.public_account(row), "_session_version": row["session_version"]} if valid and row and row["active"] else None

    def create_session(self, account_id: str, lifetime: int, expected_version: int | None = None) -> str:
        token = secrets.token_urlsafe(48)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            account = db.execute("SELECT active,session_version FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not account or not account["active"] or (expected_version is not None and account["session_version"] != expected_version):
                raise ValueError("账号状态已变化，请重新登录。")
            db.execute("DELETE FROM account_sessions WHERE expires_at <= ?", (time.time(),))
            db.execute("INSERT INTO account_sessions VALUES (?, ?, ?)", (
                token_hash(token), account_id, time.time() + lifetime,
            ))
        return token

    def resolve_session(self, token: str) -> dict | None:
        if not token or len(token) > 256:
            return None
        with self.connection() as db:
            row = db.execute("""SELECT a.* FROM account_sessions s JOIN accounts a ON a.id=s.account_id
                WHERE s.token_hash=? AND s.expires_at>? AND a.active=1""", (token_hash(token), time.time())).fetchone()
        return self.public_account(row) if row else None

    def revoke_session(self, token: str) -> None:
        with self.connection() as db:
            db.execute("DELETE FROM account_sessions WHERE token_hash=?", (token_hash(token),))

    def disable(self, username: str) -> bool:
        with self.connection() as db:
            row = db.execute("SELECT id FROM accounts WHERE username=?", (username.lower(),)).fetchone()
        if not row:
            return False
        self.update(row["id"], active=False, actor_id="server-console")
        return True

    @staticmethod
    def _event(db, actor_id: str, account_id: str, action: str, detail: dict):
        db.execute("INSERT INTO account_events(actor_id,account_id,action,detail_json,created_at) VALUES (?,?,?,?,?)",
                   (actor_id, account_id, action, json.dumps(detail, ensure_ascii=False), time.time()))

    def list_accounts(self, query="", role="", active=None, page=1, page_size=20) -> dict:
        clauses, values = ["1=1"], []
        if query:
            clauses.append("(instr(lower(username),?)>0 OR instr(lower(display_name),?)>0)")
            values.extend([query.lower(), query.lower()])
        if role == "staff":
            clauses.append("roles!='user'")
        elif role:
            clauses.append("instr(','||roles||',', ','||?||',')>0")
            values.append(role)
        if active is not None:
            clauses.append("active=?")
            values.append(int(active))
        where = " AND ".join(clauses)
        with self.connection() as db:
            total = db.execute(f"SELECT count(*) FROM accounts WHERE {where}", values).fetchone()[0]
            rows = db.execute(f"SELECT * FROM accounts WHERE {where} ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                              [*values, page_size, (page - 1) * page_size]).fetchall()
        return {"accounts": [{**self.public_account(row), "active": bool(row["active"]), "created_at": row["created_at"]} for row in rows],
                "total": total, "page": page, "page_size": page_size}

    def update(self, account_id: str, *, actor_id: str, roles=None, active=None, display_name=None) -> dict:
        if roles is not None and (not roles or not set(roles) <= ROLES):
            raise ValueError("账号角色无效。")
        if display_name is not None and not 1 <= len(display_name.strip()) <= 80:
            raise ValueError("显示名称须为 1–80 个字符。")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not row:
                raise KeyError(account_id)
            next_roles = sorted(set(roles)) if roles is not None else row["roles"].split(",")
            next_active = bool(row["active"]) if active is None else active
            removing_admin = row["active"] and "admin" in row["roles"].split(",") and (not next_active or "admin" not in next_roles)
            if account_id == actor_id and (not next_active or removing_admin):
                raise ValueError("不能停用当前账号或移除自己的管理员角色。")
            if removing_admin and db.execute("SELECT count(*) FROM accounts WHERE active=1 AND instr(','||roles||',', ',admin,')>0").fetchone()[0] <= 1:
                raise ValueError("至少需要保留一个启用的管理员账号。")
            name = display_name.strip() if display_name is not None else row["display_name"]
            db.execute("UPDATE accounts SET roles=?,active=?,display_name=? WHERE id=?", (",".join(next_roles), int(next_active), name, account_id))
            if next_roles != row["roles"].split(",") or next_active != bool(row["active"]):
                db.execute("UPDATE accounts SET session_version=session_version+1 WHERE id=?", (account_id,))
                db.execute("DELETE FROM account_sessions WHERE account_id=?", (account_id,))
                db.execute("DELETE FROM password_resets WHERE account_id=?", (account_id,))
            self._event(db, actor_id, account_id, "update", {"roles": next_roles, "active": next_active, "display_name": name})
            saved = db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        return {**self.public_account(saved), "active": bool(saved["active"])}

    def issue_reset(self, account_id: str, actor_id: str) -> str:
        token = secrets.token_urlsafe(48)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT active FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not row:
                raise KeyError(account_id)
            if not row["active"]:
                raise ValueError("请先启用账号，再生成重置链接。")
            db.execute("DELETE FROM password_resets WHERE account_id=? OR expires_at<=?", (account_id, time.time()))
            db.execute("INSERT INTO password_resets VALUES (?,?,?)", (token_hash(token), account_id, time.time() + 1800))
            self._event(db, actor_id, account_id, "password_reset_requested", {})
        return token

    def reset_password(self, token: str, password: str):
        if not 10 <= len(password) <= 128:
            raise ValueError("密码须为 10–128 位。")
        encoded = hash_password(password)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT a.id FROM password_resets r JOIN accounts a ON a.id=r.account_id
                WHERE r.token_hash=? AND r.expires_at>? AND a.active=1""", (token_hash(token), time.time())).fetchone()
            if not row:
                raise ValueError("重置链接已失效，请联系管理员重新生成。")
            db.execute("UPDATE accounts SET password_hash=?,session_version=session_version+1 WHERE id=?", (encoded, row["id"]))
            db.execute("DELETE FROM account_sessions WHERE account_id=?", (row["id"],))
            db.execute("DELETE FROM password_resets WHERE account_id=?", (row["id"],))
            self._event(db, row["id"], row["id"], "password_reset_completed", {})

    def list_events(self, account_id: str) -> list[dict]:
        with self.connection() as db:
            rows = db.execute("SELECT * FROM account_events WHERE account_id=? ORDER BY id DESC LIMIT 50", (account_id,)).fetchall()
        names = self.display_names([row["actor_id"] for row in rows])
        return [{"id": row["id"], "actor_id": row["actor_id"], "actor_name": names.get(row["actor_id"], row["actor_id"]), "action": row["action"],
                 "detail": json.loads(row["detail_json"]), "created_at": row["created_at"]} for row in rows]

    def display_names(self, account_ids: list[str]) -> dict[str, str]:
        selected = sorted({value for value in account_ids if value})
        if not selected:
            return {}
        with self.connection() as db:
            placeholders = ",".join("?" for _ in selected)
            rows = db.execute(f"SELECT id,username,display_name FROM accounts WHERE id IN ({placeholders})", selected).fetchall()
        return {row["id"]: f"{row['display_name']}（{row['username']}）" for row in rows}

    def consume_attempt(self, bucket: str, limit: int, window: int = 900) -> bool:
        """Persist a bounded attempt counter; serialize increments across workers."""
        now = time.time()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM auth_attempts WHERE expires_at<=?", (now,))
            row = db.execute("SELECT attempts FROM auth_attempts WHERE bucket=?", (bucket,)).fetchone()
            if row and row["attempts"] >= limit:
                return False
            db.execute("""INSERT INTO auth_attempts VALUES (?, 1, ?)
                ON CONFLICT(bucket) DO UPDATE SET attempts=attempts+1""", (bucket, now + window))
        return True


@lru_cache
def get_account_store() -> AccountStore:
    return AccountStore(get_settings().auth_database_path)
