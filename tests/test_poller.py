"""Poller politeness: browser UA, retry-with-backoff on throttling, and a
spaced-out sweep so ~50 channels don't burst YouTube into rate-limiting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.opml import FEED_URL
from youtube_subs_opml.web.db import Base, make_session_factory
from youtube_subs_opml.web.models import Channel, ChannelFeedCache, PlaylistVideo, Subscription, Video, VideoShort
from youtube_subs_opml.web.services import poller, uploads_api

FEED = (
    b'<?xml version="1.0"?>'
    b'<feed xmlns="http://www.w3.org/2005/Atom" '
    b'xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
    b"<entry><yt:videoId>vidAAAA1111</yt:videoId><title>Hi</title>"
    b"<published>2026-08-20T09:00:00+00:00</published></entry></feed>"
)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("LOCAL_MODE", "1")
    monkeypatch.setenv("POLL_CHANNEL_DELAY_SECONDS", "0")  # no real sleeping
    monkeypatch.setenv("POLL_MAX_RETRIES", "2")
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    config.get_settings.cache_clear()
    poller._api_fallback_at.clear()
    poller._polled_at.clear()
    monkeypatch.setattr(poller, "_rss_breaker", poller._RetryBreaker())
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(
        engine,
        tables=[
            Base.metadata.tables[t.__tablename__]
            for t in (Channel, Video, Subscription, ChannelFeedCache, VideoShort, PlaylistVideo)
        ],
    )
    session = make_session_factory(engine)()
    try:
        yield session
    finally:
        session.close()


def _resp(status: int, url: str, content: bytes = b"") -> httpx.Response:
    return httpx.Response(status, content=content, request=httpx.Request("GET", url))


class FakeClient:
    """Serves a scripted list of responses per URL, in order."""

    def __init__(self, script: dict[str, list[httpx.Response]]):
        self.script = script
        self.calls: list[str] = []
        self.sent_headers: list[dict[str, str]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        self.calls.append(url)
        self.sent_headers.append(headers or {})
        return self.script[url].pop(0)

    def close(self) -> None:  # pragma: no cover - trivial
        pass


def test_user_agent_is_browser_like():
    assert "Mozilla" in poller._new_client().headers["User-Agent"]


def test_retries_transient_then_succeeds(db, monkeypatch):
    url = FEED_URL.format(channel_id="UCchannel00000000000001")
    fake = FakeClient({url: [_resp(404, url), _resp(200, url, FEED)]})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    new = poller.poll_channel("UCchannel00000000000001", db)
    db.commit()  # the caller's job, as in poll_all_channels

    assert new == 1  # recovered on retry and parsed the entry
    assert len(fake.calls) == 2
    assert db.execute(select(Video.video_id)).scalars().all() == ["vidAAAA1111"]


def test_poll_warms_the_feed_cache(db, monkeypatch):
    cid = "UCchannel00000000000001"
    url = FEED_URL.format(channel_id=cid)
    fake = FakeClient({url: [_resp(200, url, FEED)]})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    poller.poll_channel(cid, db)
    db.commit()

    # The raw XML is stored so the feed proxy can serve it without hitting YouTube.
    assert db.get(ChannelFeedCache, cid).xml == FEED


def test_failed_poll_does_not_touch_cache(db, monkeypatch):
    cid = "UCchannel00000000000009"
    url = FEED_URL.format(channel_id=cid)
    fake = FakeClient({url: [_resp(500, url), _resp(500, url), _resp(500, url)]})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 0
    db.commit()
    assert db.get(ChannelFeedCache, cid) is None  # nothing cached on failure


def test_gives_up_after_max_retries(db, monkeypatch):
    url = FEED_URL.format(channel_id="UCchannel00000000000002")
    fake = FakeClient({url: [_resp(500, url), _resp(500, url), _resp(500, url)]})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    new = poller.poll_channel("UCchannel00000000000002", db)

    assert new == 0  # logged and skipped, not raised
    assert len(fake.calls) == 3  # initial + 2 retries


def test_poll_all_spaces_out_requests(db, monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("POLL_CHANNEL_DELAY_SECONDS", "3")
    config.get_settings.cache_clear()

    c1 = "UCchannel00000000000001"
    c2 = "UCchannel00000000000002"
    db.add(Subscription(user_id=1, channel_id=c1))
    db.add(Subscription(user_id=1, channel_id=c2))
    db.commit()

    fake = FakeClient(
        {
            FEED_URL.format(channel_id=c1): [_resp(200, "u", FEED)],
            FEED_URL.format(channel_id=c2): [_resp(200, "u", FEED)],
        }
    )
    monkeypatch.setattr(poller, "_new_client", lambda: fake)
    monkeypatch.setattr(poller, "enqueue_pending", lambda db: 0)  # isolate spacing
    sleeps: list[float] = []
    monkeypatch.setattr(poller.time, "sleep", lambda s: sleeps.append(s))

    poller.poll_all_channels(db)

    # Two channels -> exactly one inter-channel sleep, and it respects the delay.
    assert len(sleeps) == 1
    assert sleeps[0] >= 3.0


def test_poll_interval_stretches_with_time_since_last_upload():
    now = datetime(2026, 9, 27, tzinfo=UTC)
    base = timedelta(minutes=20)

    def interval(days_quiet: float) -> timedelta:
        return poller._poll_interval([now - timedelta(days=days_quiet)], now, base)

    assert poller._poll_interval([], now, base) == base  # unknown: treat as active
    assert interval(2) == base
    assert interval(30) == base
    assert interval(90) == timedelta(hours=1)
    assert timedelta(hours=4) < interval(365) < timedelta(hours=4, minutes=5)
    assert interval(5 * 365) == timedelta(hours=12)
    # A premiere scheduled in the future is as active as it gets.
    assert interval(-1) == base


def test_poll_interval_follows_the_usual_gap_between_uploads():
    now = datetime(2026, 9, 27, tzinfo=UTC)
    base = timedelta(minutes=20)

    def interval(*days_ago: float) -> timedelta:
        return poller._poll_interval([now - timedelta(days=d) for d in days_ago], now, base)

    # Twice a year stays slow even right after an upload.
    assert interval(1, 181, 361, 541) == timedelta(hours=2)
    # One long break doesn't slow down a weekly channel...
    assert interval(1, 8, 15, 22, 29, 400) == base
    # ...and one returning from years away is back to every sweep once most
    # of its recent gaps are short again.
    assert interval(1, 8, 15, 1100, 1500) > base
    assert interval(1, 8, 15, 22, 1100, 1500) == base
    # Gone quiet for longer than its usual gap: the silence wins.
    assert interval(90, 97, 104) == timedelta(hours=1)


def _feed(video_id: str, published: datetime) -> bytes:
    return (
        '<?xml version="1.0"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
        f"<entry><yt:videoId>{video_id}</yt:videoId><title>t</title>"
        f"<published>{published.isoformat()}</published></entry></feed>"
    ).encode()


def _sweep_setup(db, monkeypatch, channels: dict[str, list[bytes]]) -> FakeClient:
    for cid in channels:
        db.add(Subscription(user_id=1, channel_id=cid))
    db.commit()
    fake = FakeClient(
        {FEED_URL.format(channel_id=cid): [_resp(200, "u", f) for f in feeds] for cid, feeds in channels.items()}
    )
    monkeypatch.setattr(poller, "_new_client", lambda: fake)
    monkeypatch.setattr(poller, "enqueue_pending", lambda db: 0)
    return fake


def test_sweep_polls_dormant_channels_less_often(db, monkeypatch):
    now = datetime.now(UTC)
    active, dormant = "UCchannel00000000000001", "UCchannel00000000000002"
    active_feed = _feed("vidActive001", now - timedelta(days=2))
    dormant_feed = _feed("vidDormant01", now - timedelta(days=3 * 365))
    fake = _sweep_setup(
        db,
        monkeypatch,
        {
            active: [active_feed] * 3,
            dormant: [dormant_feed] * 2,
        },
    )

    poller.poll_all_channels(db)  # first sweep polls everything
    poller.poll_all_channels(db)  # the dormant channel isn't due again yet
    assert fake.calls.count(FEED_URL.format(channel_id=active)) == 2
    assert fake.calls.count(FEED_URL.format(channel_id=dormant)) == 1

    # Once its (12 hour) interval has passed, it's polled again.
    poller._polled_at[dormant] -= timedelta(hours=12).total_seconds()
    poller.poll_all_channels(db)
    assert fake.calls.count(FEED_URL.format(channel_id=active)) == 3
    assert fake.calls.count(FEED_URL.format(channel_id=dormant)) == 2


def test_rare_uploader_stays_slow_after_a_new_upload(db, monkeypatch):
    now = datetime.now(UTC)
    cid = "UCchannel00000000000001"
    for i, days in enumerate((180, 360)):
        db.add(Video(video_id=f"vidOld00000{i}", channel_id=cid, published_at=now - timedelta(days=days)))
    fake = _sweep_setup(db, monkeypatch, {cid: [_feed("vidNew000001", now)] * 2})

    poller.poll_all_channels(db)  # finds the new upload
    poller.poll_all_channels(db)  # still ~6 months between uploads: not due

    assert fake.calls.count(FEED_URL.format(channel_id=cid)) == 1


def test_failed_poll_still_waits_out_the_interval(db, monkeypatch):
    cid = "UCchannel00000000000001"
    db.add(
        Video(
            video_id="vidOld000001",
            channel_id=cid,
            published_at=datetime.now(UTC) - timedelta(days=800),
        )
    )
    db.add(Subscription(user_id=1, channel_id=cid))
    db.commit()
    url = FEED_URL.format(channel_id=cid)
    fake = FakeClient({url: [_resp(500, url)] * 6})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)
    monkeypatch.setattr(poller, "enqueue_pending", lambda db: 0)

    poller.poll_all_channels(db)
    poller.poll_all_channels(db)

    assert fake.calls == [url] * 3  # one poll's worth of retries, not two


def test_warm_polls_only_uncached_channels(db, monkeypatch):
    cached, fresh, ignored = "UCcached", "UCfresh", "UCignored"
    db.add(Subscription(user_id=1, channel_id=cached))
    db.add(Subscription(user_id=1, channel_id=fresh))
    db.add(Subscription(user_id=1, channel_id=ignored, ignored=True))
    db.add(ChannelFeedCache(channel_id=cached, xml=FEED))
    db.commit()

    url = FEED_URL.format(channel_id=fresh)
    fake = FakeClient({url: [_resp(200, url, FEED)]})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)
    monkeypatch.setattr(poller, "enqueue_pending", lambda db: 0)

    assert poller.warm_uncached_channels(db) == 1

    assert fake.calls == [url]
    assert db.get(ChannelFeedCache, fresh).xml == FEED


def test_warm_tries_a_failing_channel_once(db, monkeypatch):
    cid = "UCchannel00000000000009"
    db.add(Subscription(user_id=1, channel_id=cid))
    db.commit()
    url = FEED_URL.format(channel_id=cid)
    fake = FakeClient({url: [_resp(500, url)] * 3})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    # Still uncached afterwards, but not re-polled in a loop: the sweep owns it now.
    assert poller.warm_uncached_channels(db) == 0
    assert len(fake.calls) == 3  # initial + 2 retries, once


def test_warm_picks_up_channels_added_mid_run(db, monkeypatch):
    first, second = "UCfirst", "UCsecond"
    db.add(Subscription(user_id=1, channel_id=first))
    db.commit()

    polled: list[str] = []

    def poll(cid, db, client):
        polled.append(cid)
        if cid == first:
            # Another request subscribes to a new channel while this job runs.
            db.add(Subscription(user_id=1, channel_id=second))
        db.add(ChannelFeedCache(channel_id=cid, xml=FEED))
        return 0

    monkeypatch.setattr(poller, "poll_channel", poll)
    poller.warm_uncached_channels(db)

    assert polled == [first, second]


# --- Data API fallback -------------------------------------------------------

API_ITEMS = {
    "items": [
        {
            "snippet": {
                "publishedAt": "2026-09-26T22:30:00Z",
                "channelTitle": "Fallback Channel",
                "title": "From the API",
                "description": "desc",
                "videoOwnerChannelId": "UCchannel00000000000001",
                "resourceId": {"kind": "youtube#video", "videoId": "vidBBBB2222"},
            },
            "contentDetails": {
                "videoId": "vidBBBB2222",
                "videoPublishedAt": "2026-09-26T22:26:23Z",
            },
        },
    ]
}


def _api_client(cid: str, rss: list[httpx.Response], api: list[httpx.Response]) -> FakeClient:
    return FakeClient(
        {
            FEED_URL.format(channel_id=cid): rss,
            uploads_api.uploads_url(cid): api,
        }
    )


def _with_api_key(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    config.get_settings.cache_clear()


def test_failed_rss_falls_back_to_the_data_api(db, monkeypatch):
    _with_api_key(monkeypatch)
    cid = "UCchannel00000000000001"
    api_url = uploads_api.uploads_url(cid)
    fake = _api_client(
        cid, [_resp(404, "u")] * 3, [httpx.Response(200, json=API_ITEMS, request=httpx.Request("GET", api_url))]
    )
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 1
    db.commit()

    assert fake.calls[-1] == api_url
    # The key travels in a header, not the (traced) URL.
    assert fake.sent_headers[-1] == {"X-Goog-Api-Key": "test-key"}
    assert "test-key" not in api_url
    video = db.get(Video, "vidBBBB2222")
    assert video.title == "From the API"
    assert video.published_at.isoformat().startswith("2026-09-26T22:26:23")
    assert b"yt:video:vidBBBB2222" in db.get(ChannelFeedCache, cid).xml


def test_api_fallback_is_spaced_per_channel(db, monkeypatch):
    _with_api_key(monkeypatch)
    cid = "UCchannel00000000000001"
    api_url = uploads_api.uploads_url(cid)
    ok = httpx.Response(200, json=API_ITEMS, request=httpx.Request("GET", api_url))
    fake = _api_client(cid, [_resp(404, "u")] * 6, [ok])
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    poller.poll_channel(cid, db)
    poller.poll_channel(cid, db)  # next sweep, inside the interval

    assert fake.calls.count(api_url) == 1


def test_api_failure_counts_toward_the_interval(db, monkeypatch):
    _with_api_key(monkeypatch)
    cid = "UCchannel00000000000001"
    api_url = uploads_api.uploads_url(cid)
    fake = _api_client(cid, [_resp(404, "u")] * 6, [_resp(403, api_url)])
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 0
    assert poller.poll_channel(cid, db) == 0  # an exhausted quota isn't retried each sweep
    db.commit()

    assert fake.calls.count(api_url) == 1
    assert db.get(ChannelFeedCache, cid) is None


def test_no_api_key_means_no_fallback(db, monkeypatch):
    cid = "UCchannel00000000000001"
    fake = _api_client(cid, [_resp(404, "u")] * 3, [])
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 0
    assert uploads_api.uploads_url(cid) not in fake.calls


def test_nebula_never_falls_back(db, monkeypatch):
    from youtube_subs_opml import nebula

    _with_api_key(monkeypatch)
    cid = "nebula-channel"
    db.add(Channel(channel_id=cid, title="Neb", platform=nebula.PLATFORM))
    db.commit()
    url = nebula.feed_url(cid)
    fake = FakeClient({url: [_resp(500, url)] * 3})
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 0
    assert fake.calls == [url] * 3


# --- Retry breaker -----------------------------------------------------------


def _channel(n: int) -> str:
    return f"UCbreaker{n:014d}"


def _breaker_client(outcomes: list[bool]) -> tuple[FakeClient, list[str]]:
    """One channel per outcome: a working feed, or one that 404s on every request."""
    cids = [_channel(i) for i in range(len(outcomes))]
    return FakeClient(
        {
            FEED_URL.format(channel_id=cid): [_resp(200, "u", FEED)] if ok else [_resp(404, "u")] * 3
            for cid, ok in zip(cids, outcomes, strict=True)
        }
    ), cids


def _poll_each(db, monkeypatch, fake: FakeClient, cids: list[str]) -> list[int]:
    """How many requests each channel's poll made."""
    monkeypatch.setattr(poller, "_new_client", lambda: fake)
    counts = []
    for cid in cids:
        before = len(fake.calls)
        poller.poll_channel(cid, db)
        counts.append(len(fake.calls) - before)
    return counts


