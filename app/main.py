from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from starlette.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api import router
from app.auth import router as auth_router
from app.account_api import router as account_router
from app.feedback_api import router as feedback_router
from app.system_api import router as system_router
from app.observability import METRICS, ObservabilityMiddleware, metrics_response
from app.rag_api import get_document_store, router as rag_router
from app.security import AccessContextMiddleware
from app.web import setup_web


@asynccontextmanager
async def lifespan(app: FastAPI):
    provider = app.dependency_overrides.get(get_document_store, get_document_store)
    await run_in_threadpool(provider)
    yield

app = FastAPI(
    title="MedCite",
    description="医疗资料管理与带引用的知识问答服务。",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(AccessContextMiddleware)
app.add_middleware(ObservabilityMiddleware, metrics=METRICS)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Credential payloads must not be echoed in validation errors either.
    if request.url.path.startswith("/api/admin/settings"):
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]})
    return await request_validation_exception_handler(request, exc)


@app.get("/metrics", include_in_schema=False)
def metrics_endpoint():
    return metrics_response(METRICS)


app.include_router(router)
app.include_router(auth_router)
app.include_router(account_router)
app.include_router(feedback_router)
app.include_router(system_router)
app.include_router(rag_router)
setup_web(app)
