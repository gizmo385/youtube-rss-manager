"""Logging for the web app and the downloader: one JSON object per line.

Log collectors read a container's output line by line, so a plain-text
traceback arrives as dozens of separate records. Here the traceback is a field
of the one record (``exception``), and each record carries the ids of the span
it was logged in (``trace_id``/``span_id``), so a log line leads to its trace
and back.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime

from opentelemetry import trace


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            out["trace_id"] = format(ctx.trace_id, "032x")
            out["span_id"] = format(ctx.span_id, "016x")
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            out["stack"] = self.formatStack(record.stack_info)
        return json.dumps(out, default=str)


def configure_logging() -> None:
    """Send every logger's records, at ``LOG_LEVEL`` (default INFO) and up, to
    stdout as JSON lines. Uvicorn's loggers included, so its access and error
    lines come out the same way."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for existing in root.handlers[:]:
        # Keep handlers others added (OpenTelemetry's log exporter, if it's
        # on); replace only plain console ones.
        if type(existing) is logging.StreamHandler:
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    # It logs every job run at INFO; the jobs' own spans and logs say more.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