def test_retries_stop_after_a_run_of_failing_channels(db, monkeypatch):
    fake, cids = _breaker_client([False] * 7)

    # The fifth failure trips it, so that channel doesn't retry either.
    assert _poll_each(db, monkeypatch, fake, cids) == [3, 3, 3, 3, 1, 1, 1]
    assert poller._rss_breaker.tripped


def test_a_working_channel_breaks_the_run(db, monkeypatch):
    fake, cids = _breaker_client([False] * 4 + [True] + [False] * 4)

    assert _poll_each(db, monkeypatch, fake, cids) == [3, 3, 3, 3, 1, 3, 3, 3, 3]
    assert not poller._rss_breaker.tripped


def test_a_retry_that_recovers_still_counts_as_a_failure(db, monkeypatch):
    # A throttled IP occasionally gets through on a retry; the first request
    # still failed, which is what the breaker counts.
    cids = [_channel(i) for i in range(5)]
    fake = FakeClient({FEED_URL.format(channel_id=cid): [_resp(404, "u"), _resp(200, "u", FEED)] for cid in cids})

    assert _poll_each(db, monkeypatch, fake, cids) == [2, 2, 2, 2, 1]
    assert poller._rss_breaker.tripped


def test_retries_come_back_after_a_run_of_working_channels(db, monkeypatch):
    poller._rss_breaker.tripped = True
    fake, cids = _breaker_client([True] * 4 + [False] + [True] * 5 + [False])

    # One failure while tripped restarts the count; five successes reset it.
    assert _poll_each(db, monkeypatch, fake, cids) == [1] * 10 + [3]
    assert not poller._rss_breaker.tripped


