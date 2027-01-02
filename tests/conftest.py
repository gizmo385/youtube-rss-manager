"""Shared test setup."""

from __future__ import annotations

import pytest

from youtube_subs_opml.web.services import chapters


@pytest.fixture(autouse=True)
def _no_chapter_lookups(monkeypatch):
    """Nothing asks YouTube for chapters unless a test says what it answers:
    the archive path and the player both look up videos that have none."""
    monkeypatch.setattr(chapters, "look_up", lambda video_id, **kw: [])
    monkeypatch.setattr(chapters, "_client", None)
