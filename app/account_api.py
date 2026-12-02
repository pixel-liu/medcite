"""Administrator account management and auditable recovery links."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.accounts import get_account_store
from app.config import get_settings
from app.security import API_AUTH, get_request_context

Role = Literal["user", "admin", "curator", "reviewer"]


def require_account_admin():
    ctx = get_request_context()
    if "admin" not in ctx.roles or ctx.workspace_id != get_settings().default_workspace_id:
        raise HTTPException(status_code=403, detail="仅服务管理员可以管理账号。")


router = APIRouter(prefix="/api/admin/accounts", tags=["账号管理"], dependencies=[*API_AUTH, Depends(require_account_admin)])


class CreateAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64)
    display_name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=10, max_length=128)
    roles: set[Role] = Field(min_length=1)


class UpdateAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    roles: set[Role] | None = Field(default=None, min_length=1)
    active: bool | None = None


@router.get("")
def list_accounts(q: str = Query(default="", max_length=100), role: Literal["", "staff", "user", "admin", "curator", "reviewer"] = "staff",
                  active: bool | None = None, page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)):
    return get_account_store().list_accounts(q, role, active, page, page_size)


@router.post("", status_code=201)
async def create_account(payload: CreateAccount):
    try:
        return await run_in_threadpool(get_account_store().create, payload.username, payload.password,
                                       payload.display_name, payload.roles, get_request_context().actor_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/{account_id}")
def update_account(account_id: str, payload: UpdateAccount):
    try:
        return get_account_store().update(account_id, actor_id=get_request_context().actor_id, **payload.model_dump(exclude_none=True))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="账号不存在。") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{account_id}/password-reset")
def issue_reset(account_id: str):
    try:
        token = get_account_store().issue_reset(account_id, get_request_context().actor_id)
        return {"reset_path": f"/reset-password#{token}", "expires_in": 1800}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="账号不存在。") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{account_id}/events")
def account_events(account_id: str):
    return {"events": get_account_store().list_events(account_id)}
