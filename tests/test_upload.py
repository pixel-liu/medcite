from base64 import b64decode
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
import pytest

from app import web
from app.accounts import get_account_store
from app.worker import run_once
from app.main import app
from app.rag_api import get_document_store
from app.retrieval import DocumentStore


@pytest.fixture
def store(tmp_path):
    return DocumentStore(tmp_path / "documents.db")


@pytest.fixture
def client(store):
    app.dependency_overrides[get_document_store] = lambda: store
    with TestClient(app, headers={"Authorization": "Bearer offline-tests-only"}) as client:
        yield client
    app.dependency_overrides.pop(get_document_store, None)


def pdf_bytes(text: str | None) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=200)
    if text:
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
        })
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 30 100 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def upload_and_wait(client, *, files, data=None):
    response = client.post("/api/documents/upload", files=files, data=data or {})
    assert response.status_code == 202
    accepted = response.json()
    assert accepted["job_id"]
    run_once(app.dependency_overrides[get_document_store](), web.INGESTION_DIR)
    status_response = client.get(f"/api/ingestion-jobs/{accepted['job_id']}")
    assert status_response.status_code == 200
    return accepted, status_response.json()


@pytest.mark.parametrize("filename,encoding", [("科普.txt", "utf-8-sig"), ("资料.MD", "gb18030")])
def test_text_upload_preserves_content_and_metadata(client, store, filename, encoding):
    text = "流感资料：规律洗手、通风。\n这是一段科普资料。"
    accepted, job = upload_and_wait(client, files={"file": (filename, text.encode(encoding), "text/plain")}, data={
        "version": "2026", "population": "adults", "source_url": "https://example.org/source", "source_date": "2026-10-24",
    })
    assert accepted["status"] == "queued"
    assert job["status"] == "completed"
    assert job["filename"] == filename
    assert job["chunk_count"] == 1
    result = store.list_documents()[0]
    assert result["title"] == filename.rsplit(".", 1)[0]
    assert result["text"] == text
    assert result["population"] == "adults"
    assert result["version"] == "2026"
    assert result["source_date"] == "2026-10-24"
    assert DocumentStore(store.path).list_documents() == [result]
    assert store.search("流感")[0]["document_id"] == result["id"]


def test_docx_upload_extracts_actual_paragraphs_and_tables_in_order(client):
    document = Document()
    document.add_paragraph("介绍：这是第一段资料。")
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "表格：适用人群为成人。"
    document.add_paragraph("结尾：这是最后一段资料。")
    output = BytesIO()
    document.save(output)
    _, job = upload_and_wait(client, files={"file": ("guide.docx", output.getvalue())})
    assert job["status"] == "completed"
    documents = client.get("/api/documents").json()["documents"]
    assert documents[0]["text"] == "介绍：这是第一段资料。\n表格：适用人群为成人。\n结尾：这是最后一段资料。"


def test_pdf_upload_extracts_actual_text(client):
    _, job = upload_and_wait(client, files={"file": ("reference.pdf", pdf_bytes("Reviewed educational content."))})
    assert job["status"] == "completed"
    documents = client.get("/api/documents").json()["documents"]
    assert documents[0]["text"] == "Reviewed educational content."


def test_pdf_citation_keeps_physical_page_and_respects_review(client, store):
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(pdf_bytes("Orientation for readers."))))
    writer.add_blank_page(width=300, height=200)
    writer.append(PdfReader(BytesIO(pdf_bytes("Verified source passage for a page citation."))))
    output = BytesIO()
    writer.write(output)
    _, job = upload_and_wait(client, files={"file": ("reviewed.pdf", output.getvalue())},
                             data={"document_id": "source-with-pages"})
    assert job["status"] == "completed"
    record = client.get("/api/documents").json()["documents"][0]
    assert record["pdf"]["page_count"] == 3
    fragments = client.get("/api/documents/source-with-pages/fragments").json()["chunks"]
    assert [chunk["metadata"]["pdf"]["page"] for chunk in fragments] == [1, 3]
    fragment = store.search("Verified source passage")[0]
    assert fragment["metadata"]["pdf"]["page"] == 3
    payload = {**fragment["metadata"]["pdf"], "document_id": fragment["document_id"],
               "chunk_id": fragment["chunk_id"], "quote": "Verified source passage"}
    preview = client.post("/api/source-pdf/page", json=payload)
    assert preview.status_code == 200
    assert b64decode(preview.json()["image"]).startswith(b"\x89PNG")
    assert preview.json()["highlight"]
    assert client.post("/api/source-pdf/page", json={**payload, "page": 2}).json()["highlight"] == []

    account = get_account_store()
    account.create("pdf-reader", "pdf-fixture-reader-password", "Reader", ["user"])
    with TestClient(app) as reader:
        login = reader.post("/api/auth/login", json={"username": "pdf-reader", "password": "pdf-fixture-reader-password"})
        reader.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        assert reader.post("/api/source-pdf/page", json=payload).status_code == 404
        assert reader.get("/api/documents/source-with-pages/fragments").status_code == 403
        reviewed = client.post("/api/documents/source-with-pages/reviews",
                               json={"status": "approved", "revision": record["revision"]})
        assert reviewed.status_code == 200
        assert reader.post("/api/source-pdf/page", json=payload).status_code == 200
        details = {"id": record["id"], "title": record["title"], "text": record["text"]}
        assert client.post("/api/documents", json={**details, "status": "archived"}).json()["pdf"] == record["pdf"]
        assert reader.post("/api/source-pdf/page", json=payload).status_code == 404
        assert client.post("/api/source-pdf/page", json=payload).status_code == 200
        modified = client.post("/api/documents", json={**details, "text": "Replaced with different text."})
        assert "pdf" not in modified.json()
        assert client.post("/api/source-pdf/page", json=payload).status_code == 404


