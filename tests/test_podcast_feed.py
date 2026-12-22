"""Podcast RSS feed generation and range-capable media serving.

In-memory SQLite; the audio enclosure is backed by a real temp file so the
range request exercises Starlette's FileResponse for real.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from xml.etree import ElementTree as ET

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, get_db, make_session_factory
from youtube_subs_opml.web.models import (
    AudioCut,
    Category,
    Channel,
    ChannelCategory,
    Download,
    OpmlToken,
    PlaylistVideo,
    Subscription,
    User,
    Video,
)
from youtube_subs_opml.web.routes import podcast

TOKEN = "podtoken123"
ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
CONTENT = "http://purl.org/rss/1.0/modules/content/"
CID = "UCchannelaaaaaaaaaaaaaa"
CID2 = "UCchannelbbbbbbbbbbbbbb"


@pytest.fixture(autouse=True)
def _local_settings(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("LOCAL_MODE", "1")
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def audio_file(tmp_path):
    p = tmp_path / "episode.m4a"
    p.write_bytes(b"AUDIODATA-0123456789")  # 20 bytes
    return p


client_sessions: list = []


@pytest.fixture
def client(audio_file):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(
        engine,
        tables=[
            Base.metadata.tables[t.__tablename__]
            for t in (
                AudioCut,
                User,
                Channel,
                Subscription,
                Category,
                ChannelCategory,
                OpmlToken,
                Video,
                PlaylistVideo,
                Download,
            )
        ],
    )
    TestingSession = make_session_factory(engine)
    client_sessions.append(TestingSession)

    with TestingSession() as seed:
        seed.add(User(id=1, oidc_sub="s", email="e", display_name="Tester"))
        seed.add(OpmlToken(user_id=1, token=TOKEN))
        seed.add(Channel(channel_id=CID, title="Tech Channel"))
        seed.add(Channel(channel_id=CID2, title="Other Channel"))
        seed.add(Subscription(user_id=1, channel_id=CID))
        seed.add(Subscription(user_id=1, channel_id=CID2))
        seed.add(Category(id=1, user_id=1, name="Tech", slug="tech"))
        seed.add(ChannelCategory(user_id=1, channel_id=CID, category_id=1))

        pub = datetime(2026, 8, 20, 9, 0, tzinfo=UTC)
        # Complete + audio -> appears in feed.
        seed.add(
            Video(
                video_id="withaudio001",
                channel_id=CID,
                title="Has Audio",
                published_at=pub,
                duration_seconds=3661,
                description="First line\nSecond line",
            )
        )
        seed.add(
            Download(
                video_id="withaudio001",
                status="complete",
                file_path="/c/withaudio001.mkv",
                audio_path=str(audio_file),
                audio_size_bytes=20,
            )
        )
        # Complete but no audio -> excluded.
        seed.add(Video(video_id="noaudio00001", channel_id=CID, title="No Audio", published_at=pub))
        seed.add(Download(video_id="noaudio00001", status="complete", file_path="/c/noaudio.mkv"))
        # Different channel, in no category -> only in the all feed.
        seed.add(
            Video(video_id="otheraud0001", channel_id=CID2, title="Other Audio", published_at=pub, duration_seconds=125)
        )
        seed.add(
            Download(
                video_id="otheraud0001",
                status="complete",
                file_path="/c/other.mkv",
                audio_path=str(audio_file),
                audio_size_bytes=20,
            )
        )
        seed.commit()

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(podcast.router)
    app.dependency_overrides[get_db] = override_db
    return TestClient(app)


def _child(el: ET.Element, path: str) -> ET.Element:
    """The element at ``path`` under ``el``, failing the test if it's missing."""
    child = el.find(path)
    assert child is not None, f"missing <{path}>"
    return child


def _text(el: ET.Element, path: str) -> str:
    return _child(el, path).text or ""


def _channel(xml: bytes) -> ET.Element:
    return _child(ET.fromstring(xml), "channel")


def _items_by_guid(xml: bytes) -> dict[str, ET.Element]:
    return {_text(it, "guid"): it for it in _channel(xml).findall("item")}


def test_all_feed_lists_only_complete_with_audio(client):
    resp = client.get(f"/podcast/{TOKEN}/all.xml")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/rss+xml")

    assert set(_items_by_guid(resp.content)) == {"withaudio001", "otheraud0001"}  # noaudio excluded


