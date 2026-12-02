"""Document and grounded educational Q&A endpoints."""

from base64 import b64encode
from dataclasses import asdict
from functools import lru_cache
import json
import logging
from time import perf_counter
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from openai import APIError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from starlette.concurrency import run_in_threadpool

from app.config import PROJECT_ROOT
from app.runtime_settings import get_effective_settings as get_settings, get_runtime_policy, get_configuration_snapshot
from app.conversations import ConversationStore
from app.evaluation_reports import get_report as get_evaluation_report, list_reports as list_evaluation_reports
from app.grounding import generate_grounded_answer
from app.models import ModelNotConfiguredError
from app.observability import METRICS
from app.retrieval import DocumentRevisionConflict, DocumentStore, PDF_METADATA_KEY
from app.security import API_AUTH, get_request_context, is_staff
from app.semantic_retrieval import build_retrieval_providers

router = APIRouter(dependencies=API_AUTH)
logger = logging.getLogger(__name__)
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class DocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ShortText | None = None
    title: ShortText
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1_000_000)]
    source_url: str = Field(default="", max_length=2000)
    source_date: str = Field(default="", max_length=50)
    version: str = Field(default="", max_length=100)
    population: ShortText = "general"
    status: Literal["current", "archived"] = "current"
    medical_review: Literal["pending"] | None = None
    metadata: dict = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_addressable_id(cls, value: str | None) -> str | None:
        if value and any(part in {".", ".."} for part in value.replace("\\", "/").split("/")):
            raise ValueError("资料 ID 不能包含独立的 . 或 .. 路径段")
        return value


class RetrievalFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: ShortText | None = None
    version: str | None = Field(default=None, max_length=100)
    population: ShortText | None = None
    status: Literal["current", "archived"] = "current"
    medical_review: Literal["pending", "approved", "rejected", "not_applicable"] | None = None


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    top_k: int = Field(default_factory=lambda:get_runtime_policy().retrieval_top_k, ge=1, le=20)
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)


class ConversationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", max_length=500)


class ConversationMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    top_k: int = Field(default_factory=lambda:get_runtime_policy().retrieval_top_k, ge=1, le=20)
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)


class DocumentReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["approved", "rejected"]
    reviewer: ShortText | None = None
    notes: str = Field(default="", max_length=4_000)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class ClaimReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_index: int = Field(ge=0)
    support: Literal["supported", "unsupported"]
    reviewer: ShortText | None = None
    notes: str = Field(default="", max_length=4_000)


@lru_cache
def get_document_store() -> DocumentStore:
    settings = get_settings()
    store_path = settings.documents_database_path
    cache_path = store_path.with_suffix(".embeddings.db")
    return DocumentStore(store_path, **build_retrieval_providers(settings, cache_path=cache_path))


Store = Annotated[DocumentStore, Depends(get_document_store)]


def get_conversation_store(store: Store) -> ConversationStore:
    return ConversationStore(store.path)


Conversation = Annotated[ConversationStore, Depends(get_conversation_store)]


