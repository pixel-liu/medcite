"""Small, dependency-free observability primitives for the local API service.

The helpers deliberately keep request bodies and model prompts out of logs and
metrics.  They can be used before choosing an external telemetry vendor.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextvars import ContextVar
import json
import logging
from re import fullmatch
from threading import Lock
from time import perf_counter
from typing import Any, Iterable
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response


REQUEST_ID: ContextVar[str] = ContextVar("request_id", default="")
_REQUEST_ID_PATTERN = r"[A-Za-z0-9._-]{1,128}"
_SECRET_PARTS = ("api_key", "apikey", "token", "secret", "password", "authorization", "cookie")
_CONTENT_PARTS = ("content", "question", "prompt", "message", "text", "document", "source", "body")


def request_id_from_header(value: str | None) -> str:
    """Accept a bounded opaque ID or generate a new correlation identifier."""
    if value and fullmatch(_REQUEST_ID_PATTERN, value):
        return value
    return uuid4().hex


def current_request_id() -> str:
    return REQUEST_ID.get()


def _safe_value(value: Any, key: str = "") -> Any:
    lowered = key.casefold()
    if any(part in lowered for part in _SECRET_PARTS):
        return "[redacted]"
    if any(part in lowered for part in _CONTENT_PARTS):
        try:
            length = len(value)
        except TypeError:
            length = len(str(value))
        return {"omitted": True, "length": length}
    if isinstance(value, str):
        return value[:160]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(item_key): _safe_value(item_value, str(item_key)) for item_key, item_value in value.items()}
    if isinstance(value, (list, tuple, set)):
        return {"count": len(value)}
    return str(value)[:160]


def safe_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Return fields safe for a structured log event."""
    return {str(key): _safe_value(value, str(key)) for key, value in fields.items()}


def log_event(logger: logging.Logger, event: str, **fields: Any) -> None:
    """Write one JSON log line without leaking secrets or request bodies."""
    payload = {"event": event, "request_id": current_request_id(), **safe_fields(fields)}
    logger.info(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _labels(**values: object) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((key, str(value)) for key, value in values.items()))


def _render_labels(labels: Iterable[tuple[str, str]]) -> str:
    rendered = [f'{key}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34)).replace(chr(10), chr(92) + "n")}"' for key, value in labels]
    return "{" + ",".join(rendered) + "}" if rendered else ""


class Metrics:
    """A process-local, thread-safe metric collector.

    It intentionally does not claim to be a distributed metrics backend.  A
    Prometheus scraper can consume its text endpoint per worker.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
        self._durations: defaultdict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)

    def increment(self, name: str, value: int = 1, **labels: object) -> None:
        with self._lock:
            self._counters[(name, _labels(**labels))] += value

    def observe_duration(self, name: str, seconds: float, **labels: object) -> None:
        duration = max(0.0, float(seconds))
        label_values = _labels(**labels)
        with self._lock:
            self._counters[(f"{name}_count", label_values)] += 1
            self._durations[(f"{name}_sum", label_values)] += duration

    def observe_http(self, method: str, path: str, status_code: int, duration_seconds: float) -> None:
        labels = {"method": method.upper(), "path": path, "status": status_code}
        self.increment("agent_http_requests_total", **labels)
        self.observe_duration("agent_http_request_duration_seconds", duration_seconds, **labels)

    def observe_retrieval(self, source_count: int, duration_seconds: float, outcome: str = "ok") -> None:
        self.increment("agent_retrieval_requests_total", outcome=outcome)
        self.observe_duration("agent_retrieval_duration_seconds", duration_seconds, outcome=outcome)
        self.increment("agent_retrieval_sources_total", max(0, int(source_count)), outcome=outcome)

    def observe_model(self, duration_seconds: float, outcome: str = "ok") -> None:
        self.increment("agent_model_requests_total", outcome=outcome)
        self.observe_duration("agent_model_duration_seconds", duration_seconds, outcome=outcome)

    def observe_upload(self, outcome: str = "accepted") -> None:
        self.increment("agent_upload_jobs_total", outcome=outcome)

    def prometheus_text(self) -> str:
        with self._lock:
            counters = sorted(self._counters.items())
            durations = sorted(self._durations.items())
        lines = ["# HELP agent_http_requests_total HTTP requests handled by the API.", "# TYPE agent_http_requests_total counter"]
        emitted: set[str] = {"agent_http_requests_total"}
        for (name, labels), value in counters:
            if name not in emitted:
                lines.extend((f"# HELP {name} Application metric.", f"# TYPE {name} counter"))
                emitted.add(name)
            lines.append(f"{name}{_render_labels(labels)} {value}")
        for (name, labels), value in durations:
            lines.append(f"{name}{_render_labels(labels)} {value:.9f}")
        return "\n".join(lines) + "\n"


# Process-local shared collector. Deployments with multiple workers should scrape
# each worker or replace this with an external metrics backend.
METRICS = Metrics()


class ObservabilityMiddleware(BaseHTTPMiddleware):
    """Attach a safe request ID and capture endpoint timing without request bodies."""

    def __init__(self, app: Any, *, metrics: Metrics, logger: logging.Logger | None = None) -> None:
        super().__init__(app)
        self.metrics = metrics
        self.logger = logger or logging.getLogger("app.observability")

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        request_id = request_id_from_header(request.headers.get("X-Request-ID"))
        token = REQUEST_ID.set(request_id)
        request.state.request_id = request_id
        started = perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        except Exception as exc:
            log_event(self.logger, "http_error", method=request.method, path=request.url.path, error_type=type(exc).__name__)
            raise
        finally:
            self.metrics.observe_http(request.method, request.url.path, status_code, perf_counter() - started)
            REQUEST_ID.reset(token)


def metrics_response(metrics: Metrics) -> PlainTextResponse:
    return PlainTextResponse(metrics.prometheus_text(), media_type="text/plain; version=0.0.4; charset=utf-8")
