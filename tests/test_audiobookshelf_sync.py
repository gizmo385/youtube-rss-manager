"""Audiobookshelf progress sync: which side wins, and that a copied position
doesn't bounce back. Against an in-memory fake of the client."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, make_session_factory
from youtube_subs_opml.web.models import Category, OpmlToken, User, WatchedVideo, WatchProgress
from youtube_subs_opml.web.services import audiobookshelf_sync as sync
from youtube_subs_opml.web.services.audiobookshelf import AudiobookshelfError, Episode, Folder, Progress

USER = 1
TOKEN = "tok123"
BASE = "http://localhost:8000"
FEED = f"{BASE}/podcast/{TOKEN}/all.xml"
ITEM = "li_1"


@pytest.fixture(autouse=True)
def _local_settings(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("LOCAL_MODE", "1")
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = make_session_factory(engine)()
    session.add(User(id=USER, oidc_sub="s", email="e"))
    session.commit()
    session.add(OpmlToken(user_id=USER, token=TOKEN))
    session.commit()
    try:
        yield session
    finally:
        session.close()


class FakeAbs:
    def __init__(self, videos=("vid1",)):
        self.items = {ITEM: FEED}
        self.eps = {ITEM: [Episode(f"ep_{v}", f"{BASE}/media/{TOKEN}/{v}.m4a", 600.0) for v in videos]}
        self.prog: dict[tuple[str, str], Progress] = {}
        self.created: list[dict] = []

    def podcast_folder(self):
        return Folder("lib", "fold", "/podcasts")

    def podcasts(self, library_id):
        return dict(self.items)

    def episodes(self, item_id):
        return self.eps[item_id]

    def progress(self):
        return list(self.prog.values())

    def set_progress(self, item_id, episode_id, *, current_time, duration, finished):
        self.prog[(item_id, episode_id)] = Progress(
            item_id, episode_id, current_time, duration, finished, datetime.now(UTC).timestamp()
        )

    def create_podcast(self, folder, **kwargs):
        self.created.append(kwargs)
        self.items[f"new{len(self.created)}"] = kwargs["feed_url"]
        return "new"

    def listen(self, video, pos, *, finished=False, ago=0.0):
        self.prog[(ITEM, f"ep_{video}")] = Progress(
            ITEM, f"ep_{video}", pos, 600.0, finished, (datetime.now(UTC) - timedelta(seconds=ago)).timestamp()
        )


def test_progress_in_audiobookshelf_resumes_on_the_watch_tab(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 120)
    result = sync.sync_user(db, USER, abs_)
    assert result.pulled == 1
    assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 120


def test_progress_on_the_watch_tab_goes_to_audiobookshelf(db):
    db.add(WatchProgress(user_id=USER, video_key="vid1", position_seconds=200, duration_seconds=600))
    db.commit()
    abs_ = FakeAbs()
    result = sync.sync_user(db, USER, abs_)
    assert result.pushed == 1
    p = abs_.prog[(ITEM, "ep_vid1")]
    assert (p.current_time, p.duration, p.finished) == (200, 600, False)


def test_a_copied_position_does_not_bounce_back(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 120)
    sync.sync_user(db, USER, abs_)
    again = sync.sync_user(db, USER, abs_)
    assert (again.pulled, again.pushed) == (0, 0)


def test_the_side_that_moved_wins_over_the_one_that_stood_still(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 120)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 300, 600)  # watched further in the player
    result = sync.sync_user(db, USER, abs_)
    assert result.pushed == 1
    assert abs_.prog[(ITEM, "ep_vid1")].current_time == 300
    abs_.listen("vid1", 450)  # then listened further in Audiobookshelf
    result = sync.sync_user(db, USER, abs_)
    assert result.pulled == 1
    assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 450


def test_when_both_moved_the_newer_wins(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 120)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 300, 600)
    abs_.listen("vid1", 50, ago=3600)  # moved too, but an hour ago
    sync.sync_user(db, USER, abs_)
    assert abs_.prog[(ITEM, "ep_vid1")].current_time == 300


def test_finished_in_audiobookshelf_marks_watched_and_drops_the_resume_point(db):
    db.add(WatchProgress(user_id=USER, video_key="vid1", position_seconds=200, duration_seconds=600))
    db.commit()
    sync.sync_user(db, USER, FakeAbs())  # agree on 200
    abs_ = FakeAbs()
    abs_.listen("vid1", 600, finished=True)
    sync.sync_user(db, USER, abs_)
    assert db.get(WatchProgress, (USER, "vid1")) is None
    assert db.get(WatchedVideo, (USER, "vid1")) is not None


def test_finishing_in_the_player_finishes_it_in_audiobookshelf(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 120)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 580, 600)  # past 90%: resume point dropped
    sync.sync_user(db, USER, abs_)
    assert abs_.prog[(ITEM, "ep_vid1")].finished
    again = sync.sync_user(db, USER, abs_)
    assert (again.pulled, again.pushed) == (0, 0)


def test_other_feeds_and_other_tokens_are_ignored(db):
    abs_ = FakeAbs()
    abs_.items[ITEM] = "https://example.com/some/other/feed.xml"
    abs_.listen("vid1", 120)
    assert sync.sync_user(db, USER, abs_).pulled == 0
    abs_.items[ITEM] = FEED
    abs_.eps[ITEM] = [Episode("ep_vid1", f"{BASE}/media/someone-else/vid1.m4a", 600.0)]
    assert sync.sync_user(db, USER, abs_).pulled == 0


def test_add_feed_is_idempotent_and_names_categories(db):
    db.add(Category(user_id=USER, name="Science", slug="science"))
    db.commit()
    abs_ = FakeAbs()
    user = db.get(User, USER)
    assert sync.add_feed(db, user, abs_, "science") == "added"
    assert abs_.created[0]["title"] == "Science"
    assert abs_.created[0]["feed_url"] == f"{BASE}/podcast/{TOKEN}/science.xml"
    assert sync.add_feed(db, user, abs_, "science") == "exists"
    assert len(abs_.created) == 1
    with pytest.raises(AudiobookshelfError):
        sync.add_feed(db, user, abs_, "nope")


# --- Review probes (not part of Chris's patch) -----------------------------


def _two_feeds() -> FakeAbs:
    """vid1 in both the all-channels podcast and a category's podcast, as the
    settings page's two "Add to Audiobookshelf" buttons would set up."""
    abs_ = FakeAbs()
    abs_.items["li_2"] = f"{BASE}/podcast/{TOKEN}/science.xml"
    abs_.eps["li_2"] = [Episode("ep2_vid1", f"{BASE}/media/{TOKEN}/vid1.m4a", 600.0)]
    return abs_


def test_probe_two_feeds_listening_in_one(db):
    abs_ = _two_feeds()
    abs_.listen("vid1", 120)  # in the all-channels podcast
    sync.sync_user(db, USER, abs_)
    row = db.get(WatchProgress, (USER, "vid1"))
    other = abs_.prog.get(("li_2", "ep2_vid1"))
    print("after 1st sync: local", row and row.position_seconds, "| other podcast", other)
    sync.sync_user(db, USER, abs_)
    row = db.get(WatchProgress, (USER, "vid1"))
    print("after 2nd sync: local", row and row.position_seconds)
    assert row is not None and row.position_seconds == 120
    assert not (other and other.finished)


def test_probe_rewinding_to_the_start_in_the_player(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 300)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 3, 600)  # restarted from the top
    sync.sync_user(db, USER, abs_)
    assert not abs_.prog[(ITEM, "ep_vid1")].finished
