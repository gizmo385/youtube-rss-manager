"""Watch tab: feed assembly from stored videos/feeds, and watched state."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, get_db, make_session_factory
from youtube_subs_opml.web.deps import get_current_user
from youtube_subs_opml.web.models import (
    Category,
    Channel,
    ChannelCategory,
    ChannelFeedCache,
    Download,
    DownloadLink,
    JellyfinAccount,
    Subscription,
    User,
    Video,
    VideoShort,
    WatchedVideo,
    WatchProgress,
    WatchProgressEnd,
)
from youtube_subs_opml.web.routes import watch
from youtube_subs_opml.web.services.watch import build_watch_feed, save_progress, set_watched

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)

NEBULA_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Tom Scott</title>
<item><title>Recent</title><link>https://nebula.tv/videos/tomscott-recent/</link>
<description>&lt;img src=https://images.nebula.tv/0cb7be0d-35b9-48af-baf5-ece0e33cd6e6?format=jpeg&amp;width=1920&gt;</description>
<pubDate>Tue, 13 Oct 2026 15:00:00 +0000</pubDate></item>
<item><title>Ancient</title><link>https://nebula.tv/videos/tomscott-ancient/</link>
<pubDate>Mon, 01 Jun 2026 15:00:00 +0000</pubDate></item>
</channel></rss>"""


@pytest.fixture
def sessionmaker_():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = make_session_factory(engine)
    with TestingSession() as s:
        s.add(User(id=1, oidc_sub="s1", email="e1", include_shorts=False))
        s.add(User(id=2, oidc_sub="s2", email="e2"))
        s.add(Channel(channel_id="UCa", title="Alpha"))
        s.add(Channel(channel_id="UCb", title="Bravo"))
        s.add(Channel(channel_id="UCi", title="Ignored"))
        s.add(Channel(channel_id="nebula:tomscott", title="Tom Scott", platform="nebula"))
        s.commit()
        s.add(Category(id=7, user_id=1, name="Science", slug="science"))
        s.add(Category(id=8, user_id=1, name="Making", slug="making", include_shorts=True))
        s.add(Subscription(user_id=1, channel_id="UCa"))
        s.add(Subscription(user_id=1, channel_id="UCb"))
        s.add(Subscription(user_id=1, channel_id="UCi", ignored=True))
        s.add(Subscription(user_id=1, channel_id="nebula:tomscott"))
        s.commit()
        # Alpha is in both categories; Bravo and Tom Scott are uncategorized.
        s.add(ChannelCategory(user_id=1, channel_id="UCa", category_id=7))
        s.add(ChannelCategory(user_id=1, channel_id="UCa", category_id=8))
        s.add_all(
            [
                Video(video_id="a_new", channel_id="UCa", title="Alpha new", published_at=NOW - timedelta(hours=2)),
                Video(video_id="a_short", channel_id="UCa", title="Alpha short", published_at=NOW - timedelta(hours=3)),
                Video(video_id="a_old", channel_id="UCa", title="Too old", published_at=NOW - timedelta(days=45)),
                Video(
                    video_id="b_arch",
                    channel_id="UCb",
                    title="Bravo archived",
                    published_at=NOW - timedelta(days=1),
                    duration_seconds=3725,
                ),
                Video(video_id="i_vid", channel_id="UCi", title="Ignored vid", published_at=NOW - timedelta(hours=1)),
            ]
        )
        s.add(VideoShort(video_id="a_short", is_short=True))
        s.add(ChannelFeedCache(channel_id="nebula:tomscott", xml=NEBULA_FEED))
        s.add(JellyfinAccount(user_id=1, base_url="https://jf.example.com", api_key_encrypted=b"x"))
        s.commit()
        s.add(Download(video_id="b_arch", status="complete"))
        s.commit()
        s.add(DownloadLink(user_id=1, video_id="b_arch", jellyfin_item_id="item1"))
        s.add(WatchedVideo(user_id=1, video_key="a_new"))
        s.add(WatchedVideo(user_id=2, video_key="b_arch"))
        s.commit()
    return TestingSession


def _feed(sm) -> dict:
    with sm() as s:
        return build_watch_feed(s.get_one(User, 1), s, now=NOW)


