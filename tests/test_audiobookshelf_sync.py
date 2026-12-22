"""Audiobookshelf progress sync: which side wins, and that a copied position
doesn't bounce back. Against an in-memory fake of the client."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, make_session_factory
from youtube_subs_opml.web.models import (
    AudioCut,
    Category,
    Channel,
    OpmlToken,
    User,
    Video,
    WatchedVideo,
    WatchProgress,
)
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
        self.covers: list[tuple[str, str]] = []

    def podcast_folder(self, library_id=None):
        self.library_asked = library_id
        return Folder(library_id or "lib", "fold", "/podcasts")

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

    def create_podcast(self, folder, *, title, feed_url, author, description, dirname=None, image_url=""):
        self.created.append(
            {
                "title": title,
                "feed_url": feed_url,
                "author": author,
                "description": description,
                "dirname": dirname,
                "library_id": folder.library_id,
                "image_url": image_url,
            }
        )
        self.items[f"new{len(self.created)}"] = feed_url
        return "new"

    def set_cover(self, item_id, image_url):
        self.covers.append((item_id, image_url))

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


def test_add_feed_uses_the_chosen_library_and_a_folder_named_for_its_owner(db):
    user = db.get(User, USER)
    user.display_name = "Chris"
    db.commit()
    abs_ = FakeAbs()
    abs_.items = {}
    assert sync.add_feed(db, user, abs_, None, "lib_chris") == "added"
    assert abs_.created[0]["library_id"] == "lib_chris"
    assert abs_.created[0]["title"] == "Archived videos"
    assert abs_.created[0]["dirname"] == "Archived videos (Chris)"


def test_add_feed_gives_audiobookshelf_the_feeds_cover(db, monkeypatch):
    monkeypatch.setenv("PODCAST_COVER_URL", "https://example.com/cover.png")
    from youtube_subs_opml.web import config

    config.get_settings.cache_clear()
    abs_ = FakeAbs()
    abs_.items = {}
    sync.add_feed(db, db.get(User, USER), abs_, None)
    assert abs_.created[0]["image_url"] == "https://example.com/cover.png"


def test_sync_brings_podcast_covers_up_to_date_once(db, monkeypatch):
    from youtube_subs_opml.web.routes import podcast

    sync._covers_sent.clear()
    db.add(Category(id=7, user_id=USER, name="Science", slug="science"))
    db.commit()
    asked = []
    lineup = {"v": "aaa"}

    def cover(db, user, token, category_id, slug=None):
        asked.append((category_id, slug))
        return f"{BASE}/podcast/{token}/cover/{slug or 'all'}.jpg?v={lineup['v']}"

    monkeypatch.setattr(podcast, "feed_cover_url", cover)
    abs_ = FakeAbs()
    abs_.items = {
        ITEM: FEED,
        "li_sci": f"{BASE}/podcast/{TOKEN}/science.xml",
        "li_gone": f"{BASE}/podcast/{TOKEN}/deleted.xml",
        "li_other": "https://example.com/feed.xml",
    }
    abs_.eps = {k: [] for k in abs_.items}
    sync.sync_user(db, USER, abs_)
    assert sorted(abs_.covers) == [
        (ITEM, f"{BASE}/podcast/{TOKEN}/cover/all.jpg?v=aaa"),
        ("li_sci", f"{BASE}/podcast/{TOKEN}/cover/science.jpg?v=aaa"),
    ]
    assert sorted(asked, key=str) == sorted([(None, None), (7, "science")], key=str)

    sync.sync_user(db, USER, abs_)  # nothing changed: nothing sent
    assert len(abs_.covers) == 2

    lineup["v"] = "bbb"  # the channels in the feeds changed
    sync.sync_user(db, USER, abs_)
    assert len(abs_.covers) == 4


def test_no_cover_is_sent_while_the_feed_has_no_avatars(db):
    sync._covers_sent.clear()
    abs_ = FakeAbs()
    sync.sync_user(db, USER, abs_)  # the feed is empty: its cover isn't one we draw
    assert abs_.covers == []


def test_set_cover_asks_audiobookshelf_to_download_the_url(monkeypatch):
    from youtube_subs_opml.web.services import audiobookshelf as abs_mod

    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return httpx.Response(200, content=b"{}", request=httpx.Request(method, url))

    monkeypatch.setattr(abs_mod.httpx, "request", fake_request)
    abs_mod.AudiobookshelfClient(base_url="https://abs", token="t").set_cover("li_1", "https://x/c.jpg")
    assert calls == [("POST", "https://abs/api/items/li_1/cover", {"url": "https://x/c.jpg"})]


def test_sync_reads_the_chosen_library(db):
    abs_ = FakeAbs()
    sync.sync_user(db, USER, abs_, "lib_chris")
    assert abs_.library_asked == "lib_chris"


# --- a video in more than one podcast --------------------------------------


def _two_feeds() -> FakeAbs:
    """vid1 in both the all-channels podcast and a category's, as the
    settings page's two "Add to Audiobookshelf" buttons set up."""
    abs_ = FakeAbs()
    abs_.items["li_2"] = f"{BASE}/podcast/{TOKEN}/science.xml"
    abs_.eps["li_2"] = [Episode("ep2_vid1", f"{BASE}/media/{TOKEN}/vid1.m4a", 600.0)]
    return abs_


