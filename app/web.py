"""Browser entry point and bounded local document uploads."""

from io import BytesIO
import logging
from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import re
from typing import Annotated, Literal
from uuid import uuid4
from zipfile import ZipFile

from docx import Document
from docx.table import Table
from fastapi import APIRouter, FastAPI, File, Form, Header, HTTPException, Query, UploadFile, status as http_status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from pypdf import PdfReader
from starlette.concurrency import run_in_threadpool

from app.config import PROJECT_ROOT, get_settings
from app.accounts import get_account_store
from app.observability import METRICS
from app.rag_api import DocumentInput, Store
from app.retrieval import chunk_document
from app.jobs import JobQueue, IdempotencyConflict
from app.runtime_settings import get_runtime_policy
from app.security import API_AUTH, current_actor_id, current_workspace_id

router = APIRouter()
logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 1_000_000
MAX_EXPANDED_DOCX_BYTES = 40 * 1024 * 1024
MAX_DOCX_ENTRIES = 5_000
MAX_DOCX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_DOCX_COMPRESSION_RATIO = 100
MAX_PDF_PAGES = 2_000
SUPPORTED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
INGESTION_DIR = get_settings().ingestion_directory


def _join_text(parts) -> str:
    collected = []
    length = 0
    for part in parts:
        part = part.strip()
        if not part:
            continue
        length += len(part) + (1 if collected else 0)
        if length > MAX_TEXT_CHARS:
            raise HTTPException(status_code=413, detail="提取后的正文超过 100 万字符，请拆分文档后上传。")
        collected.append(part)
    text = "\n".join(collected)
    if not text:
        raise HTTPException(status_code=422, detail="未提取到文字。扫描件或图片 PDF 需先完成 OCR，再上传含文字的文件。")
    return text


def _safe_filename(raw_filename: str | None) -> str:
    """Normalize untrusted browser metadata; it is never used as a local path."""
    filename = (raw_filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip()
    if not filename:
        return "upload"
    filename = re.sub(r'[<>:"|?*]', "_", filename)
    return filename[:255] or "upload"


def _validate_docx_archive(content: bytes) -> None:
    """Reject malformed or expansion-heavy archives before python-docx opens them."""
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_DOCX_ENTRIES:
                raise HTTPException(status_code=413, detail="Word 文档包含过多文件，请精简后上传。")
            names: set[str] = set()
            expanded_bytes = 0
            for item in entries:
                name = item.filename.replace("\\", "/")
                path = PurePosixPath(name)
                if path.is_absolute() or ".." in path.parts or not name or name in names:
                    raise HTTPException(status_code=422, detail="Word 文档包含不安全的归档路径。")
                names.add(name)
                if item.is_dir():
                    continue
                if item.file_size > MAX_DOCX_MEMBER_BYTES:
                    raise HTTPException(status_code=413, detail="Word 文档内含过大的文件，请精简后上传。")
                expanded_bytes += item.file_size
                if expanded_bytes > MAX_EXPANDED_DOCX_BYTES:
                    raise HTTPException(status_code=413, detail="Word 文档解压后过大，请精简内容或拆分后上传。")
                if item.file_size and (not item.compress_size or item.file_size / item.compress_size > MAX_DOCX_COMPRESSION_RATIO):
                    raise HTTPException(status_code=422, detail="Word 文档压缩比例异常，已拒绝解析。")
            if not {"[Content_Types].xml", "word/document.xml"}.issubset(names):
                raise HTTPException(status_code=422, detail="文件不是有效的 Word DOCX 文档。")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail="文件不是有效的 Word DOCX 文档。") from exc


def _decode_upload_text(content: bytes) -> str:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=422, detail="文本文件编码无效，请使用 UTF-8 或 GB18030。") from exc
    if any(ord(character) < 32 and character not in "\r\n\t" for character in text):
        raise HTTPException(status_code=422, detail="文本文件包含不可读的二进制内容，请使用 UTF-8 或 GB18030 编码。")
    return text


def _validate_uploaded_content(content: bytes, extension: str) -> None:
    """Validate bytes independently from the user-controlled filename suffix."""
    if extension in {".txt", ".md"}:
        _decode_upload_text(content)
        return
    if extension == ".pdf":
        if b"%PDF-" not in content[:1024]:
            raise HTTPException(status_code=422, detail="文件内容与 PDF 扩展名不匹配。")
        return
    if extension == ".docx":
        _validate_docx_archive(content)
        return
    raise HTTPException(status_code=415, detail="仅支持 TXT、Markdown、PDF 和 DOCX 文件。")


def _docx_parts(container):
    # Keep paragraph/table order; include tables nested inside Word table cells.
    for block in container.iter_inner_content():
        if isinstance(block, Table):
            for row in block.rows:
                seen_cells = set()
                for cell in row.cells:
                    if cell._tc in seen_cells:
                        continue
                    seen_cells.add(cell._tc)
                    yield from _docx_parts(cell)
        else:
            yield block.text


