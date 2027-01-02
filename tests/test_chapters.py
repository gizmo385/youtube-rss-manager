"""Chapters: reading them out of descriptions, yt-dlp's list from the probe,
the player's endpoint, and the poller keeping descriptions."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.downloader import ytdlp
from youtube_subs_opml.web.db import Base, get_db, make_session_factory
from youtube_subs_opml.web.deps import get_current_user
from youtube_subs_opml.web.models import Channel, User, Video
from youtube_subs_opml.web.routes import watch
from youtube_subs_opml.web.services import chapters, poller
from youtube_subs_opml.web.services.chapters import Chapter, for_video, look_up, parse_description

DESCRIPTION = """Today we build a thing.

Sponsored by Example — first 100 people get 10% off.

Chapters:
0:00 Intro
1:30 - The problem
[4:05] Building it
Testing it 12:00
1:02:03 | Wrapping up

Music: someone, 3:33 into their set
"""


def test_parses_a_description_chapter_list():
    assert parse_description(DESCRIPTION) == [
        Chapter(0, "Intro"),
        Chapter(90, "The problem"),
        Chapter(245, "Building it"),
        Chapter(720, "Testing it"),
        Chapter(3723, "Wrapping up"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "No timestamps at all",
        # Doesn't start at 0:00.
        "0:30 a\n1:00 b\n2:00 c",
        # Fewer than three.
        "0:00 a\n1:00 b",
        # A chapter under ten seconds.
        "0:00 a\n0:05 b\n2:00 c",
    ],
)
def test_no_chapters_unless_youtube_would_show_them(text):
    assert parse_description(text) == []


def test_a_list_ends_at_the_first_timestamp_out_of_order():
    text = "0:00 a\n1:00 b\n2:00 c\n\nTracklist:\n0:30 song\n"
    assert [c.title for c in parse_description(text)] == ["a", "b", "c"]


def test_an_earlier_stray_timestamp_does_not_start_the_list():
    text = "The good part is at 5:00!\n\n00:00 a\n01:00 b\n02:00 c"
    assert [c.start for c in parse_description(text)] == [0, 60, 120]


def test_not_fooled_by_times_of_day_or_ratios():
    assert parse_description("0:00 a\n1:00 b\n2:00 c\nLive at 19:75\n") == [
        Chapter(0, "a"),
        Chapter(60, "b"),
        Chapter(120, "c"),
    ]


# --- probe and endpoint ---------------------------------------------------------


def test_probe_keeps_ytdlps_chapters(monkeypatch):
    data = {
        "duration": 600,
        "title": "t",
        "chapters": [
            {"start_time": 0.0, "end_time": 42.0, "title": "Key moment"},
            {"start_time": 42.0, "end_time": 600.0, "title": "Rest"},
        ],
    }

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")

    monkeypatch.setattr(ytdlp.subprocess, "run", run)
    meta = ytdlp.probe("vid")
    assert [c["title"] for c in meta.chapters] == ["Key moment", "Rest"]


def test_download_embeds_youtubes_chapters(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        (tmp_path / "ep.mkv").write_bytes(b"mkv")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ytdlp.subprocess, "run", run)
    ytdlp.download("vid", tmp_path / "ep", video_format="best")
    assert "--embed-chapters" in calls[0]


@pytest.fixture
def sm():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session_ = make_session_factory(engine)
    with Session_() as s:
        s.add(User(id=1, oidc_sub="s1", email="e1"))
        s.add(Channel(channel_id="UCa", title="Alpha"))
        s.commit()
        s.add_all(
            [
                Video(video_id="described", channel_id="UCa", title="v", description=DESCRIPTION),
                Video(
                    video_id="probed",
                    channel_id="UCa",
                    title="v",
                    description=DESCRIPTION,
                    chapters=[
                        {"start": 0, "end": 42.5, "title": "Auto 1"},
                        {"start": 42.5, "end": 99, "title": "Auto 2"},
                    ],
                ),
                Video(video_id="plain", channel_id="UCa", title="v", description="Nothing here"),
            ]
        )
        s.commit()
    return Session_


def test_probed_chapters_win_over_the_description(sm):
    with sm() as s:
        assert [c.title for c in for_video(s, "probed")] == ["Auto 1", "Auto 2"]
        assert len(for_video(s, "described")) == 5
        assert for_video(s, "plain") == []
        assert for_video(s, "unknown") == []


def test_chapters_endpoint(sm):
    def odb():
        db = sm()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(watch.router)
    app.dependency_overrides[get_db] = odb
    app.dependency_overrides[get_current_user] = lambda db=Depends(get_db): db.get(User, 1)
    client = TestClient(app)

    got = client.get("/watch/chapters/described").json()["chapters"]
    assert got[1] == {"start": 90, "end": None, "title": "The problem"}
    assert client.get("/watch/chapters/probed").json()["chapters"][1] == {"start": 42.5, "end": 99, "title": "Auto 2"}
    assert client.get("/watch/chapters/plain").json() == {"chapters": []}


# --- the poller keeps descriptions -------------------------------------------------


def _feed(description: str) -> bytes:
    return (
        '<?xml version="1.0"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015" '
        'xmlns:media="http://search.yahoo.com/mrss/">'
        "<entry><yt:videoId>vidAAAA1111</yt:videoId><title>Hi</title>"
        "<published>2026-08-20T09:00:00+00:00</published>"
        f"<media:group><media:title>Hi</media:title><media:description>{description}</media:description></media:group>"
        "</entry></feed>"
    ).encode()


def test_poller_saves_and_updates_the_description(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("LOCAL_MODE", "1")
    monkeypatch.setenv("POLL_CHANNEL_DELAY_SECONDS", "0")
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    config.get_settings.cache_clear()
    monkeypatch.setattr(poller, "_rss_breaker", poller._RetryBreaker())

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = make_session_factory(engine)()
    cid = "UCchannel00000000000001"
    responses = [_feed("First draft"), _feed("0:00 a\n1:00 b\n2:00 c")]

    class Client:
        def __init__(self):
            self.headers: dict[str, str] = {}

        def get(self, u, headers=None):
            return httpx.Response(200, content=responses.pop(0), request=httpx.Request("GET", u))

        def close(self):
            pass

    monkeypatch.setattr(poller, "_new_client", Client)
    try:
        poller.poll_channel(cid, db)
        db.commit()
        assert db.get_one(Video, "vidAAAA1111").description == "First draft"

        # The creator added chapters after upload.
        poller.poll_channel(cid, db)
        db.commit()
        db.expire_all()
        assert len(for_video(db, "vidAAAA1111")) == 3
    finally:
        db.close()
        config.get_settings.cache_clear()


# --- asking YouTube --------------------------------------------------------------

VID = "X8nwrzf0OzA"


def _player_bar(*chapters_ms: tuple[int, str]) -> dict:
    return {
        "playerOverlayRenderer": {
            "decoratedPlayerBarRenderer": {
                "decoratedPlayerBarRenderer": {
                    "playerBar": {
                        "multiMarkersPlayerBarRenderer": {
                            "markersMap": [
                                {
                                    "key": "AUTO_CHAPTERS",
                                    "value": {
                                        "chapters": [
                                            {
                                                "chapterRenderer": {
                                                    "title": {"simpleText": t},
                                                    "timeRangeStartMillis": ms,
                                                }
                                            }
                                            for ms, t in chapters_ms
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }
            }
        }
    }


def _panel(name: str, *items: tuple[str, str]) -> dict:
    return {
        "engagementPanelSectionListRenderer": {
            "identifier": {"tag": name},
            "content": {
                "macroMarkersListRenderer": {
                    "contents": [
                        {
                            "macroMarkersListItemRenderer": {
                                "title": {"simpleText": t},
                                "timeDescription": {"simpleText": at},
                            }
                        }
                        for at, t in items
                    ]
                }
            },
        }
    }


def test_reads_the_player_bars_chapters():
    data = {"playerOverlays": _player_bar((0, "The person of the century"), (253000, "Time's legacy"), (664500, "Man"))}
    assert chapters.parse_next(data) == [
        Chapter(0, "The person of the century"),
        Chapter(253, "Time's legacy"),
        Chapter(664.5, "Man"),
    ]


def test_falls_back_to_the_chapters_panel_and_only_that_panel():
    data = {
        "engagementPanels": [
            # Key moments and the like use the same list; they aren't chapters.
            _panel("engagement-panel-macro-markers-problem-walkthroughs", ("0:00", "Not a chapter"), ("5:00", "x")),
            _panel(
                "engagement-panel-macro-markers-auto-chapters",
                ("0:00", "Intro"),
                ("4:13", "Legacy"),
                ("1:02:03", "End"),
            ),
        ]
    }
    assert chapters.parse_next(data) == [Chapter(0, "Intro"), Chapter(253, "Legacy"), Chapter(3723, "End")]


def test_no_chapters_in_a_next_response_without_any():
    assert chapters.parse_next({}) == []
    assert chapters.parse_next({"playerOverlays": _player_bar(), "engagementPanels": [{"other": {}}]}) == []


PAGE = (
    '<script>ytcfg.set({"INNERTUBE_API_KEY":"KEY123","INNERTUBE_CONTEXT":{"client":'
    '{"clientName":"WEB","clientVersion":"2.2026"}},"OTHER":1});</script>'
)


def _youtube(next_status: int = 200):
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/watch":
            return httpx.Response(200, text=PAGE)
        body = json.loads(request.content)
        assert body == {"context": {"client": {"clientName": "WEB", "clientVersion": "2.2026"}}, "videoId": VID}
        assert request.url.params["key"] == "KEY123"
        if next_status != 200:
            return httpx.Response(next_status)
        return httpx.Response(200, json={"playerOverlays": _player_bar((0, "a"), (60000, "b"))})

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


def test_look_up_asks_like_the_watch_page_and_keeps_its_settings():
    http, calls = _youtube()
    assert look_up(VID, http=http) == [Chapter(0, "a"), Chapter(60, "b")]
    assert [c.url.path for c in calls] == ["/watch", "/youtubei/v1/next"]

    # The page's settings are kept, so the next video is one request.
    calls.clear()
    assert len(look_up(VID, http=http)) == 2
    assert [c.url.path for c in calls] == ["/youtubei/v1/next"]


def test_look_up_failures_raise_and_drop_stale_settings():
    http, _ = _youtube(next_status=403)
    with pytest.raises(chapters.ChapterLookupError):
        look_up(VID, http=http)
    assert chapters._client is None


def test_look_up_only_asks_about_youtube_ids():
    http, calls = _youtube()
    assert look_up("nebula:some-video", http=http) == []
    assert calls == []


def test_lookup_schedule_doubles_with_age():
    from datetime import UTC, datetime, timedelta

    pub = datetime(2026, 11, 22, tzinfo=UTC)
    h = timedelta(hours=1)
    due = chapters.lookup_due
    assert due(pub, None, pub)
    # Asked an hour after upload: again once it's six hours since.
    assert not due(pub, pub + h, pub + 6 * h)
    assert due(pub, pub + h, pub + 7 * h)
    # Asked at nine days old: again at eighteen.
    assert not due(pub, pub + 216 * h, pub + 400 * h)
    assert due(pub, pub + 216 * h, pub + 432 * h)
    # The player waits at least a day.
    assert not due(pub, pub + h, pub + 7 * h, min_gap=timedelta(days=1))


def test_playing_a_video_without_chapters_looks_them_up_once(sm, monkeypatch):
    from datetime import UTC, datetime

    asked = []

    def fake(video_id, **kw):
        asked.append(video_id)
        return [Chapter(0, "Auto"), Chapter(30, "More")]

    monkeypatch.setattr(chapters, "look_up", fake)
    now = datetime(2027, 1, 2, tzinfo=UTC)
    with sm() as s:
        assert chapters.look_up_if_due(s, "plain", now=now) == [Chapter(0, "Auto"), Chapter(30, "More")]
        # Kept, so the next play reads them without asking.
        assert [c.title for c in for_video(s, "plain")] == ["Auto", "More"]
        # Ones with chapters from either source aren't looked up.
        assert chapters.look_up_if_due(s, "described", now=now) == []
        assert chapters.look_up_if_due(s, "probed", now=now) == []
        assert chapters.look_up_if_due(s, "unknown", now=now) == []
    assert asked == ["plain"]


def test_a_failed_lookup_on_play_waits_before_trying_again(sm, monkeypatch):
    from datetime import UTC, datetime, timedelta

    asked = []

    def fail(video_id, **kw):
        asked.append(video_id)
        raise chapters.ChapterLookupError("throttled")

    monkeypatch.setattr(chapters, "look_up", fail)
    now = datetime(2027, 1, 2, tzinfo=UTC)
    with sm() as s:
        assert chapters.look_up_if_due(s, "plain", now=now) == []
        assert chapters.look_up_if_due(s, "plain", now=now + timedelta(hours=2)) == []
        plain = s.get(Video, "plain")
        assert plain is not None and plain.chapters is None and plain.chapters_checked_at is not None
    assert asked == ["plain"]


def test_the_player_gets_looked_up_chapters_on_the_first_play(sm, monkeypatch):
    monkeypatch.setattr(chapters, "look_up", lambda video_id, **kw: [Chapter(0, "Auto")])

    def odb():
        db = sm()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(watch.router)
    app.dependency_overrides[get_db] = odb
    app.dependency_overrides[get_current_user] = lambda db=Depends(get_db): db.get(User, 1)
    got = TestClient(app).get("/watch/chapters/plain").json()
    assert got == {"chapters": [{"start": 0, "end": None, "title": "Auto"}]}


def test_archiving_looks_up_chapters_the_probe_missed(monkeypatch):
    from datetime import UTC, datetime

    from youtube_subs_opml.downloader import worker
    from youtube_subs_opml.web.models import Download

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = make_session_factory(engine)()
    db.add(Channel(channel_id="UCa", title="Alpha"))
    db.commit()
    db.add(Video(video_id=VID, channel_id="UCa", title="v", published_at=datetime(2026, 11, 22, tzinfo=UTC)))
    row = Download(video_id=VID, status="downloading")
    db.add(row)
    db.commit()

    monkeypatch.setattr(
        worker.ytdlp,
        "probe",
        lambda vid: ytdlp.VideoMetadata(600, "t", "No timestamps here", "", None, chapters=[]),
    )
    monkeypatch.setattr(chapters, "look_up", lambda video_id, **kw: [Chapter(0, "Auto"), Chapter(30, "More")])
    # Stop once the chapters are kept: nobody wants it archived.
    monkeypatch.setattr(worker, "video_intent", lambda db, vid: None)
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace())
    worker.process(row, db)

    video = db.get_one(Video, VID)
    assert video.chapters == [{"start": 0, "end": None, "title": "Auto"}, {"start": 30, "end": None, "title": "More"}]
    assert video.chapters_checked_at is not None
    db.close()


# --- the downloader's second look -------------------------------------------------


def test_recheck_asks_again_about_videos_youtube_had_no_chapters_for(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from youtube_subs_opml.downloader import worker

    now = datetime(2027, 1, 2, 12, tzinfo=UTC)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session_ = make_session_factory(engine)

    def video(vid, age, checked_after=timedelta(minutes=5), **kw):
        published = now - age
        kw.setdefault("chapters", [])
        return Video(
            video_id=vid,
            channel_id="UCa",
            title=vid,
            published_at=published,
            chapters_checked_at=published + checked_after if checked_after is not None else None,
            description="Nothing here",
            **kw,
        )

    with Session_() as s:
        s.add(Channel(channel_id="UCa", title="Alpha"))
        s.commit()
        s.add_all(
            [
                # Asked minutes after upload, now 7h old: asked again.
                video("early", timedelta(hours=7)),
                # Asked before the timestamp was kept: asked again too.
                video("unknown", timedelta(hours=8), checked_after=None),
                # Archived at nine days old, and that was a month ago.
                video("late", timedelta(days=41), checked_after=timedelta(days=9)),
                # Not old enough yet.
                video("young", timedelta(hours=2)),
                # Asked at 7h, and it's only 9h old.
                video("rechecked", timedelta(hours=9), checked_after=timedelta(hours=7)),
                # Already has chapters, from YouTube or the description.
                video("probed", timedelta(hours=7), chapters=[{"start": 0, "end": 5, "title": "a"}]),
                video("described", timedelta(hours=7)),
                # Never asked (not archived, never played).
                video("unarchived", timedelta(hours=7), chapters=None),
            ]
        )
        s.commit()
        described = s.get(Video, "described")
        assert described is not None
        described.description = DESCRIPTION
        s.commit()

    asked = []

    def fake(vid, **kw):
        asked.append(vid)
        if vid == "unknown":
            raise chapters.ChapterLookupError("gone")
        return [Chapter(0, "Key moment")] if vid != "late" else [Chapter(0, "Auto"), Chapter(253, "More")]

    monkeypatch.setattr(chapters, "look_up", fake)
    with Session_() as s:
        assert worker.recheck_chapters(s, now=now, limit=10) == 2
    assert sorted(asked) == ["early", "late", "unknown"]

    with Session_() as s:
        early, unknown, late = s.get(Video, "early"), s.get(Video, "unknown"), s.get(Video, "late")
        assert early is not None and unknown is not None and late is not None
        assert early.chapters == [{"start": 0, "end": None, "title": "Key moment"}]
        assert [c["title"] for c in late.chapters or []] == ["Auto", "More"]
        # A failed ask counts: it waits its turn like any other.
        assert unknown.chapters == []
        assert unknown.chapters_checked_at is not None

    asked.clear()
    with Session_() as s:
        assert worker.recheck_chapters(s, now=now + timedelta(hours=1), limit=10) == 0
    assert asked == []


def test_recheck_goes_one_video_a_pass_newest_first(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from youtube_subs_opml.downloader import worker

    now = datetime(2027, 1, 2, 12, tzinfo=UTC)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session_ = make_session_factory(engine)
    with Session_() as s:
        s.add(Channel(channel_id="UCa", title="Alpha"))
        s.commit()
        for vid, days in (("older", 30), ("newer", 3)):
            published = now - timedelta(days=days)
            s.add(
                Video(
                    video_id=vid,
                    channel_id="UCa",
                    title=vid,
                    published_at=published,
                    chapters=[],
                    chapters_checked_at=published + timedelta(minutes=5),
                )
            )
        s.commit()

    asked = []
    monkeypatch.setattr(chapters, "look_up", lambda vid, **kw: asked.append(vid) or [])
    with Session_() as s:
        worker.recheck_chapters(s, now=now)
    assert asked == ["newer"]