async def _answer_from_sources(question: str, sources: list[dict]) -> dict:
    started = perf_counter()
    try:
        result = await generate_grounded_answer(question, sources)
    except ModelNotConfiguredError as exc:
        METRICS.observe_model(perf_counter() - started, "not_configured")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except APIError as exc:
        METRICS.observe_model(perf_counter() - started, "error")
        logger.warning("Grounded model request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="模型调用失败，请检查密钥、网络和模型名称。") from exc
    METRICS.observe_model(perf_counter() - started)
    return {**asdict(result), "sources": sources}


def _search(store: DocumentStore, question: str, top_k: int, filters: dict, *, diagnostics: dict | None = None) -> list[dict]:
    started = perf_counter()
    try:
        sources = store.search(question, top_k, filters, diagnostics=diagnostics)
    except Exception:
        METRICS.observe_retrieval(0, perf_counter() - started, "error")
        raise
    elapsed = perf_counter() - started
    METRICS.observe_retrieval(len(sources), elapsed)
    if diagnostics is not None:
        diagnostics["latency_ms"] = round(elapsed * 1000, 2)
    return sources


def _answer_filters(filters: RetrievalFilters) -> dict:
    selected = filters.model_dump(exclude_none=True)
    if not is_staff():
        selected["status"] = "current"
        selected["medical_review"] = "approved"
    elif get_settings().require_approved_medical_sources:
        selected["medical_review"] = "approved"
    return selected


def _reviewer_identity(legacy_reviewer: str | None) -> str:
    context = get_request_context()
    if context.authenticated:
        return context.actor_id
    return legacy_reviewer or context.actor_id


def _conversation_or_404(conversation_id: str, conversations: ConversationStore) -> dict:
    conversation = conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在。")
    return conversation


def _assistant_metadata(answer: dict, filters: RetrievalFilters, top_k: int) -> dict:
    return {
        "filters": _answer_filters(filters),
        "top_k": top_k,
        "configuration": {"revision":get_configuration_snapshot()["revision"],"model":get_runtime_policy().deepseek_model},
        **{key: answer[key] for key in ("citation_ids", "citation_check", "refused", "reason", "claims") if key in answer},
    }


async def _persisted_conversation_answer(
    conversation_id: str,
    request: ConversationMessageRequest,
    store: DocumentStore,
    conversations: ConversationStore,
    sources: list[dict] | None = None,
) -> dict:
    if sources is None:
        sources = await run_in_threadpool(_search, store, request.message, request.top_k, _answer_filters(request.filters))
    answer = await _answer_from_sources(request.message, sources)
    try:
        message = conversations.add_turn(
            conversation_id,
            user_content=request.message,
            assistant_content=answer["answer"],
            user_metadata={"filters": _answer_filters(request.filters), "top_k": request.top_k},
            assistant_sources=sources,
            assistant_metadata=_assistant_metadata(answer, request.filters, request.top_k),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在。") from exc
    return {"conversation_id": conversation_id, "message": message, **answer}


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _document_view(document):
    metadata = dict(document["metadata"])
    pdf = metadata.pop(PDF_METADATA_KEY, None)
    view = {**document, "metadata": metadata}
    if pdf:
        view["pdf"] = {key: pdf[key] for key in ("asset", "page_count")}
    return view


@router.post("/api/documents", tags=["资料"])
def upsert_document(request: DocumentInput, store: Store) -> dict:
    """Create or fully replace a document by ID; old chunks disappear immediately."""
    try:
        return _document_view(store.upsert(request.model_dump()))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/documents", tags=["资料"])
def list_documents(store: Store) -> dict:
    return {"documents": [_document_view(document) for document in store.list_documents()]}


@router.get("/api/documents/{document_id:path}/fragments", tags=["资料"])
def list_document_fragments(document_id: str, store: Store) -> dict:
    result = store.document_fragments(document_id)
    if result is None:
        raise HTTPException(status_code=404, detail="资料不存在。")
    document, chunks = result
    view = _document_view(document)
    return {"revision": view["revision"], "pdf": view.get("pdf"), "chunks": chunks}


class PDFPageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str = Field(min_length=1, max_length=500)
    asset: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(ge=1, le=2000)
    chunk_id: str = Field(default="", max_length=560)
    quote: str = Field(default="", max_length=1200)


@router.post("/api/source-pdf/page", tags=["引用"])
def source_pdf_page(request: PDFPageRequest, store: Store) -> dict:
    from app.pdf_preview import render_pdf_page

    source = store.pdf_page_source(request.document_id, request.asset, request.page, request.chunk_id, approved_only=not is_staff())
    if source is None:
        raise HTTPException(status_code=404, detail="此版本的 PDF 原页不可用，请查看引用中的摘录。")
    content, fragment_text = source
    evidence = request.quote if request.quote and request.quote in fragment_text else fragment_text
    try:
        preview, rectangles = render_pdf_page(content, request.page, evidence)
    except Exception as exc:
        logger.warning("PDF preview failed: %s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="无法预览 PDF 原页，请查看解析片段。") from exc
    return {"page": request.page, "image": b64encode(preview).decode("ascii"), "highlight": rectangles}


@router.get("/api/evaluations", tags=["检索评估"])
def list_evaluations() -> dict:
    """List local benchmark snapshots without exposing their full source content."""
    return {"reports": list_evaluation_reports()}


@router.get("/api/evaluations/{report_id}", tags=["检索评估"])
def get_evaluation(report_id: str) -> dict:
    try:
        report = get_evaluation_report(report_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="评估报告不存在") from exc
    if report is None:
        raise HTTPException(status_code=404, detail="评估报告不存在")
    return report


@router.delete("/api/documents/{document_id:path}", tags=["资料"])
def delete_document(document_id: str, store: Store) -> dict:
    if not store.delete(document_id):
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"deleted": True, "document_id": document_id}


@router.get("/api/documents/{document_id:path}/reviews", tags=["医学审核"])
def list_document_reviews(document_id: str, store: Store) -> dict:
    return {"reviews": store.list_document_reviews(document_id)}


@router.post("/api/documents/{document_id:path}/reviews", tags=["医学审核"])
def review_document(document_id: str, request: DocumentReviewRequest, store: Store) -> dict:
    try:
        return _document_view(store.review_document(
            document_id, request.status, _reviewer_identity(request.reviewer), request.notes,
            expected_revision=request.revision,
        ))
    except DocumentRevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="文档不存在") from exc


@router.post("/api/retrieve", tags=["检索评估"])
def retrieve(request: AskRequest, store: Store, include_diagnostics: bool = False) -> dict:
    """Inspect retrieval separately from answer generation and without a model key."""
    filters = request.filters.model_dump(exclude_none=True)
    if not include_diagnostics:
        return {"sources": _search(store, request.question, request.top_k, filters)}
    diagnostics = {}
    sources = _search(store, request.question, request.top_k, filters, diagnostics=diagnostics)
    return {"sources": sources, "diagnostics": {**diagnostics, "filters": filters, "top_k": request.top_k}}


@router.post("/api/ask", tags=["科普问答"])
async def ask(request: AskRequest, store: Store) -> dict:
    """Explain supplied references; does not provide personal diagnosis or prescriptions."""
    sources = await run_in_threadpool(_search, store, request.question, request.top_k, _answer_filters(request.filters))
    return await _answer_from_sources(request.question, sources)


@router.post("/api/conversations", tags=["会话"])
def create_conversation(request: ConversationCreateRequest, conversations: Conversation) -> dict:
    return conversations.create(request.title)


@router.get("/api/conversations", tags=["会话"])
def list_conversations(conversations: Conversation) -> dict:
    return {"conversations": conversations.list()}


@router.get("/api/conversations/{conversation_id}", tags=["会话"])
def get_conversation(conversation_id: str, conversations: Conversation) -> dict:
    return _conversation_or_404(conversation_id, conversations)


@router.post("/api/conversations/{conversation_id}/messages/{message_id}/claim-reviews", tags=["引用审核"])
def review_claim(
    conversation_id: str,
    message_id: str,
    request: ClaimReviewRequest,
    conversations: Conversation,
) -> dict:
    try:
        return conversations.review_claim(
            conversation_id,
            message_id,
            request.claim_index,
            request.support,
            _reviewer_identity(request.reviewer),
            request.notes,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话或助手消息不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/conversations/{conversation_id}/messages", tags=["会话"])
async def create_conversation_message(
    conversation_id: str,
    request: ConversationMessageRequest,
    store: Store,
    conversations: Conversation,
) -> dict:
    _conversation_or_404(conversation_id, conversations)
    return await _persisted_conversation_answer(conversation_id, request, store, conversations)


@router.post("/api/conversations/{conversation_id}/messages/stream", tags=["会话"])
async def stream_conversation_message(
    conversation_id: str,
    request: ConversationMessageRequest,
    store: Store,
    conversations: Conversation,
) -> StreamingResponse:
    _conversation_or_404(conversation_id, conversations)

    async def events():
        yield _sse("retrieval_started", {"conversation_id": conversation_id})
        try:
            sources = await run_in_threadpool(_search, store, request.message, request.top_k, _answer_filters(request.filters))
            yield _sse("sources_ready", {"conversation_id": conversation_id, "sources": sources})
            response = await _persisted_conversation_answer(
                conversation_id, request, store, conversations, sources
            )
            yield _sse("final", response)
            yield _sse("completed", {"conversation_id": conversation_id, "status": "completed"})
        except HTTPException as exc:
            yield _sse("error", {"status_code": exc.status_code, "detail": exc.detail})
            yield _sse("completed", {"conversation_id": conversation_id, "status": "failed"})
        except Exception:
            logger.exception("Conversation streaming failed")
            yield _sse("error", {"status_code": 500, "detail": "会话处理失败，请稍后重试。"})
            yield _sse("completed", {"conversation_id": conversation_id, "status": "failed"})

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