def test_tripped_breaker_falls_back_after_one_request(db, monkeypatch):
    _with_api_key(monkeypatch)
    poller._rss_breaker.tripped = True
    cid = "UCchannel00000000000001"
    api_url = uploads_api.uploads_url(cid)
    fake = _api_client(
        cid, [_resp(404, "u")], [httpx.Response(200, json=API_ITEMS, request=httpx.Request("GET", api_url))]
    )
    monkeypatch.setattr(poller, "_new_client", lambda: fake)

    assert poller.poll_channel(cid, db) == 1
    assert fake.calls == [FEED_URL.format(channel_id=cid), api_url]


def test_network_errors_trip_the_breaker_too(db, monkeypatch):
    cids = [_channel(i) for i in range(6)]

    class Unreachable(FakeClient):
        def get(self, url, headers=None):
            self.calls.append(url)
            raise httpx.ConnectError("boom", request=httpx.Request("GET", url))

    fake = Unreachable({})
    assert _poll_each(db, monkeypatch, fake, cids) == [3, 3, 3, 3, 1, 1]


def test_nebula_failures_leave_the_breaker_alone(db, monkeypatch):
    from youtube_subs_opml import nebula

    cids = [f"nebula-{i}" for i in range(6)]
    for cid in cids:
        db.add(Channel(channel_id=cid, title=cid, platform=nebula.PLATFORM))
    db.commit()
    fake = FakeClient({nebula.feed_url(cid): [_resp(500, "u")] * 3 for cid in cids})

    assert _poll_each(db, monkeypatch, fake, cids) == [3] * 6
    assert not poller._rss_breaker.tripped


