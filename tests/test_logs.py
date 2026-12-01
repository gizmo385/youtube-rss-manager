"""Logs come out one JSON object per line, traceback included, tied to the
trace; and a job that catches its own failure still marks its span failed."""

from __future__ import annotations

import json
import logging

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from youtube_subs_opml.logs import JsonFormatter
from youtube_subs_opml.tracing import record_failure

_provider = TracerProvider()
_exporter = InMemorySpanExporter()
_provider.add_span_processor(SimpleSpanProcessor(_exporter))
_tracer = _provider.get_tracer("test")


def _record(msg: str, *, exc: bool = False) -> logging.LogRecord:
    logger = logging.getLogger("t")
    captured: list[logging.LogRecord] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = Grab()
    logger.addHandler(handler)
    try:
        if exc:
            try:
                raise ValueError("boom\nsecond line")
            except ValueError:
                logger.exception(msg)
        else:
            logger.warning(msg)
    finally:
        logger.removeHandler(handler)
    return captured[0]


def test_a_traceback_is_one_line_with_the_trace_ids():
    with _tracer.start_as_current_span("job") as span:
        line = JsonFormatter().format(_record("History backfill failed", exc=True))
    assert "\n" not in line
    out = json.loads(line)
    assert out["message"] == "History backfill failed"
    assert out["level"] == "ERROR"
    assert "ValueError: boom\nsecond line" in out["exception"]
    assert out["trace_id"] == format(span.get_span_context().trace_id, "032x")


def test_outside_a_span_there_are_no_ids():
    out = json.loads(JsonFormatter().format(_record("plain")))
    assert "trace_id" not in out and "exception" not in out


def test_record_failure_marks_the_span_failed():
    _exporter.clear()
    with _tracer.start_as_current_span("job backfill_history"):
        try:
            raise RuntimeError("duplicate key")
        except RuntimeError:
            record_failure(logging.getLogger("t"), "History backfill failed")
    (span,) = _exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "History backfill failed"
    assert [e.name for e in span.events] == ["exception"]


def test_a_failed_channel_poll_marks_the_sweep_failed(monkeypatch):
    # _poll_one carries on past a channel that blows up; the sweep's span
    # must still say something went wrong.
    from unittest.mock import MagicMock

    from youtube_subs_opml.web.services import poller

    def boom(*_args, **_kwargs):
        raise RuntimeError("bad feed")

    monkeypatch.setattr(poller, "poll_channel", boom)
    _exporter.clear()
    db = MagicMock()
    with _tracer.start_as_current_span("job poll_videos"):
        assert poller._poll_one("UCx", db, MagicMock()) == 0
    (span,) = _exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "Poll failed for channel UCx"
    db.rollback.assert_called_once()