def test_listening_in_one_podcast_keeps_the_resume_point_and_moves_the_other(db):
    abs_ = _two_feeds()
    abs_.listen("vid1", 120)
    sync.sync_user(db, USER, abs_)
    assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 120
    assert abs_.prog[("li_2", "ep2_vid1")].current_time == 120
    for _ in range(2):
        again = sync.sync_user(db, USER, abs_)
        assert (again.pulled, again.pushed) == (0, 0)
        assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 120


def test_the_most_recently_moved_podcast_speaks_for_the_video(db):
    abs_ = _two_feeds()
    abs_.prog[("li_2", "ep2_vid1")] = Progress("li_2", "ep2_vid1", 400, 600.0, False, datetime.now(UTC).timestamp())
    abs_.listen("vid1", 120, ago=600)
    sync.sync_user(db, USER, abs_)
    assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 400
    assert abs_.prog[(ITEM, "ep_vid1")].current_time == 400


def test_progress_here_goes_to_every_podcast(db):
    db.add(WatchProgress(user_id=USER, video_key="vid1", position_seconds=200, duration_seconds=600))
    db.commit()
    abs_ = _two_feeds()
    sync.sync_user(db, USER, abs_)
    assert abs_.prog[(ITEM, "ep_vid1")].current_time == 200
    assert abs_.prog[("li_2", "ep2_vid1")].current_time == 200


# --- finished, or started over ----------------------------------------------


def test_moving_back_to_the_start_in_the_player_starts_it_over_there(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 300)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 3, 600)
    result = sync.sync_user(db, USER, abs_)
    assert result.pushed == 1
    p = abs_.prog[(ITEM, "ep_vid1")]
    assert (p.current_time, p.finished) == (0, False)
    again = sync.sync_user(db, USER, abs_)
    assert (again.pulled, again.pushed) == (0, 0)


def test_finished_there_does_not_bounce_back_as_unfinished(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 600, finished=True)
    sync.sync_user(db, USER, abs_)
    assert db.get(WatchedVideo, (USER, "vid1")) is not None
    again = sync.sync_user(db, USER, abs_)
    assert (again.pulled, again.pushed) == (0, 0)
    assert abs_.prog[(ITEM, "ep_vid1")].finished


def test_watching_again_after_finishing_there_resumes_there(db):
    abs_ = FakeAbs()
    abs_.listen("vid1", 600, finished=True)
    sync.sync_user(db, USER, abs_)
    sync.save_progress(db.get(User, USER), db, "vid1", 90, 600)
    sync.sync_user(db, USER, abs_)
    p = abs_.prog[(ITEM, "ep_vid1")]
    assert (p.current_time, p.finished) == (90, False)


# --- SponsorBlock-cut audio ---------------------------------------------------


def test_positions_map_through_cut_segments():
    cuts = sync.parse_ranges("100.0-140.0,300.0-320.0")
    assert cuts == [(100, 140), (300, 320)]
    assert sync.audio_to_video(50, cuts) == 50
    assert sync.audio_to_video(150, cuts) == 190  # after the first cut
    assert sync.audio_to_video(270, cuts) == 330  # after both
    for t in (50, 190, 330):
        assert sync.audio_to_video(sync.video_to_audio(t, cuts), cuts) == t
    assert sync.video_to_audio(120, cuts) == 100  # inside a cut: where it was