def extract_pdf_pages(content: bytes) -> tuple[list[tuple[int, str]], int]:
    """Return nonempty page text with original one-based numbers and page count."""
    from app.pdf_sources import recognize_scan, scanned_page_image

    pages = []
    length = 0
    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise HTTPException(status_code=422, detail="PDF 已加密，请先移除密码保护再上传。")
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise HTTPException(status_code=413, detail="PDF 页数超过上限，请拆分后上传。")
        for number, page in enumerate(reader.pages, start=1):
            text = (page.extract_text(extraction_mode="layout", layout_mode_space_vertically=False) or "").strip()
            if not text:
                # Plain extraction can retain rotated text skipped by layout mode.
                text = (page.extract_text() or "").strip()
            if not text and page.get_contents() is not None:
                image = scanned_page_image(content, number)
                if image is not None:
                    try:
                        detected = recognize_scan(image)
                    except Exception as exc:
                        logger.warning("PDF OCR failed: %s", type(exc).__name__)
                        raise HTTPException(status_code=422, detail=f"第 {number} 页文字识别失败，请检查图片清晰度或先完成 OCR。") from exc
                    if detected is None:
                        raise HTTPException(status_code=422, detail=f"第 {number} 页为扫描图片，请启用服务端 PDF OCR 或上传含文字层的 PDF。")
                    text = detected.strip()
            if not text:
                continue
            length += len(text) + bool(pages)
            if length > MAX_TEXT_CHARS:
                raise HTTPException(status_code=413, detail="提取后的正文超过 100 万字符，请拆分文档后上传。")
            pages.append((number, text))
        if not pages:
            raise HTTPException(status_code=422, detail="未提取到文字。扫描件或图片 PDF 需先完成 OCR，再上传含文字的文件。")
        return pages, page_count
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Uploaded PDF extraction failed: %s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="PDF 解析失败，请确认文件未损坏。") from exc


def extract_text(content: bytes, extension: str) -> str:
    """Parse supplied bytes only; never write originals or follow external links."""
    try:
        if extension in {".txt", ".md"}:
            return _join_text([_decode_upload_text(content)])
        if extension == ".pdf":
            pages, _ = extract_pdf_pages(content)
            return "\n".join(text for _, text in pages)
        if extension == ".docx":
            _validate_docx_archive(content)
            return _join_text(_docx_parts(Document(BytesIO(content))))
        raise HTTPException(status_code=415, detail="仅支持 TXT、Markdown、PDF 和 DOCX 文件。")
    except HTTPException:
        raise
    except Exception as exc:
        # Third-party parser messages may contain internal paths or document text.
        logger.warning("Uploaded document extraction failed: %s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="文件解析失败。请确认文件未损坏，文本文件使用 UTF-8 或 GB18030 编码。") from exc


def _public_job(job: dict, actor_name: str | None = None) -> dict:
    """Return an ingestion job without internal payload or staging paths."""
    allowed = {
        "id", "job_id", "status", "filename", "document_id", "chunk_count",
        "error", "created_at", "updated_at", "completed_at",
        "actor_id", "parent_job_id", "kind", "attempts", "max_attempts", "started_at", "available_at",
    }
    public = {key: value for key, value in job.items() if key in allowed}
    if actor_name:
        public["actor_name"] = actor_name
    if "job_id" not in public and "id" in public:
        public["job_id"] = public.pop("id")
    if job["status"] == "failed":
        public["recovery"] = "rebuild" if job.get("kind") == "rebuild" else "reupload"
        public["upload_defaults"] = {key: value for key, value in job.get("payload", {}).items()
                                     if key in {"id", "title", "version", "population", "status", "source_url", "source_date"}}
    return public


def _job_error(exc: Exception) -> str:
    if isinstance(exc, HTTPException) and isinstance(exc.detail, str):
        return exc.detail
    if isinstance(exc, ValidationError):
        return "文档信息无效，请检查标题、版本和适用人群。"
    return "文档处理失败，请检查文件内容后重试。"


def resume_interrupted_ingestion_jobs(store) -> None:
    """Offline compatibility helper. Production API startup never executes queued work."""
    from app.worker import run_once
    while run_once(store, INGESTION_DIR):
        pass


@router.get("/", include_in_schema=False)
def homepage() -> FileResponse:
    page = STATIC_DIR / "user.html"
    if not page.is_file():
        raise HTTPException(status_code=503, detail="页面资源尚未就绪，请稍后刷新。")
    return FileResponse(page, media_type="text/html", headers={"Cache-Control": "no-cache"})


@router.get("/admin", include_in_schema=False)
def admin_homepage() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@router.get("/login", include_in_schema=False)
def login_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "login.html")


@router.get("/reset-password", include_in_schema=False)
def reset_password_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "reset-password.html")


