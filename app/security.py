"""Authentication, staff authorization and request-scoped identity."""

from contextvars import ContextVar
from dataclasses import dataclass
import hmac
import re
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.security import APIKeyHeader, HTTPBearer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response

from app.accounts import COOKIE_NAME, csrf_token, get_account_store
from app.config import WORKSPACE_ID_PATTERN, Settings, get_settings
from app.observability import request_id_from_header
from app.runtime_settings import get_runtime_store, request_policy

_WORKSPACE = re.compile(WORKSPACE_ID_PATTERN)
_PUBLIC_PATHS = {"/", "/login", "/reset-password", "/health", "/api/auth/login", "/api/auth/register", "/api/auth/reset-password"}
STAFF_ROLES = frozenset({"admin", "curator", "reviewer"})
# Describe the two supported methods in Swagger; validation remains in middleware.
API_AUTH = [Depends(HTTPBearer(auto_error=False)), Depends(APIKeyHeader(name="X-CSRF-Token", auto_error=False))]


@dataclass(frozen=True)
class RequestContext:
    workspace_id: str
    actor_id: str
    request_id: str
    authenticated: bool
    roles: frozenset[str] = frozenset()
    username: str = ""
    display_name: str = ""
    auth_method: str = ""


_current_context: ContextVar[RequestContext] = ContextVar(
    "request_context", default=RequestContext("default", "local-developer", "", False),
)


def get_request_context() -> RequestContext:
    return _current_context.get()


def current_workspace_id() -> str:
    return get_request_context().workspace_id


def current_actor_id() -> str:
    return get_request_context().actor_id


def is_staff() -> bool:
    return bool(get_request_context().roles & STAFF_ROLES)


def _workspace(value: str | None, default: str) -> str:
    candidate = (value or default).strip()
    if not _WORKSPACE.fullmatch(candidate):
        raise HTTPException(status_code=400, detail="工作区标识格式无效。")
    return candidate


def _allowed_roles(path: str, method: str) -> frozenset[str] | None:
    if path.startswith("/api/admin/settings"):
        return frozenset({"admin"})
    if path.startswith("/api/index") or path.startswith("/api/task-alerts"):
        return STAFF_ROLES if method in {"GET","HEAD"} else frozenset({"admin","curator"})
    if path.startswith("/api/admin/accounts"):
        return frozenset({"admin"})
    if path.startswith("/api/review-feedback"):
        return frozenset({"admin", "reviewer"})
    if path in {"/metrics", "/docs", "/openapi.json", "/redoc", "/api/chat"}:
        return frozenset({"admin"})
    if path == "/admin" or path.startswith("/api/evaluations"):
        return STAFF_ROLES
    if path == "/api/retrieve" or path.startswith("/api/ingestion-jobs"):
        return STAFF_ROLES
    if path == "/api/documents" or path.startswith("/api/documents/"):
        if path.endswith("/reviews") and method == "POST":
            return frozenset({"admin", "reviewer"})
        return STAFF_ROLES if method in {"GET", "HEAD"} else frozenset({"admin", "curator"})
    if path.endswith("/claim-reviews"):
        return frozenset({"admin", "reviewer"})
    return None


class AccessContextMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, settings: Settings | None = None):
        super().__init__(app)
        self.settings = settings

    async def dispatch(self, request: Request, call_next) -> Response:
        settings = self.settings or get_settings()
        request_id = getattr(request.state, "request_id", "") or request_id_from_header(request.headers.get("X-Request-ID"))
        headers = {"X-Request-ID": request_id, "Cache-Control": "no-store"}
        path = request.url.path.rstrip("/") or "/"
        public = path in _PUBLIC_PATHS or path.startswith("/static/")

        def denied(status: int, detail: str):
            if status == 401 and path in {"/admin", "/docs", "/redoc"}:
                return RedirectResponse(f"/login?next={path}", status_code=303, headers=headers)
            return JSONResponse(status_code=status, content={"detail": detail}, headers=headers)

        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("Origin")
            if origin:
                parsed = urlsplit(origin)
                if (parsed.scheme, parsed.netloc) != (request.url.scheme, request.url.netloc):
                    return denied(403, "请求来源无效，请从本站页面重新操作。")
            if path in {"/api/auth/login", "/api/auth/register", "/api/auth/reset-password"} and request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return denied(415, "请使用 JSON 提交登录信息。")

        actor_id, username, display_name = "", "", ""
        roles = frozenset()
        method = ""
        allowed_workspaces = {settings.default_workspace_id}
        authorization = request.headers.get("Authorization")
        if authorization:
            scheme, _, supplied = authorization.partition(" ")
            credentials = [(actor, member.token.get_secret_value(), member.workspaces, frozenset(member.roles))
                           for actor, member in settings.app_workspace_members.items()]
            if default_token := settings.app_access_token.get_secret_value().strip():
                credentials.append(("token-operator", default_token, {settings.default_workspace_id}, frozenset({"admin"})))
            credential = next((entry for entry in credentials
                               if scheme.lower() == "bearer" and hmac.compare_digest(supplied.encode(), entry[1].encode())), None)
            if credential:
                actor_id, _, allowed_workspaces, roles = credential
                username = display_name = actor_id
                method = "bearer"
        elif session_token := request.cookies.get(COOKIE_NAME):
            account = get_account_store().resolve_session(session_token)
            if account:
                actor_id, username, display_name = account["id"], account["username"], account["display_name"]
                roles = frozenset(account["roles"])
                method = "session"

        if not public and not method:
            return denied(401, "请先登录后再继续。")
        workspace_id = settings.default_workspace_id
        if not public:
            try:
                workspace_id = _workspace(request.headers.get("X-Workspace-ID"), settings.default_workspace_id)
            except HTTPException as exc:
                return denied(exc.status_code, exc.detail)
            if workspace_id not in allowed_workspaces:
                return denied(403, "无权访问该工作区。")
            permitted = _allowed_roles(path, request.method)
            if permitted is not None and not (roles & permitted):
                return denied(403, "当前账号没有此操作权限。")
            if method == "session" and request.method not in {"GET", "HEAD", "OPTIONS"}:
                if not hmac.compare_digest(request.headers.get("X-CSRF-Token", ""), csrf_token(session_token)):
                    return denied(403, "登录校验已失效，请刷新页面后重试。")

        context = RequestContext(workspace_id, actor_id or "anonymous", request_id, bool(method),
                                 roles, username, display_name, method)
        token = _current_context.set(context)
        policy_token = request_policy.set(get_runtime_store().read()) if path in {"/api/ask","/api/retrieve","/api/chat"} or (path.startswith("/api/conversations/") and path.endswith(("/messages","/messages/stream"))) else None
        request.state.request_context = context
        try:
            response = await call_next(request)
        finally:
            _current_context.reset(token)
            if policy_token is not None:
                request_policy.reset(policy_token)
        response.headers["X-Request-ID"] = request_id
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        if path not in {"/docs", "/redoc"}:
            response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response