def test_which_audio_audiobookshelf_has_is_told_by_its_duration():
    cuts = [(100.0, 140.0)]
    assert sync.timeline(560.0, 600, 560, cuts) == cuts  # the cut copy
    assert sync.timeline(601.0, 600, 560, cuts) == []  # downloaded before the cut
    assert sync.timeline(540.0, 600, 560, cuts) is None  # an older, different cut
    assert sync.timeline(None, 600, 560, cuts) == cuts  # no duration: what the feed serves now


def _cut_feed(db, monkeypatch, ep_duration: float) -> FakeAbs:
    db.add(Channel(channel_id="UCx", title="x"))
    db.commit()
    db.add(Video(video_id="vid1", channel_id="UCx", title="t", duration_seconds=600))
    db.commit()
    cut = AudioCut(video_id="vid1", categories="sponsor", segments="100.0-140.0", duration_seconds=560)
    monkeypatch.setattr(sync, "served_cuts", lambda db, user, keys: {"vid1": cut})
    abs_ = FakeAbs()
    abs_.eps[ITEM] = [Episode("ep_vid1", f"{BASE}/media/{TOKEN}/vid1.m4a", ep_duration)]
    return abs_


def test_cut_audio_positions_land_on_the_videos_timeline(db, monkeypatch):
    abs_ = _cut_feed(db, monkeypatch, 560.0)
    abs_.listen("vid1", 150)
    sync.sync_user(db, USER, abs_)
    assert db.get(WatchProgress, (USER, "vid1")).position_seconds == 190
    sync.save_progress(db.get(User, USER), db, "vid1", 340, 600)
    sync.sync_user(db, USER, abs_)
    p = abs_.prog[(ITEM, "ep_vid1")]
    assert (p.current_time, p.duration) == (300, 560)


def test_audio_matching_neither_the_video_nor_the_cut_is_left_alone(db, monkeypatch):
    abs_ = _cut_feed(db, monkeypatch, 500.0)
    abs_.listen("vid1", 150)
    assert sync.sync_user(db, USER, abs_).pulled == 0
    assert db.get(WatchProgress, (USER, "vid1")) is None


def test_a_new_podcast_downloads_its_back_catalog(monkeypatch):
    """Audiobookshelf starts a new podcast as checked "now", so the client moves
    that back before the first check, or the check would find no episodes."""
    from youtube_subs_opml.web.services import audiobookshelf as abs_mod

    calls: list[tuple[str, str, dict, dict]] = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json") or {}, kwargs.get("params") or {}))
        body = b'{"id": "li_new"}' if method == "POST" else b"{}"
        return httpx.Response(200, content=body, request=httpx.Request(method, url))

    monkeypatch.setattr(abs_mod.httpx, "request", fake_request)
    client = abs_mod.AudiobookshelfClient(base_url="https://abs/", token="t")
    item = client.create_podcast(
        Folder("lib", "fold", "/podcasts"),
        title="Archived videos",
        feed_url=FEED,
        author="a",
        description="d",
        dirname="Archived videos (Chris)",
    )
    assert item == "li_new"
    post, patch, check = calls
    assert post[2]["path"] == "/podcasts/Archived videos (Chris)"
    assert "imageUrl" not in post[2]["media"]["metadata"]  # none given
    assert patch[:3] == (
        "PATCH",
        "https://abs/api/items/li_new/media",
        {"lastEpisodeCheck": 0, "maxNewEpisodesToDownload": 0},
    )
    assert check[1] == "https://abs/api/podcasts/li_new/checknew"
    assert check[3] == {"limit": abs_mod.BACKFILL_EPISODES}


def test_a_refusal_carries_audiobookshelfs_status(monkeypatch):
    from youtube_subs_opml.web.services import audiobookshelf as abs_mod

    def fake_request(method, url, **kwargs):
        return httpx.Response(403, request=httpx.Request(method, url))

    monkeypatch.setattr(abs_mod.httpx, "request", fake_request)
    client = abs_mod.AudiobookshelfClient(base_url="https://abs", token="t")
    with pytest.raises(AudiobookshelfError) as err:
        client.create_podcast(Folder("lib", "fold", "/podcasts"), title="x", feed_url=FEED, author="a", description="d")
    assert err.value.status == 403
