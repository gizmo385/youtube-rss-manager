"""OpenTelemetry tracing for background work.

The containers run under ``opentelemetry-instrument``, which traces incoming
HTTP requests, SQL and outgoing HTTP calls automatically. Scheduled jobs and the
downloader loop have no incoming request for those spans to hang off, so each
unit of that work gets a root span from :data:`tracer`. Without an exporter
configured (the image default), these spans are no-ops.
"""

from __future__ import annotations

import logging
import sys

from opentelemetry import trace
from opentelemetry.trace import StatusCode

tracer = trace.get_tracer("youtube_subs_opml")


def record_failure(logger: logging.Logger, message: str, *args: object) -> None:
    """Log the exception being handled and mark the current span as failed
    with it. For work that catches its own errors to carry on: without this
    the span ends looking successful, and the trace shows nothing wrong."""
    logger.error(message, *args, exc_info=True)  # noqa: LOG014  (called from handlers)
    exc = sys.exc_info()[1]
    span = trace.get_current_span()
    if exc is not None:
        span.record_exception(exc)
    span.set_status(StatusCode.ERROR, message % args if args else message)