def test_upload_replacement_and_archiving_take_effect_in_retrieval(client, store):
    _, first = upload_and_wait(client, files={"file": ("old.txt", b"OLDREFERENCE")}, data={"document_id": "fixed-id"})
    assert first["status"] == "completed"
    _, second = upload_and_wait(client, files={"file": ("new.txt", b"NEWREFERENCE")}, data={
        "document_id": "fixed-id", "title": "New title", "status": "archived", "version": "new",
    })
    assert second["status"] == "completed"
    assert len(store.list_documents()) == 1
    assert store.search("OLDREFERENCE", filters={"status": "archived"}) == []
    assert store.search("NEWREFERENCE") == []
    assert store.search("NEWREFERENCE", filters={"status": "archived"})[0]["version"] == "new"


def test_upload_replacement_invalidates_medical_approval(client, store):
    _, first = upload_and_wait(client, files={"file": ("guide.txt", b"OLDREFERENCE")}, data={"document_id": "guide"})
    assert first["status"] == "completed"
    store.review_document("guide", "approved", "Reviewer")
    _, replacement = upload_and_wait(client, files={"file": ("guide.txt", b"NEWREFERENCE")}, data={"document_id": "guide"})
    assert replacement["status"] == "completed"
    assert store.list_documents()[0]["medical_review"] == "pending"
    assert store.search("NEWREFERENCE", filters={"medical_review": "approved"}) == []
    assert store.list_document_reviews("guide")[0]["is_current"] is False


@pytest.mark.parametrize("filename,content,status", [
    ("legacy.doc", b"legacy word", 415),
    ("empty.txt", b"", 422),
])
def test_invalid_uploads_are_rejected_without_persisting(client, store, filename, content, status):
    response = client.post("/api/documents/upload", files={"file": (filename, content)})
    assert response.status_code == status
    assert isinstance(response.json()["detail"], str)
    assert "Traceback" not in response.text
    assert store.list_documents() == []


@pytest.mark.parametrize("filename,content", [
    ("spaces.md", b"  \n  "),
    ("scan.pdf", pdf_bytes(None)),
])
def test_parse_failures_are_reported_by_job_without_persisting(client, store, filename, content):
    _, job = upload_and_wait(client, files={"file": (filename, content)})
    assert job["status"] == "failed"
    assert isinstance(job["error"], str)
    assert "Traceback" not in job["error"]
    assert store.list_documents() == []


def test_binary_text_is_rejected_before_staging_or_creating_a_job(client, store, tmp_path, monkeypatch):
    staging = tmp_path / "ingestion"
    monkeypatch.setattr(web, "INGESTION_DIR", staging)
    response = client.post("/api/documents/upload", files={"file": ("binary.txt", b"\x00\x01\x02")})
    assert response.status_code == 422
    assert "二进制" in response.json()["detail"]
    assert not staging.exists()
    with store._connection() as connection:
        assert connection.execute("SELECT count(*) FROM ingestion_jobs").fetchone()[0] == 0
    assert store.list_documents() == []


def test_size_limits_and_pathlike_filename(client, store, monkeypatch):
    monkeypatch.setattr(web, "MAX_UPLOAD_BYTES", 10)
    response = client.post("/api/documents/upload", files={"file": ("oversize.txt", b"a" * 11)})
    assert response.status_code == 413
    assert store.list_documents() == []
    monkeypatch.setattr(web, "MAX_UPLOAD_BYTES", 1000)
    monkeypatch.setattr(web, "MAX_TEXT_CHARS", 5)
    _, job = upload_and_wait(client, files={"file": ("too-long.txt", b"a" * 6)})
    assert job["status"] == "failed"
    assert store.list_documents() == []
    _, job = upload_and_wait(client, files={"file": ("C:\\private\\notes.txt", b"notes")})
    assert job["status"] == "completed"
    assert job["filename"] == "notes.txt"
    assert store.list_documents()[0]["metadata"]["filename"] == "notes.txt"