@router.post("/api/documents/upload", tags=["资料"], status_code=http_status.HTTP_202_ACCEPTED, dependencies=API_AUTH)
async def upload_document(
    store: Store,
    file: Annotated[UploadFile, File(description="TXT、Markdown、PDF 或 DOCX，最大 10 MB")],
    title: Annotated[str | None, Form(max_length=500)] = None,
    version: Annotated[str, Form(max_length=100)] = "",
    population: Annotated[str, Form(max_length=500)] = "general",
    status: Annotated[Literal["current", "archived"], Form()] = "current",
    source_url: Annotated[str, Form(max_length=2000)] = "",
    source_date: Annotated[str, Form(max_length=50)] = "",
    document_id: Annotated[str | None, Form(max_length=500)] = None,
    retry_of: Annotated[str | None, Form(max_length=64)] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._:-]{8,128}$")] = None,
) -> dict:
    # Some browsers send a Windows path. It is display metadata, never a file path.
    filename = _safe_filename(file.filename)
    extension = Path(filename).suffix.casefold()
    try:
        if retry_of:
            previous = store.get_ingestion_job(retry_of)
            if previous is None:
                raise HTTPException(status_code=404, detail="原上传任务不存在。")
            if previous["status"] != "failed":
                raise HTTPException(status_code=409, detail="仅失败任务可以重新上传恢复。")
        if extension not in SUPPORTED_EXTENSIONS:
            raise HTTPException(status_code=415, detail="仅支持 TXT、Markdown、PDF 和 DOCX 文件。")
        if file.size is not None and file.size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="文件超过 10 MB，请拆分后上传。")
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="文件超过 10 MB，请拆分后上传。")
        if not content:
            raise HTTPException(status_code=422, detail="文件为空，请选择含文字内容的文件。")
        _validate_uploaded_content(content, extension)
        try:
            # Validate metadata before accepting the asynchronous job. The real text
            # is parsed and validated by the background worker.
            document_input = DocumentInput(
                id=document_id or None,
                title=(title or "").strip() or Path(filename).stem,
                text="pending",
                source_url=source_url,
                source_date=source_date,
                version=version,
                population=population,
                status=status,
                metadata={"filename": filename, "file_type": extension[1:]},
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="文档信息无效，请检查标题、版本和适用人群。") from exc
        workspace_id = current_workspace_id()
        original_payload = document_input.model_dump(exclude={"text"})
        fingerprint = hashlib.sha256(content + json.dumps({"document":original_payload,"retry_of":retry_of},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if idempotency_key:
            try:
                existing = JobQueue(store).find_request(idempotency_key,fingerprint,workspace_id)
            except IdempotencyConflict as exc:
                raise HTTPException(status_code=409,detail=str(exc)) from exc
            if existing:
                return _public_job(existing)
        job_id = uuid4().hex
        document_input.id = document_input.id or ("doc-" + job_id)
        previous_document = store.get_document(document_input.id)
        expected_revision = (previous_document["revision"]+":"+previous_document["status"]) if previous_document else ""
        staged_path = INGESTION_DIR / f"{job_id}{extension}"
        try:
            INGESTION_DIR.mkdir(parents=True, exist_ok=True)
            def stage_durably():
                with staged_path.open("wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            await run_in_threadpool(stage_durably)
            payload = document_input.model_dump(exclude={"text"})
            job = store.create_ingestion_job(
                job_id=job_id,
                filename=filename,
                document_id=payload.get("id"),
                payload=payload,
                workspace_id=workspace_id,
                actor_id=current_actor_id(),
                parent_job_id=retry_of,
                idempotency_key=idempotency_key,request_fingerprint=fingerprint,expected_revision=expected_revision,policy=get_runtime_policy(),
            )
            if job["job_id"] != job_id:
                staged_path.unlink(missing_ok=True)
        except IdempotencyConflict as exc:
            staged_path.unlink(missing_ok=True)
            raise HTTPException(status_code=409,detail=str(exc)) from exc
        except (OSError, ValueError) as exc:
            staged_path.unlink(missing_ok=True)
            logger.warning("Uploaded document could not be staged: %s", type(exc).__name__)
            raise HTTPException(status_code=500, detail="上传任务创建失败，请稍后重试。") from exc
        METRICS.observe_upload("accepted")
        return _public_job(job)
    finally:
        await file.close()


@router.get("/api/ingestion-jobs", tags=["资料"], dependencies=API_AUTH)
def list_ingestion_jobs(store: Store, status: Literal["", "queued", "processing", "completed", "failed"] = "",
                        q: str = Query(default="", max_length=100), page: int = Query(default=1, ge=1),
                        page_size: int = Query(default=20, ge=1, le=100)) -> dict:
    result = store.list_ingestion_jobs(status=status, query=q, page=page, page_size=page_size)
    names = get_account_store().display_names([job["actor_id"] for job in result["jobs"]])
    result["jobs"] = [_public_job(job, names.get(job["actor_id"])) for job in result["jobs"]]
    return result


@router.get("/api/ingestion-jobs/{job_id}", tags=["资料"], dependencies=API_AUTH)
def get_ingestion_job(job_id: str, store: Store) -> dict:
    job = store.get_ingestion_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="上传任务不存在。")
    names = get_account_store().display_names([job["actor_id"]])
    return _public_job(job, names.get(job["actor_id"]))


def setup_web(app: FastAPI) -> None:
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False), name="static")
