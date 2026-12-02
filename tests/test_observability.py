import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.observability import Metrics, ObservabilityMiddleware, log_event, metrics_response, safe_fields


def test_safe_fields_redacts_credentials_and_omits_content():
    result = safe_fields({"api_key": "secret", "question": "private prompt", "title": "x" * 200})
    assert result["api_key"] == "[redacted]"
    assert result["question"] == {"omitted": True, "length": 14}
    assert len(result["title"]) == 160


def test_middleware_returns_safe_request_id_and_metrics():
    app = FastAPI()
    metrics = Metrics()
    app.add_middleware(ObservabilityMiddleware, metrics=metrics)

    @app.get("/ping")
    def ping():
        return {"ok": True}

    @app.get("/metrics")
    def metrics_endpoint():
        return metrics_response(metrics)

    client = TestClient(app)
    response = client.get("/ping", headers={"X-Request-ID": "valid.trace-1"})
    assert response.headers["x-request-id"] == "valid.trace-1"
    assert client.get("/metrics").text.count("agent_http_requests_total") >= 2


def test_invalid_request_id_is_replaced_and_log_event_redacts(caplog):
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware, metrics=Metrics())

    @app.get("/ping")
    def ping():
        return {"ok": True}

    response = TestClient(app).get("/ping", headers={"X-Request-ID": "bad id"})
    assert response.headers["x-request-id"] != "bad id"
    logger = logging.getLogger("test.observability")
    with caplog.at_level(logging.INFO, logger="test.observability"):
        log_event(logger, "test", authorization="Bearer secret", message="private")
    assert "secret" not in caplog.text
    assert "private" not in caplog.text