def test_feed_item_shape(client):
    resp = client.get(f"/podcast/{TOKEN}/all.xml")
    channel = _channel(resp.content)
    # channel-level iTunes bits Apple wants
    assert _text(channel, "language") == "en"
    assert _text(channel, f"{{{ITUNES}}}explicit") == "false"

    it = _items_by_guid(resp.content)["withaudio001"]
    enc = _child(it, "enclosure")
    assert enc.get("url", "").endswith(f"/media/{TOKEN}/withaudio001.m4a")
    assert enc.get("length") == "20"  # real byte count, not estimated
    assert enc.get("type") == "audio/x-m4a"
    assert _text(it, f"{{{ITUNES}}}duration") == "1:01:01"  # 3661s
    assert _child(it, "guid").get("isPermaLink") == "false"
    assert it.find("pubDate") is not None
    # Per-episode art points at YouTube's stable thumbnail CDN.
    img = _child(it, f"{{{ITUNES}}}image")
    assert img.get("href") == "https://i.ytimg.com/vi/withaudio001/hqdefault.jpg"


def test_episode_notes_include_description_and_source_link(client):
    resp = client.get(f"/podcast/{TOKEN}/all.xml")
    by_guid = _items_by_guid(resp.content)

    # A probed video surfaces its description plus a link back to the source.
    it = by_guid["withaudio001"]
    desc = _text(it, "description")
    assert "First line" in desc and "Second line" in desc
    assert "https://www.youtube.com/watch?v=withaudio001" in desc
    assert _text(it, f"{{{ITUNES}}}summary") == desc
    html = _text(it, f"{{{CONTENT}}}encoded")
    assert "<br/>" in html  # newlines preserved as HTML breaks
    assert '<a href="https://www.youtube.com/watch?v=withaudio001">' in html

    # A video with no stored description still carries the source link.
    other = by_guid["otheraud0001"]
    assert _text(other, "description") == "Watch on YouTube: https://www.youtube.com/watch?v=otheraud0001"


def test_channel_cover_falls_back_to_newest_episode(client):
    # podcast_cover_url is unset in local mode, so the show cover should be the
    # newest episode's thumbnail rather than blank.
    resp = client.get(f"/podcast/{TOKEN}/all.xml")
    cover = _child(_channel(resp.content), f"{{{ITUNES}}}image")
    assert cover.get("href", "").startswith("https://i.ytimg.com/vi/")
    assert cover.get("href", "").endswith("/hqdefault.jpg")


def _with_avatars(client):
    """Give both channels avatars, as the downloader's art backfill would."""
    with client_sessions[-1]() as db:
        db.get(Channel, CID).thumbnail_url = "https://yt3.example/tech.jpg"
        db.get(Channel, CID2).thumbnail_url = "https://yt3.example/other.jpg"
        db.commit()


def test_show_cover_is_the_feeds_channel_avatars(client):
    _with_avatars(client)
    all_cover = _child(_channel(client.get(f"/podcast/{TOKEN}/all.xml").content), f"{{{ITUNES}}}image").get("href")
    tech_cover = _child(_channel(client.get(f"/podcast/{TOKEN}/tech.xml").content), f"{{{ITUNES}}}image").get("href")
    assert all_cover and all_cover.startswith(f"http://localhost:8000/podcast/{TOKEN}/cover/all.jpg?v=")
    assert tech_cover and tech_cover.startswith(f"http://localhost:8000/podcast/{TOKEN}/cover/tech.jpg?v=")
    # Different channels, different art; each episode still has its own.
    assert all_cover.split("v=")[1] != tech_cover.split("v=")[1]