def test_feed_clears_the_backfill_flag(db, monkeypatch):
    # The history backfill found it first; showing up on the feed makes it a
    # regular, archivable upload.
    cid = "UCchannel00000000000001"
    db.add(
        Video(
            video_id="vidAAAA1111",
            channel_id=cid,
            title="Hi",
            published_at=datetime(2026, 8, 20, 9, tzinfo=UTC),
            backfilled=True,
        )
    )
    db.add(Video(video_id="vidOLD00001", channel_id=cid, title="Old", backfilled=True))
    db.commit()
    url = FEED_URL.format(channel_id=cid)
    monkeypatch.setattr(poller, "_new_client", lambda: FakeClient({url: [_resp(200, url, FEED)]}))

    assert poller.poll_channel(cid, db) == 0  # nothing new
    db.commit()
    assert db.get_one(Video, "vidAAAA1111").backfilled is False
    assert db.get_one(Video, "vidOLD00001").backfilled is True  # not on the feed


SHORTS_FEED = (
    b'<?xml version="1.0"?>'
    b'<feed xmlns="http://www.w3.org/2005/Atom" '
    b'xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
    b"<entry><yt:videoId>shortAAA111</yt:videoId><yt:channelId>UCchannel00000000000001</yt:channelId>"
    b'<title>A short</title><link rel="alternate" href="https://www.youtube.com/shorts/shortAAA111"/>'
    b"<published>2026-08-20T09:00:00+00:00</published></entry>"
    b"<entry><yt:videoId>regularB222</yt:videoId><yt:channelId>UCchannel00000000000001</yt:channelId>"
    b'<title>A video</title><link rel="alternate" href="https://www.youtube.com/watch?v=regularB222"/>'
    b"<published>2026-08-19T09:00:00+00:00</published></entry></feed>"
)


def test_poll_records_shorts_the_feed_links_as_shorts(db, monkeypatch):
    cid = "UCchannel00000000000001"
    url = FEED_URL.format(channel_id=cid)
    monkeypatch.setattr(poller, "_new_client", lambda: FakeClient({url: [_resp(200, url, SHORTS_FEED)]}))

    poller.poll_channel(cid, db)
    db.commit()

    # Only the Short is recorded: a /watch link is left for the probe to classify.
    assert {(r.video_id, r.is_short) for r in db.execute(select(VideoShort)).scalars()} == {("shortAAA111", True)}


def test_playlist_poll_records_shorts_too(db, monkeypatch):
    from youtube_subs_opml import playlists

    pid = "PLplaylist0000000000000000000000001"
    db.add(Channel(channel_id=pid, title="P", platform=playlists.PLATFORM))
    db.commit()
    url = playlists.feed_url(pid)
    monkeypatch.setattr(poller, "_new_client", lambda: FakeClient({url: [_resp(200, url, SHORTS_FEED)]}))

    poller.poll_channel(pid, db)
    db.commit()

    assert db.execute(select(VideoShort.video_id).where(VideoShort.is_short.is_(True))).scalars().all() == [
        "shortAAA111"
    ]
