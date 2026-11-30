"""Structured stdout, rotating file, and ring-buffer logging for CLI and NAS Docker."""

import contextvars
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rss_distill.domain import LogEntry

current_service: contextvars.ContextVar[str] = contextvars.ContextVar("current_service", default="")
current_request_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_request_id", default=""
)
current_account_slug: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_account_slug", default=""
)
current_git_sha: contextvars.ContextVar[str] = contextvars.ContextVar("current_git_sha", default="")

_NOISY_LOGGERS = (
    "google_genai",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "urllib3",
    "trafilatura",
    "htmldate",
    "courlan",
    "charset_normalizer",
)

_LEVEL_ORDER = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


class _UtcFormatter(logging.Formatter):
    """Log formatter emitting UTC ISO-8601 timestamps."""

    converter = staticmethod(time.gmtime)


class _JsonFormatter(logging.Formatter):
    """Structured JSON log formatter tagged with service, git_sha, request_id, and account."""

    converter = staticmethod(time.gmtime)

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created))
        payload: dict[str, object] = {
            "timestamp": ts,
            "level": record.levelname,
            "service": current_service.get() or "rss-distill",
            "git_sha": current_git_sha.get() or "dev",
            "request_id": current_request_id.get() or None,
            "account_slug": current_account_slug.get() or None,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


class RingBufferHandler(logging.Handler):
    """Thread-safe bounded in-memory log buffer for /diagnostics."""

    def __init__(self, capacity: int = 500) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._entries: deque[LogEntry] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created))
        entry = LogEntry(
            timestamp=ts,
            level=record.levelname,
            logger=record.name,
            message=record.getMessage(),
        )
        with self._lock:
            self._entries.append(entry)

    def query(
        self,
        *,
        level: str = "ALL",
        search: str = "",
        limit: int = 200,
    ) -> list[LogEntry]:
        """Return matching entries newest-first."""
        min_level = _LEVEL_ORDER.get(level.upper(), 0)
        needle = search.strip().lower()
        with self._lock:
            items = list(self._entries)
        items.reverse()
        filtered: list[LogEntry] = []
        for entry in items:
            if min_level and _LEVEL_ORDER.get(entry.level, 0) < min_level:
                continue
            if needle and (
                needle not in entry.message.lower() and needle not in entry.logger.lower()
            ):
                continue
            filtered.append(entry)
            if len(filtered) >= limit:
                break
        return filtered


_RING_HANDLER = RingBufferHandler(capacity=500)


def get_recent_logs(*, level: str = "ALL", search: str = "", limit: int = 200) -> list[LogEntry]:
    """Query recent in-memory log entries."""
    return _RING_HANDLER.query(level=level, search=search, limit=limit)


def format_logs_text(*, level: str = "ALL", search: str = "", limit: int = 500) -> str:
    """Format recent logs as plain text for download."""
    entries = get_recent_logs(level=level, search=search, limit=limit)
    return "\n".join(f"{e.timestamp} {e.level} {e.logger} {e.message}" for e in entries)


def set_log_level(level: str) -> None:
    """Update root and noisy-library log levels at runtime."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.getLogger().setLevel(numeric_level)
    noisy_level = logging.INFO if numeric_level <= logging.DEBUG else logging.WARNING
    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(noisy_level)


def configure_logging(
    level: str | None = None,
    *,
    file_path: str | None = None,
    max_bytes: int = 5_000_000,
    backup_count: int = 3,
    ring_buffer_size: int = 500,
    json_format: bool = False,
    service_name: str | None = None,
    git_sha: str | None = None,
) -> None:
    """Configure root logging to stdout, ring buffer, and optional rotating file."""
    global _RING_HANDLER
    if service_name is not None:
        current_service.set(service_name)
    if git_sha is not None:
        current_git_sha.set(git_sha)
    resolved = (level or os.environ.get("RSS_DISTILL_LOG_LEVEL") or "INFO").upper()
    numeric_level = getattr(logging, resolved, logging.INFO)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    formatter: logging.Formatter = (
        _JsonFormatter()
        if json_format
        else _UtcFormatter(
            fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    if _RING_HANDLER._entries.maxlen != ring_buffer_size:
        _RING_HANDLER = RingBufferHandler(capacity=ring_buffer_size)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing, RotatingFileHandler):
            existing.close()
    root.handlers.clear()
    root.addHandler(stream_handler)
    root.addHandler(_RING_HANDLER)

    if file_path:
        try:
            target = Path(file_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                target,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
        except OSError as exc:
            root.warning("Could not open log file '%s': %s", file_path, exc)

    root.setLevel(numeric_level)
    noisy_level = logging.INFO if numeric_level <= logging.DEBUG else logging.WARNING
    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(noisy_level)
