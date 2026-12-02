"""Browser login, public user registration and current identity."""

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.accounts import COOKIE_NAME, csrf_token, get_account_store, token_hash
from app.config import get_settings
from app.security import get_request_context

router = APIRouter(prefix="/api/auth", tags=["账号"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class RegistrationRequest(LoginRequest):
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=1, max_length=80)


class PasswordReset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=32, max_length=256)
    password: str = Field(min_length=10, max_length=128)


def _rate_limit(request: Request, kind: str, identity: str = "") -> None:
    address = request.client.host if request.client else "unknown"
    bucket = token_hash(f"{kind}:{address}:{identity.strip().lower()}")
    if not get_account_store().consume_attempt(bucket, 60 if kind == "login-ip" else 10):
        raise HTTPException(status_code=429, detail="尝试次数过多，请在 15 分钟后重试。", headers={"Retry-After": "900"})


def _start_session(request: Request, response: Response, account: dict) -> dict:
    settings = get_settings()
    store = get_account_store()
    previous = request.cookies.get(COOKIE_NAME)
    if previous:
        store.revoke_session(previous)
    try:
        token = store.create_session(account["id"], settings.auth_session_seconds, account.get("_session_version", 1))
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    response.set_cookie(COOKIE_NAME, token, max_age=settings.auth_session_seconds,
                        httponly=True, secure=settings.auth_cookie_secure, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    return {"user": {key: value for key, value in account.items() if not key.startswith("_")}, "csrf_token": csrf_token(token)}


@router.post("/register", status_code=201)
async def register(payload: RegistrationRequest, request: Request, response: Response) -> dict:
    if not get_settings().auth_allow_registration:
        raise HTTPException(status_code=403, detail="暂未开放注册，请联系管理员。")
    _rate_limit(request, "register")
    try:
        # Public registration never grants staff roles.
        account = await run_in_threadpool(get_account_store().create, payload.username,
                                         payload.password, payload.display_name, actor_id="self-registration")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _start_session(request, response, account)


@router.post("/reset-password", status_code=204)
async def reset_password(payload: PasswordReset, request: Request, response: Response):
    _rate_limit(request, "password-reset")
    try:
        await run_in_threadpool(get_account_store().reset_password, payload.token, payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.delete_cookie(COOKIE_NAME, path="/", secure=get_settings().auth_cookie_secure, httponly=True, samesite="lax")


@router.post("/login")
async def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    _rate_limit(request, "login", payload.username)
    _rate_limit(request, "login-ip")
    account = await run_in_threadpool(get_account_store().authenticate, payload.username, payload.password)
    if not account:
        raise HTTPException(status_code=401, detail="账号或密码错误，或账号已停用。")
    return _start_session(request, response, account)


@router.get("/me")
def me(request: Request, response: Response) -> dict:
    context = get_request_context()
    response.headers["Cache-Control"] = "no-store"
    return {"user": {"id": context.actor_id, "username": context.username,
                     "display_name": context.display_name, "roles": sorted(context.roles)},
            "csrf_token": csrf_token(request.cookies[COOKIE_NAME]) if context.auth_method == "session" else None}


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE_NAME)
    if token:
        get_account_store().revoke_session(token)
    response.delete_cookie(COOKIE_NAME, path="/", secure=get_settings().auth_cookie_secure,
                           httponly=True, samesite="lax")
    response.headers["Cache-Control"] = "no-store"