def test_feed_collects_recent_videos_newest_first(sessionmaker_):
    feed = _feed(sessionmaker_)
    keys = [v["key"] for v in feed["videos"]]
    # Ignored channels and anything outside the window are left out; Nebula
    # videos come from the cached feed.
    assert keys == ["a_new", "a_short", "b_arch", "nebula:tomscott-recent"]


def test_channel_in_two_categories_appears_in_both(sessionmaker_):
    feed = _feed(sessionmaker_)
    by_key = {v["key"]: v for v in feed["videos"]}
    assert by_key["a_new"]["cats"] == ["c7", "c8"]
    assert by_key["b_arch"]["cats"] == ["unc"]
    assert [c["id"] for c in feed["categories"]] == ["c8", "c7", "unc"]  # by name, Uncategorized last


def test_known_shorts_follow_the_category_cascade(sessionmaker_):
    # The user hides Shorts, but Making opts back in — so the Short shows there only.
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["a_short"]["cats"] == ["c8"]


def test_shorts_are_flagged_for_the_player(sessionmaker_):
    # The player sizes a Short as a vertical video, since YouTube's embed can't say.
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["a_short"]["short"] is True
    assert by_key["a_new"]["short"] is False
    assert by_key["nebula:tomscott-recent"]["short"] is False


def test_archived_video_links_to_jellyfin(sessionmaker_):
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["b_arch"]["jellyfin"] is True
    assert by_key["b_arch"]["archived"] is True
    assert by_key["a_new"]["archived"] is False
    assert by_key["b_arch"]["url"] == "https://jf.example.com/web/#/details?id=item1"
    assert by_key["b_arch"]["duration"] == 3725
    assert by_key["a_new"]["url"] == "https://www.youtube.com/watch?v=a_new"


def test_nebula_video_shape(sessionmaker_):
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    neb = by_key["nebula:tomscott-recent"]
    assert neb["nebula"] is True
    assert neb["url"] == "https://nebula.tv/videos/tomscott-recent/"
    assert neb["thumb"] == "https://images.nebula.tv/0cb7be0d-35b9-48af-baf5-ece0e33cd6e6?format=jpeg&width=640"


def test_watched_state_is_per_user(sessionmaker_):
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["a_new"]["watched"] is True
    # Another user watched b_arch; that doesn't leak.
    assert by_key["b_arch"]["watched"] is False


def test_set_watched_is_idempotent(sessionmaker_):
    with sessionmaker_() as s:
        user = s.get_one(User, 1)
        set_watched(user, s, ["a_new", "b_arch", "b_arch"], True)
        set_watched(user, s, ["a_new", "b_arch"], True)
        assert set(s.execute(select(WatchedVideo.video_key).where(WatchedVideo.user_id == 1)).scalars()) == {
            "a_new",
            "b_arch",
        }
        set_watched(user, s, ["a_new", "never_watched"], False)
        assert set(s.execute(select(WatchedVideo.video_key).where(WatchedVideo.user_id == 1)).scalars()) == {"b_arch"}
        # The other user's row is untouched.
        assert s.execute(select(WatchedVideo).where(WatchedVideo.user_id == 2)).scalar_one().video_key == "b_arch"


@pytest.fixture
def client(sessionmaker_, monkeypatch):
    # The route uses the real clock; widen the window so the fixed fixture
    # dates stay inside it however long from now this runs.
    monkeypatch.setattr("youtube_subs_opml.web.services.watch.WINDOW", timedelta(days=36500))

    def odb():
        db = sessionmaker_()
        try:
            yield db
        finally:
            db.close()

    def ou(db: Session = Depends(get_db)):
        return db.get(User, 1)

    app = FastAPI()
    app.include_router(watch.router)
    app.dependency_overrides[get_db] = odb
    app.dependency_overrides[get_current_user] = ou
    return TestClient(app)


