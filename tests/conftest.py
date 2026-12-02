"""Existing offline API regressions run as an explicitly authenticated operator."""

import pytest

from app.accounts import get_account_store
from app.config import get_settings
from app.runtime_settings import get_runtime_store
from app import web


@pytest.fixture(autouse=True)
def isolated_account_configuration(request, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DATABASE_PATH", str(tmp_path / "accounts.db"))
    monkeypatch.setenv("RUNTIME_DATABASE_PATH", str(tmp_path / "runtime.db"))
    monkeypatch.setenv("INGESTION_DIRECTORY", str(tmp_path / "ingestion"))
    monkeypatch.setattr(web, "INGESTION_DIR", tmp_path / "ingestion")
    if request.module.__name__.split(".")[-1] in {
        "test_app", "test_upload", "test_conversations", "test_retrieval",
    }:
        monkeypatch.setenv("APP_ACCESS_TOKEN", "offline-tests-only")
        monkeypatch.setenv("APP_WORKSPACE_MEMBERS", "{}")
    get_runtime_store.cache_clear()
    get_settings.cache_clear()
    get_account_store.cache_clear()
    yield
    get_runtime_store.cache_clear()
    get_settings.cache_clear()
    get_account_store.cache_clear()
