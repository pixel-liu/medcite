"""System settings, index rebuilds and persistent task failure notifications."""

import hashlib
import asyncio
from time import perf_counter
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError

from app.config import get_settings
from app.accounts import get_account_store
from app.jobs import JobQueue, IdempotencyConflict
from app.rag_api import Store
from app.runtime_settings import RuntimePolicy, SettingsConflict, default_policy, get_runtime_policy, get_runtime_store, index_policy_hash
from app.security import API_AUTH, get_request_context
from app.web import _public_job
from app.models import create_model, ModelNotConfiguredError

router = APIRouter(tags=["系统运行管理"],dependencies=API_AUTH)


def system_admin():
    context = get_request_context()
    if "admin" not in context.roles or context.workspace_id != get_settings().default_workspace_id:
        raise HTTPException(status_code=403,detail="仅服务管理员可以修改或查看系统设置。")


class ModelCredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_api_key: SecretStr | None = None

    @field_validator("model_api_key")
    @classmethod
    def validate_key(cls, value):
        if value is not None:
            key = value.get_secret_value().strip()
            if not key or len(key) > 4096 or any(c.isspace() or not c.isascii() or not c.isprintable() for c in key):
                raise ValueError("API Key 不能为空、包含空白或特殊字符，且长度不能超过 4096。")
            return SecretStr(key)
        return value


class SettingsUpdate(ModelCredentialInput):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    values: RuntimePolicy


class ModelConnectionTest(ModelCredentialInput):
    deepseek_model: str = Field(default="deepseek-chat", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
    model_timeout_seconds: float = Field(default=30, ge=5, le=300)


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)


def settings_view(store):
    saved = get_runtime_store().read()
    history = get_runtime_store().history()
    names = get_account_store().display_names([saved["updated_by"],*[event["actor_id"] for event in history]])
    return {**saved,"defaults":default_policy().model_dump(),
            "updated_by_name":names.get(saved["updated_by"]),
            "model_key_configured":bool(get_runtime_store().model_key().get_secret_value().strip()),
            "index":store.index_status(),"worker":JobQueue(store).status(),"history":[{**event,"actor_name":names.get(event["actor_id"],event["actor_id"])} for event in history]}


@router.get("/api/admin/settings",dependencies=[Depends(system_admin)])
def read_settings(store: Store):
    return settings_view(store)


@router.put("/api/admin/settings",dependencies=[Depends(system_admin)])
def save_settings(payload: SettingsUpdate, store: Store):
    try:
        get_runtime_store().save(payload.revision,payload.values,get_request_context().actor_id,model_key=payload.model_api_key)
    except SettingsConflict as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    return settings_view(store)


@router.post("/api/admin/settings/test-connection",dependencies=[Depends(system_admin)])
async def test_model_connection(payload: ModelConnectionTest):
    settings = get_settings().model_copy(update={
        "deepseek_api_key": payload.model_api_key or get_runtime_store().model_key(),
        "deepseek_model": payload.deepseek_model,
        "model_timeout_seconds": min(payload.model_timeout_seconds, 30),
    })
    started = perf_counter()
    try:
        model = create_model(settings, max_retries=0)
        async with asyncio.timeout(settings.model_timeout_seconds):
            await model.ainvoke("Reply OK.", max_tokens=8)
    except ModelNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail="请先填写模型 API Key，再测试连接。") from exc
    except (APITimeoutError, TimeoutError) as exc:
        raise HTTPException(status_code=504, detail="模型连接超时，请检查网络后重试（测试最多等待 30 秒）。") from exc
    except APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="无法连接模型服务，请检查服务器网络后重试。") from exc
    except APIStatusError as exc:
        message = {401:"API Key 无效，请检查后重试。",403:"API Key 无权访问该模型。",402:"模型账户余额不足，请充值后重试。",429:"模型服务请求受限，请检查配额或稍后重试。",400:"模型请求无效，请检查模型名称。",404:"模型不存在，请检查模型名称。"}.get(exc.status_code,"模型服务暂时不可用，请稍后重试。")
        raise HTTPException(status_code=502, detail=message) from exc
    except APIError as exc:
        raise HTTPException(status_code=502, detail="模型服务响应异常，请稍后重试。") from exc
    return {"ok": True, "model": payload.deepseek_model, "latency_ms": round((perf_counter()-started)*1000)}


@router.post("/api/admin/settings/reset",dependencies=[Depends(system_admin)])
def reset_settings(payload: Revision, store: Store):
    try:
        get_runtime_store().save(payload.revision,get_runtime_policy(),get_request_context().actor_id,reset=True)
    except SettingsConflict as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    return settings_view(store)


@router.get("/api/index/status")
def index_status(store: Store):
    return {"index":store.index_status(),"worker":JobQueue(store).status()}


@router.post("/api/index/rebuild",status_code=202)
def rebuild_index(store: Store, idempotency_key: Annotated[str,Header(alias="Idempotency-Key",pattern=r"^[A-Za-z0-9._:-]{8,128}$")]):
    policy = get_runtime_policy()
    fingerprint = hashlib.sha256(("rebuild:"+index_policy_hash(policy)).encode()).hexdigest()
    try:
        job = JobQueue(store).enqueue(job_id=uuid4().hex,filename="工作空间索引重建",document_id=None,payload={},
                    actor_id=get_request_context().actor_id,kind="rebuild",idempotency_key=idempotency_key,request_fingerprint=fingerprint,policy=policy)
    except IdempotencyConflict as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc
    return _public_job(job)


@router.get("/api/task-alerts")
def task_alerts(store: Store):
    return {"alerts":JobQueue(store).alerts(),"worker":JobQueue(store).status()}


@router.post("/api/task-alerts/{job_id}/acknowledge",status_code=204)
def acknowledge_alert(job_id: str, store: Store):
    try:
        JobQueue(store).acknowledge(job_id,get_request_context().actor_id)
    except KeyError as exc:
        raise HTTPException(status_code=404,detail="告警不存在。") from exc