def test_staged_upload_is_removed_after_background_processing(client, tmp_path, monkeypatch):
    staging = tmp_path / "ingestion"
    monkeypatch.setattr(web, "INGESTION_DIR", staging)
    _, job = upload_and_wait(client, files={"file": ("ok.txt", b"INDEXEDCONTENT")})
    assert job["status"] == "completed"
    assert list(staging.iterdir()) == []


def test_interrupted_upload_is_resumed_from_staged_file(store, tmp_path, monkeypatch):
    staging = tmp_path / "ingestion"
    monkeypatch.setattr(web, "INGESTION_DIR", staging)
    staging.mkdir()
    job_id = "recovery-job"
    (staging / f"{job_id}.txt").write_text("恢复后的资料正文", encoding="utf-8")
    store.create_ingestion_job(
        job_id=job_id,
        filename="recover.txt",
        document_id="recovered",
        payload={
            "id": "recovered",
            "title": "恢复资料",
            "version": "",
            "population": "general",
            "status": "current",
            "source_url": "",
            "source_date": "",
            "metadata": {"filename": "recover.txt", "file_type": "txt"},
        },
    )

    web.resume_interrupted_ingestion_jobs(store)

    assert store.get_ingestion_job(job_id)["status"] == "completed"
    assert store.list_documents()[0]["text"] == "恢复后的资料正文"
    assert list(staging.iterdir()) == []


def test_missing_staged_upload_is_marked_failed_on_recovery(store, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "INGESTION_DIR", tmp_path / "ingestion")
    store.create_ingestion_job(
        job_id="missing-stage",
        filename="missing.txt",
        document_id="missing",
        payload={"metadata": {"file_type": "txt"}},
    )

    web.resume_interrupted_ingestion_jobs(store)

    job = store.get_ingestion_job("missing-stage")
    assert job["status"] == "failed"
    assert "找不到暂存文件" in job["error"]


def test_mismatched_file_signatures_are_rejected_before_staging(client, store):
    response = client.post("/api/documents/upload", files={"file": ("fake.pdf", b"not a PDF")})
    assert response.status_code == 422
    assert "内容与 PDF 扩展名不匹配" in response.json()["detail"]
    assert store.list_documents() == []


def test_docx_archive_rejects_path_traversal_and_zip_bomb_shape():
    traversal = BytesIO()
    with ZipFile(traversal, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
        archive.writestr("../../escape", "x")
    with pytest.raises(web.HTTPException, match="不安全的归档路径"):
        web._validate_docx_archive(traversal.getvalue())

    bomb = BytesIO()
    with ZipFile(bomb, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", b"A" * 300_000)
    with pytest.raises(web.HTTPException, match="压缩比例异常"):
        web._validate_docx_archive(bomb.getvalue())


def test_pdf_page_limit_is_enforced_before_text_extraction(monkeypatch):
    class TooManyPages:
        is_encrypted = False
        pages = [object()] * (web.MAX_PDF_PAGES + 1)

    monkeypatch.setattr(web, "PdfReader", lambda _content: TooManyPages())
    with pytest.raises(web.HTTPException) as error:
        web.extract_text(b"%PDF-1.7", ".pdf")
    assert error.value.status_code == 413


def test_pdf_page_text_retains_one_based_numbers_across_blank_pages():
    from pypdf import PdfReader

    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(pdf_bytes("First leaf"))))
    writer.add_blank_page(width=300, height=200)
    writer.append(PdfReader(BytesIO(pdf_bytes("Third leaf"))))
    file = BytesIO()
    writer.write(file)

    assert web.extract_pdf_pages(file.getvalue()) == ([(1, "First leaf"), (3, "Third leaf")], 3)


def test_pdf_mixed_scan_requires_ocr_instead_of_dropping_the_page(monkeypatch):
    from PIL import Image
    from pypdf import PdfReader
    from app import pdf_sources

    scan = BytesIO()
    Image.new("RGB", (120, 200), "white").save(scan, format="PDF")
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(pdf_bytes("Selectable text"))))
    writer.append(PdfReader(BytesIO(scan.getvalue())))
    file = BytesIO()
    writer.write(file)

    monkeypatch.setattr(pdf_sources, "recognize_scan", lambda image: None)
    with pytest.raises(web.HTTPException, match="第 2 页为扫描图片"):
        web.extract_pdf_pages(file.getvalue())

    monkeypatch.setattr(pdf_sources, "recognize_scan", lambda image: "Scanned text")
    assert web.extract_pdf_pages(file.getvalue()) == ([(1, "Selectable text"), (2, "Scanned text")], 2)


def test_homepage_is_served_as_html(client, tmp_path, monkeypatch):
    (tmp_path / "user.html").write_text("<!doctype html><title>Test front page</title>", encoding="utf-8")
    monkeypatch.setattr(web, "STATIC_DIR", tmp_path)
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Test front page" in response.text
