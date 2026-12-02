"""Independent local worker: python -m app.worker [--once]. No model calls."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import logging
import os
from pathlib import Path
import signal
import sqlite3
from threading import Event
import time
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from app.config import get_settings
from app.jobs import JobQueue, LeaseLost
from app.retrieval import DocumentRevisionConflict, DocumentStore
from app.runtime_settings import get_runtime_policy, get_runtime_store

logger = logging.getLogger(__name__)


def staged_input(job, directory):
    extension = "." + str((job["payload"].get("metadata") or {}).get("file_type", ""))
    from app.web import SUPPORTED_EXTENSIONS
    if extension not in SUPPORTED_EXTENSIONS or not job["job_id"] or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for c in job["job_id"]):
        return None
    return Path(directory) / (job["job_id"] + extension)


def process_job(store, job, directory=None):
    from app.rag_api import DocumentInput
    from app.web import extract_text, _job_error
    queue = JobQueue(store)
    path = staged_input(job, directory or get_settings().ingestion_directory) if job["kind"] == "ingestion" else None
    terminal = False
    try:
        if job["kind"] == "rebuild":
            queue.complete(job)
        else:
            if path is None or not path.is_file():
                raise HTTPException(status_code=422, detail="上传中断后找不到暂存文件，请重新上传。")
            content = path.read_bytes()
            if path.suffix == ".pdf":
                from app.web import extract_pdf_pages
                pages, page_count = extract_pdf_pages(content)
                spans = []
                offset = 0
                for number, page_text in pages:
                    spans.append((number, offset, offset + len(page_text)))
                    offset += len(page_text) + 1
                text = "\n".join(page_text for _, page_text in pages)
                pdf_metadata = {"asset": sha256(content).hexdigest(), "page_count": page_count, "pages": spans}
            else:
                text = extract_text(content, path.suffix)
                pdf_metadata = None
            payload = dict(job["payload"])
            payload["id"] = payload.get("id") or job["document_id"] or ("doc-" + job["job_id"])
            document = DocumentInput(text=text, **payload).model_dump()
            queue.complete(job, document, original_pdf=content if pdf_metadata else None, pdf_metadata=pdf_metadata)
        terminal = True
    except LeaseLost:
        logger.info("Discarded work after its lease was lost")
    except (HTTPException, ValidationError, DocumentRevisionConflict, ValueError) as exc:
        message = str(exc) if isinstance(exc, DocumentRevisionConflict) else _job_error(exc)
        try:
            terminal = queue.fail(job, message)
        except LeaseLost:
            pass
    except Exception as exc:
        logger.warning("Worker execution failed: %s", type(exc).__name__)
        try:
            retryable = isinstance(exc, (OSError, sqlite3.OperationalError))
            terminal = queue.fail(job, "临时存储错误，任务将按配置重试。" if retryable else "后台任务处理失败，请查看任务后重新上传或重建。", retryable=retryable)
        except LeaseLost:
            pass
    finally:
        if terminal and path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Terminal task input could not be removed")


def run_once(store, directory=None):
    queue = JobQueue(store)
    job = queue.claim(get_runtime_policy().worker_concurrency)
    if job is None:
        return False
    process_job(store,job,directory)
    return True


def cleanup_terminal_inputs(store, directory):
    with store._connection() as db:
        rows = db.execute("SELECT * FROM ingestion_jobs WHERE status IN ('completed','failed') AND kind='ingestion'").fetchall()
    for row in rows:
        path = staged_input(store._job_from_row(row), directory)
        if path:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Old task input could not be removed")


def serve(store=None, directory=None, stop=None):
    store = store or DocumentStore(get_settings().documents_database_path)
    directory = directory or get_settings().ingestion_directory
    stop = stop or Event()
    queue = JobQueue(store)
    worker_id = uuid4().hex
    active = {}
    last_cleanup = 0
    with ThreadPoolExecutor(max_workers=8,thread_name_prefix="ingestion") as pool:
        try:
            while not stop.is_set():
                try:
                    queue.heartbeat(worker_id,os.getpid())
                    for future, job in list(active.items()):
                        if future.done():
                            try:
                                future.result()
                            except Exception as exc:
                                logger.warning("Task will recover after its lease expires: %s",type(exc).__name__)
                            finally:
                                del active[future]
                        else:
                            queue.renew(job)
                    limit = get_runtime_policy().worker_concurrency
                    while len(active) < limit and not stop.is_set():
                        job = queue.claim(limit)
                        if job is None:
                            break
                        active[pool.submit(process_job,store,job,directory)] = job
                    if time.monotonic()-last_cleanup > 30:
                        cleanup_terminal_inputs(store,directory)
                        last_cleanup = time.monotonic()
                except Exception as exc:
                    logger.warning("Worker maintenance will retry: %s",type(exc).__name__)
                stop.wait(1)
        finally:
            # Keep renewing tasks while a graceful stop waits for current work.
            while active:
                for future, job in list(active.items()):
                    if future.done():
                        del active[future]
                    else:
                        queue.renew(job)
                if active:
                    time.sleep(.2)
            get_runtime_store().remove_worker(worker_id)


def main():
    parser = argparse.ArgumentParser(description="MedCite 后台任务 worker")
    parser.add_argument("--once",action="store_true",help="领取并执行一个任务后退出")
    parser.add_argument("--check",action="store_true",help="检查是否有在线 worker")
    parser.add_argument("--managed",action="store_true",help=argparse.SUPPRESS)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    store = DocumentStore(get_settings().documents_database_path)
    if args.check:
        count = JobQueue(store).status()["online_workers"]
        print(f"Online workers: {count}")
        raise SystemExit(0 if count else 1)
    if args.once:
        run_once(store)
        return
    stop = Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    serve(store,stop=stop)


if __name__ == "__main__":
    main()
