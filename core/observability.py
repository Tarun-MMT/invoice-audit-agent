from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from core.security import redact_secrets

_RESERVED_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def _redact_secrets(value: Any) -> Any:
    if isinstance(value, str):
        scrubbed = redact_secrets(value)
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if api_key and api_key in scrubbed:
            scrubbed = scrubbed.replace(api_key, "***REDACTED***")
        return scrubbed
    if isinstance(value, dict):
        return {k: _redact_secrets(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_secrets(v) for v in value]
    return value


class StructuredJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": _redact_secrets(record.getMessage()),
        }
        for key, val in record.__dict__.items():
            if key not in _RESERVED_RECORD_ATTRS and not key.startswith("_"):
                payload[key] = _redact_secrets(val)
        if record.exc_info:
            payload["exception"] = _redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def configure_logging(level: str | None = None, log_format: str | None = None) -> None:
    resolved_level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()
    resolved_format = (log_format or os.getenv("LOG_FORMAT", "json")).lower()

    root = logging.getLogger()
    root.setLevel(getattr(logging, resolved_level, logging.INFO))

    handler = logging.StreamHandler()
    if resolved_format == "json":
        handler.setFormatter(StructuredJsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"))

    root.handlers.clear()
    root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    if not logging.getLogger().handlers:
        configure_logging()
    return logging.getLogger(name)


class PerformanceMonitor:
    """Thread-safe in-memory latency & outcome tracker for audit pipeline stages."""

    def __init__(self, max_samples: int = 500) -> None:
        self._lock = threading.Lock()
        self._timings: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=max_samples))
        self._counters: dict[str, int] = defaultdict(int)

    def record_duration(self, stage: str, duration_ms: float) -> None:
        with self._lock:
            self._timings[stage].append(round(duration_ms, 3))

    def increment(self, metric: str, value: int = 1) -> None:
        with self._lock:
            self._counters[metric] += value

    @contextmanager
    def measure(
        self,
        stage: str,
        logger: logging.Logger | None = None,
        **context: Any,
    ) -> Iterator[dict[str, float]]:
        start = time.perf_counter()
        result: dict[str, float] = {}
        try:
            yield result
        finally:
            elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
            result["duration_ms"] = elapsed_ms
            self.record_duration(stage, elapsed_ms)
            if logger is not None:
                logger.info(
                    "stage_completed",
                    extra={"stage": stage, "duration_ms": elapsed_ms, **context},
                )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            stages: dict[str, dict[str, float | int]] = {}
            for stage, samples in self._timings.items():
                ordered = sorted(samples)
                count = len(ordered)
                if count == 0:
                    continue
                p95_idx = min(count - 1, int(0.95 * (count - 1)))
                stages[stage] = {
                    "count": count,
                    "avg_ms": round(sum(ordered) / count, 2),
                    "p95_ms": ordered[p95_idx],
                    "max_ms": ordered[-1],
                }
            return {
                "stages": stages,
                "counters": dict(self._counters),
            }


PERF_MONITOR = PerformanceMonitor()