def test_page_embeds_the_feed(client):
    html = client.get("/watch").text
    assert 'href="/watch" class="nav-link active"' in html
    match = re.search(r'<script id="watch-data" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match
    data = json.loads(match.group(1))
    assert data["videos"][0]["key"] == "a_new"


def _opened(html: str):
    match = re.search(r'<script id="watch-opened" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match
    return json.loads(match.group(1))


def test_page_without_a_channel_opens_nothing(client):
    assert _opened(client.get("/watch").text) is None


def test_page_opened_from_a_channel_page_carries_its_videos(client):
    html = client.get("/watch", params={"channel": "UCa", "play": "a_old"}).text
    opened = _opened(html)
    assert opened["id"] == "UCa"
    assert opened["title"] == "Alpha"
    assert opened["play"] == "a_old"
    # The channel page's videos, so one older than the feed's window is there.
    assert [v["key"] for v in opened["videos"]] == ["a_new", "a_short", "a_old"]


def test_page_ignores_channels_the_user_does_not_follow(client):
    assert _opened(client.get("/watch", params={"channel": "UCnope", "play": "x"}).text) is None


def test_feed_endpoint_serves_the_page_feed(client, sessionmaker_):
    client.post("/watch/watched", json={"keys": ["a_new"], "watched": True})
    data = client.get("/watch/feed").json()
    assert data["videos"][0]["key"] == "a_new"
    assert data["videos"][0]["watched"] is True


def test_watched_endpoint_round_trips(client, sessionmaker_):
    assert client.post("/watch/watched", json={"keys": ["b_arch"], "watched": True}).status_code == 204
    with sessionmaker_() as s:
        assert s.get(WatchedVideo, (1, "b_arch")) is not None
    assert client.post("/watch/watched", json={"keys": ["b_arch"], "watched": False}).status_code == 204
    with sessionmaker_() as s:
        assert s.get(WatchedVideo, (1, "b_arch")) is None


def test_watched_endpoint_pushes_to_freshrss(client, monkeypatch):
    from youtube_subs_opml.web.services import scheduler

    pushed = []
    monkeypatch.setattr(scheduler, "sync_freshrss_soon", lambda user_id: pushed.append(user_id))
    client.post("/watch/watched", json={"keys": ["b_arch"], "watched": True})
    assert pushed == [1]


def test_watched_endpoint_rejects_bad_bodies(client):
    assert client.post("/watch/watched", json={"keys": "b_arch", "watched": True}).status_code == 422
    assert client.post("/watch/watched", json={"keys": ["x"] * 2001, "watched": True}).status_code == 422


def test_media_streams_archived_file_for_subscribers(client, sessionmaker_, tmp_path):
    f = tmp_path / "b_arch.mkv"
    f.write_bytes(b"0123456789")
    with sessionmaker_() as s:
        s.get_one(Download, "b_arch").file_path = str(f)
        s.commit()
    resp = client.get("/watch/media/b_arch", headers={"Range": "bytes=2-5"})
    assert resp.status_code == 206
    assert resp.content == b"2345"
    assert resp.headers["content-type"] == "video/x-matroska"


def test_media_says_webm_for_files_rewritten_as_webm(client, sessionmaker_, tmp_path):
    f = tmp_path / "b_arch.mkv"
    # An EBML header whose DocType is "webm", as ffmpeg writes it.
    f.write_bytes(b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm" + b"\x00" * 32)
    with sessionmaker_() as s:
        s.get_one(Download, "b_arch").file_path = str(f)
        s.commit()
    assert client.get("/watch/media/b_arch").headers["content-type"] == "video/webm"


def test_media_404s_for_unarchived_or_missing_files(client, sessionmaker_):
    assert client.get("/watch/media/a_new").status_code == 404  # no download
    with sessionmaker_() as s:
        s.get_one(Download, "b_arch").file_path = "/nonexistent/b_arch.mkv"
        s.commit()
    assert client.get("/watch/media/b_arch").status_code == 404


def test_media_requires_a_subscription(client, sessionmaker_, tmp_path):
    f = tmp_path / "x.mkv"
    f.write_bytes(b"x")
    with sessionmaker_() as s:
        s.add(Channel(channel_id="UCz", title="Not mine"))
        s.add(Video(video_id="z_vid", channel_id="UCz", title="z", published_at=NOW))
        s.commit()
        s.add(Download(video_id="z_vid", status="complete", file_path=str(f)))
        s.commit()
    assert client.get("/watch/media/z_vid").status_code == 404


def test_played_marks_the_item_in_jellyfin(client, sessionmaker_, monkeypatch):
    calls = []
    monkeypatch.setattr(watch, "decrypt_token", lambda _: "key")
    monkeypatch.setattr(watch.JellyfinClient, "mark_played", lambda self, item, user: calls.append((item, user)))
    with sessionmaker_() as s:
        s.execute(select(JellyfinAccount)).scalar_one().jellyfin_user_id = "jf-user"
        s.commit()
    assert client.post("/watch/played/b_arch").status_code == 204
    assert calls == [("item1", "jf-user")]
    # No Jellyfin item for this one.
    assert client.post("/watch/played/a_new").status_code == 404


def test_channel_videos_ignore_the_window(sessionmaker_):
    from youtube_subs_opml.web.services.watch import channel_videos

    with sessionmaker_() as s:
        vids = channel_videos(s.get_one(User, 1), s, s.get_one(Channel, "UCa"))
    # The 45-day-old upload shows on the channel's own page; so does the Short,
    # since one of Alpha's categories (Making) includes Shorts.
    assert [v["key"] for v in vids] == ["a_new", "a_short", "a_old"]
    assert vids[0]["watched"] is True
    assert vids[0]["channel"] == "Alpha"


def test_channel_videos_cap(sessionmaker_, monkeypatch):
    from youtube_subs_opml.web.services import watch as watch_service

    monkeypatch.setattr(watch_service, "CHANNEL_VIDEO_LIMIT", 2)
    with sessionmaker_() as s:
        vids = watch_service.channel_videos(s.get_one(User, 1), s, s.get_one(Channel, "UCa"))
    assert [v["key"] for v in vids] == ["a_new", "a_short"]


def test_channel_videos_for_nebula_come_from_the_feed(sessionmaker_):
    from youtube_subs_opml.web.services.watch import channel_videos

    with sessionmaker_() as s:
        vids = channel_videos(s.get_one(User, 1), s, s.get_one(Channel, "nebula:tomscott"))
    assert [v["key"] for v in vids] == ["nebula:tomscott-recent", "nebula:tomscott-ancient"]


# --- resume points ---------------------------------------------------------


def _progress(sm, key: str, pos: int, dur: int | None = None, at: datetime = NOW) -> None:
    with sm() as s:
        s.add(WatchProgress(user_id=1, video_key=key, position_seconds=pos, duration_seconds=dur, updated_at=at))
        s.commit()


def test_save_progress_keeps_only_resumable_positions(sessionmaker_):
    with sessionmaker_() as s:
        user = s.get_one(User, 1)
        save_progress(user, s, "a_new", 120.7, 600)
        row = s.get_one(WatchProgress, (1, "a_new"))
        assert (row.position_seconds, row.duration_seconds) == (120, 600)
        save_progress(user, s, "a_new", 300, None)  # the player lost the duration; keep the last one
        assert (row.position_seconds, row.duration_seconds) == (300, 600)
        save_progress(user, s, "a_new", 545, 600)  # past 90%: finished
        assert s.get(WatchProgress, (1, "a_new")) is None
        save_progress(user, s, "b_arch", 4, 600)  # barely started
        assert s.get(WatchProgress, (1, "b_arch")) is None


def test_save_progress_moves_back_to_the_start_forgets_it(sessionmaker_):
    _progress(sessionmaker_, "a_new", 300, 600)
    with sessionmaker_() as s:
        save_progress(s.get_one(User, 1), s, "a_new", 2, 600)
        assert s.get(WatchProgress, (1, "a_new")) is None


def test_feed_carries_resume_points(sessionmaker_):
    _progress(sessionmaker_, "b_arch", 900, 3725)
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["b_arch"]["progress"] == {"pos": 900, "dur": 3725, "at": NOW.isoformat()}
    assert by_key["a_new"]["progress"] is None


def test_feed_includes_resumable_videos_from_outside_the_window(sessionmaker_):
    # Started from the channel page; it's too old for the feed's categories
    # but still belongs under Continue watching.
    _progress(sessionmaker_, "a_old", 60, 600)
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["a_old"]["cats"] == []
    assert by_key["a_old"]["progress"]["pos"] == 60


def test_feed_keeps_resumable_videos_the_filters_would_hide(sessionmaker_):
    # Without Making, the user's Shorts preference hides a_short everywhere —
    # but they're partway through it, so it still comes along, uncategorized.
    _progress(sessionmaker_, "a_short", 30, 58)
    with sessionmaker_() as s:
        s.execute(delete(ChannelCategory).where(ChannelCategory.category_id == 8))
        s.commit()
    by_key = {v["key"]: v for v in _feed(sessionmaker_)["videos"]}
    assert by_key["a_short"]["cats"] == []


def test_feed_skips_stale_or_unsubscribed_resume_points(sessionmaker_):
    _progress(sessionmaker_, "a_old", 60, 600, at=NOW - timedelta(days=40))  # not recent
    _progress(sessionmaker_, "i_vid", 60, 600)  # channel ignored
    keys = {v["key"] for v in _feed(sessionmaker_)["videos"]}
    assert "a_old" not in keys and "i_vid" not in keys


def test_channel_videos_carry_resume_points(sessionmaker_):
    from youtube_subs_opml.web.services.watch import channel_videos

    _progress(sessionmaker_, "a_old", 60, 600, at=NOW - timedelta(days=40))
    with sessionmaker_() as s:
        vids = {v["key"]: v for v in channel_videos(s.get_one(User, 1), s, s.get_one(Channel, "UCa"))}
    assert vids["a_old"]["progress"]["pos"] == 60


def test_progress_endpoint_round_trips(client, sessionmaker_):
    assert client.post("/watch/progress", json={"key": "a_new", "position": 75.5, "duration": 600}).status_code == 204
    with sessionmaker_() as s:
        assert s.get_one(WatchProgress, (1, "a_new")).position_seconds == 75
    assert client.post("/watch/progress", json={"key": "a_new", "position": 590, "duration": 600}).status_code == 204
    with sessionmaker_() as s:
        assert s.get(WatchProgress, (1, "a_new")) is None


def test_progress_endpoint_rejects_bad_bodies(client):
    assert client.post("/watch/progress", json={"key": "a_new", "position": -1}).status_code == 422
    assert client.post("/watch/progress", json={"key": "x" * 256, "position": 30}).status_code == 422
    assert client.post("/watch/progress", json={"position": 30}).status_code == 422


# --- search ------------------------------------------------------------------


def _search(sm, q: str) -> list[str]:
    from youtube_subs_opml.web.services.watch import search_videos

    with sm() as s:
        return [v["key"] for v in search_videos(s.get_one(User, 1), s, q)]


def test_search_reaches_beyond_the_window_and_into_descriptions(sessionmaker_):
    with sessionmaker_() as s:
        s.get_one(Video, "b_arch").description = "We build a FLUX capacitor"
        s.commit()
    assert _search(sessionmaker_, "too old") == ["a_old"]  # 45 days back, outside the feed
    assert _search(sessionmaker_, "flux") == ["b_arch"]  # case-insensitive, in the description
    assert _search(sessionmaker_, "bravo") == ["b_arch"]  # the channel's name


def test_search_needs_every_word_and_ranks_titles_first(sessionmaker_):
    with sessionmaker_() as s:
        s.get_one(Video, "a_old").description = "the newest thing"
        s.commit()
    # Both match "alpha new"; a_new by title (and is newer anyway), a_old via
    # its channel and description.
    assert _search(sessionmaker_, "alpha new") == ["a_new", "a_old"]
    # Title matches outrank newer description matches.
    with sessionmaker_() as s:
        s.get_one(Video, "a_short").description = "old"
        s.commit()
    assert _search(sessionmaker_, "old") == ["a_old", "a_short"]
    assert _search(sessionmaker_, "alpha zebra") == []


def test_search_skips_ignored_channels_and_treats_wildcards_literally(sessionmaker_):
    assert _search(sessionmaker_, "ignored") == []
    assert _search(sessionmaker_, "%") == []
    assert _search(sessionmaker_, "_") == []
    assert _search(sessionmaker_, "   ") == []


def test_search_covers_nebula_titles(sessionmaker_):
    assert _search(sessionmaker_, "ancient") == ["nebula:tomscott-ancient"]


def test_search_endpoint(client):
    data = client.get("/watch/search", params={"q": "bravo"}).json()
    assert data["query"] == "bravo"
    assert [v["key"] for v in data["videos"]] == ["b_arch"]
    assert data["videos"][0]["archived"] is True  # the same shape as the feed's videos
    assert client.get("/watch/search", params={"q": "x" * 201}).status_code == 422


def test_shorts_preferences_apply_to_search_and_channel_pages(sessionmaker_):
    from youtube_subs_opml.web.services.watch import channel_videos

    def channel_page() -> list[str]:
        with sessionmaker_() as s:
            return [v["key"] for v in channel_videos(s.get_one(User, 1), s, s.get_one(Channel, "UCa"))]

    assert "a_short" in _search(sessionmaker_, "alpha short")  # Making lets Shorts through
    with sessionmaker_() as s:
        s.execute(delete(ChannelCategory).where(ChannelCategory.category_id == 8))
        s.commit()
    # Only Science now, inheriting the user's "no Shorts".
    assert _search(sessionmaker_, "alpha short") == []
    assert channel_page() == ["a_new", "a_old"]
    with sessionmaker_() as s:
        s.get_one(Subscription, (1, "UCa")).include_shorts = True  # the channel opts back in
        s.commit()
    assert _search(sessionmaker_, "alpha short") == ["a_short"]
    assert channel_page() == ["a_new", "a_short", "a_old"]


def test_classify_recent_probes_only_what_the_watch_tab_would_hide(sessionmaker_, monkeypatch):
    from youtube_subs_opml.web.services import shorts

    with sessionmaker_() as s:
        s.add_all(
            [
                # Bravo: uncategorized, so user 1's hide-Shorts default applies.
                Video(video_id="b_short", channel_id="UCb", title="Sneaky", published_at=NOW - timedelta(hours=5)),
                Video(video_id="b_long", channel_id="UCb", title="Long", published_at=NOW - timedelta(hours=6)),
                Video(video_id="b_old", channel_id="UCb", title="Old", published_at=NOW - timedelta(days=45)),
            ]
        )
        s.commit()

    probed: list[str] = []

    def probe(vid, client):
        probed.append(vid)
        return vid == "b_short"

    monkeypatch.setattr(shorts, "_probe_is_short", probe)
    with sessionmaker_() as s:
        found = shorts.classify_recent(s, since=NOW - timedelta(days=30))

    assert found == 1
    # Alpha's a_new hides in Science (which inherits the user's hide), so it's
    # probed; a_short is already known; the ignored channel and anything
    # outside the window aren't touched.
    assert sorted(probed) == ["a_new", "b_arch", "b_long", "b_short"]
    keys = [v["key"] for v in _feed(sessionmaker_)["videos"]]
    assert "b_short" not in keys
    assert "b_long" in keys


def test_classify_recent_skips_channels_nobody_hides_shorts_from(sessionmaker_, monkeypatch):
    from youtube_subs_opml.web.services import shorts

    with sessionmaker_() as s:
        s.get_one(User, 1).include_shorts = True
        s.commit()
    monkeypatch.setattr(shorts, "_probe_is_short", lambda vid, client: pytest.fail(f"probed {vid}"))
    with sessionmaker_() as s:
        assert shorts.classify_recent(s, since=NOW - timedelta(days=30)) == 0


def test_save_progress_notes_why_a_resume_point_went_away(sessionmaker_):
    _progress(sessionmaker_, "a_new", 300, 600)
    _progress(sessionmaker_, "b_arch", 300, 600)
    with sessionmaker_() as s:
        user = s.get_one(User, 1)
        save_progress(user, s, "a_new", 580, 600)  # finished
        save_progress(user, s, "b_arch", 2, 600)  # back to the start
        save_progress(user, s, "c_never", 3, 600)  # never had one: nothing to note
        assert s.get_one(WatchProgressEnd, (1, "a_new")).finished
        assert not s.get_one(WatchProgressEnd, (1, "b_arch")).finished
        assert s.get(WatchProgressEnd, (1, "c_never")) is None
        save_progress(user, s, "a_new", 120, 600)  # watching again
        assert s.get(WatchProgressEnd, (1, "a_new")) is None
