"""Recording Shorts verdicts: an upsert, so it never collides with a row that's
pending in the same transaction or written meanwhile by another process."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, make_session_factory
from youtube_subs_opml.web.models import VideoShort
from youtube_subs_opml.web.services import shorts


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()


def _verdicts(db) -> dict[str, bool]:
    return dict(db.execute(select(VideoShort.video_id, VideoShort.is_short)).tuples().all())


def test_overwrite_replaces_and_keep_preserves(db):
    db.add_all([VideoShort(video_id="a", is_short=False), VideoShort(video_id="b", is_short=False)])
    db.commit()
    shorts.record_verdicts(db, {"a": True, "c": True}, overwrite=True)
    shorts.record_verdicts(db, {"b": True, "c": False, "d": False}, overwrite=False)
    db.commit()
    assert _verdicts(db) == {"a": True, "b": False, "c": True, "d": False}


def test_rows_written_meanwhile_by_another_session_dont_collide(db):
    other = make_session_factory(db.get_bind())()
    other.add(VideoShort(video_id="a", is_short=True))
    other.commit()
    shorts.record_verdicts(db, {"a": False}, overwrite=False)
    db.commit()
    assert _verdicts(db) == {"a": True}


def test_classify_videos_probes_a_repeated_id_once(db, monkeypatch):
    probed: list[str] = []

    def probe(video_id, client):
        probed.append(video_id)
        return True

    monkeypatch.setattr(shorts, "_probe_is_short", probe)
    assert shorts.classify_videos(["x", "x", "y"], db) == {"x": True, "y": True}
    assert probed == ["x", "y"]
    assert _verdicts(db) == {"x": True, "y": True}