def test_show_cover_image_draws_the_avatars(client, monkeypatch):
    from PIL import Image

    from youtube_subs_opml.web.services import podcast_cover

    _with_avatars(client)
    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        return Image.new("RGB", (88, 88), (200, 0, 0) if "tech" in url else (0, 0, 200))

    monkeypatch.setattr(podcast_cover, "_fetch", fake_fetch)
    podcast_cover._cache.clear()
    resp = client.get(f"/podcast/{TOKEN}/cover/all.jpg?v=whatever")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    img = Image.open(io.BytesIO(resp.content))
    assert img.size == (podcast_cover.SIZE, podcast_cover.SIZE)
    assert sorted(fetched) == ["https://yt3.example/other.jpg", "https://yt3.example/tech.jpg"]

    # Drawn once, then served from memory.
    client.get(f"/podcast/{TOKEN}/cover/all.jpg")
    assert len(fetched) == 2

    assert client.get(f"/podcast/{TOKEN}/cover/tech.jpg").status_code == 200
    assert client.get(f"/podcast/{TOKEN}/cover/nope.jpg").status_code == 404
    assert client.get("/podcast/bad/cover/all.jpg").status_code == 404


def test_show_cover_image_404s_without_avatars(client):
    assert client.get(f"/podcast/{TOKEN}/cover/all.jpg").status_code == 404


def test_category_feed_scopes_to_category(client):
    resp = client.get(f"/podcast/{TOKEN}/tech.xml")
    assert resp.status_code == 200
    assert set(_items_by_guid(resp.content)) == {"withaudio001"}  # otheraud is not in 'tech'


def test_unknown_token_404(client):
    assert client.get("/podcast/bad/all.xml").status_code == 404


def test_unknown_category_404(client):
    assert client.get(f"/podcast/{TOKEN}/nope.xml").status_code == 404


def test_media_serves_full_and_range(client):
    full = client.get(f"/media/{TOKEN}/withaudio001.m4a")
    assert full.status_code == 200
    assert full.content == b"AUDIODATA-0123456789"
    assert full.headers.get("content-type") == "audio/x-m4a"

    ranged = client.get(f"/media/{TOKEN}/withaudio001.m4a", headers={"Range": "bytes=0-3"})
    assert ranged.status_code == 206
    assert ranged.content == b"AUDI"
    assert ranged.headers["content-range"] == "bytes 0-3/20"


def test_media_404_without_audio(client):
    assert client.get(f"/media/{TOKEN}/noaudio00001.m4a").status_code == 404


def test_media_404_when_not_subscribed(client):
    assert client.get(f"/media/{TOKEN}/UCnope.m4a").status_code == 404


def test_media_404_when_file_missing(client, audio_file):
    audio_file.unlink()
    assert client.get(f"/media/{TOKEN}/withaudio001.m4a").status_code == 404


# --- SponsorBlock cuts ------------------------------------------------------


@pytest.fixture
def cut_file(client, tmp_path):
    """A cut copy of withaudio001 for the default podcast kinds."""
    p = tmp_path / "cut.m4a"
    p.write_bytes(b"CUTAUDIO")
    with client_sessions[-1]() as db:
        db.add(
            AudioCut(
                video_id="withaudio001",
                categories="sponsor,selfpromo,interaction",
                segments="10.0-70.0",
                path=str(p),
                size_bytes=8,
                duration_seconds=3601,
                checked_at=datetime(2026, 8, 21, tzinfo=UTC),
            )
        )
        db.commit()
    return p


def _set_podcast_mode(mode: str) -> None:
    with client_sessions[-1]() as db:
        db.get_one(User, 1).podcast_sponsorblock = mode
        db.commit()


def test_cut_copy_served_when_the_user_removes_segments(client, cut_file):
    _set_podcast_mode("remove")
    item = _items_by_guid(client.get(f"/podcast/{TOKEN}/all.xml").content)["withaudio001"]
    assert _child(item, "enclosure").get("length") == "8"
    assert _text(item, f"{{{ITUNES}}}duration") == "1:00:01"
    assert client.get(f"/media/{TOKEN}/withaudio001.m4a").content == b"CUTAUDIO"


def test_original_served_when_segments_are_left_in(client, cut_file):
    item = _items_by_guid(client.get(f"/podcast/{TOKEN}/all.xml").content)["withaudio001"]
    assert _child(item, "enclosure").get("length") == "20"
    assert client.get(f"/media/{TOKEN}/withaudio001.m4a").content == b"AUDIODATA-0123456789"


def test_original_served_when_the_cut_copy_is_missing(client, cut_file):
    _set_podcast_mode("remove")
    cut_file.unlink()
    assert client.get(f"/media/{TOKEN}/withaudio001.m4a").content == b"AUDIODATA-0123456789"
