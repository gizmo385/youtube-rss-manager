"""Scheduled poller: persist videos from channel RSS.

Deliberately separate from ``routes/feed.py``. The feed proxy is pull-driven —
it only runs when an RSS reader requests a channel — which would tie the
archive to the reader's schedule and to which OPML feeds happen to be
subscribed. Unsubscribing a category in FreshRSS would silently stop downloads.

This runs on its own interval and upserts into ``videos`` regardless.

Known bound: YouTube's channel feed returns only the ~15 most recent entries.
A channel publishing more than that between polls loses the overflow
permanently, which is why ``poll_interval_minutes`` defaults to 20 rather than
matching the 6-hour subscription sync.

When a YouTube feed fails even after retries, and ``YOUTUBE_API_KEY`` is set, the
channel's uploads are read from the Data API instead (see ``uploads_api``), at
most once per channel per ``youtube_api_fallback_interval_minutes``.

YouTube's RSS outages block this server's IP rather than particular channels,
and retries almost never get through (about 3% did in the nightly outages of
late September 2026), so they only add requests and backoff. After
``_BREAKER_STREAK`` YouTube channels in a row fail their first request, retries
are turned off: each channel gets one request and then falls back. They come
back on after the same number of first requests in a row succeed. See
``_RetryBreaker``.

Channels that upload rarely are polled less often: anything that uploaded in
the last month, and usually uploads at least monthly, is polled every sweep.
Past that the interval stretches with the channel's typical gap between uploads
or with how long it has now been quiet, whichever is longer (see
``_poll_interval``), up to 12 hours for channels dormant for years.

Nebula channels are polled on the same sweep, but only to warm the feed cache:
nothing on Nebula is downloadable, so their entries aren't recorded as videos.

Followed YouTube playlists are polled like channels, from the playlist's own
feed (see ``youtube_subs_opml.playlists``). Their entries are recorded as videos
of the channels that uploaded them, plus a ``playlist_videos`` row each. Having
no videos of their own, they never count as dormant and are polled every sweep.

A playlist's feed is its *first* 15 items in the owner's order, not its newest,
and a series usually adds each episode at the end. So when a playlist's feed
comes back full and ``YOUTUBE_API_KEY`` is set, its newest items are read from
the Data API instead, paging through the whole playlist, at most once per
playlist per ``youtube_playlist_api_interval_minutes``. In between, the cached
feed from the last API read is kept rather than replaced by the RSS one.
"""

from __future__ import annotations

import logging
import random
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import NamedTuple
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from youtube_subs_opml import metrics, nebula, playlists
from youtube_subs_opml.opml import FEED_URL
from youtube_subs_opml.tracing import record_failure

from ..config import get_settings
from ..models import Channel, ChannelFeedCache, PlaylistVideo, Subscription, Video
from . import uploads_api
from .archive import enqueue_pending
from .feed_cache import store_feed
from .shorts import record_verdicts

logger = logging.getLogger(__name__)

_ATOM = "http://www.w3.org/2005/Atom"
_YT = "http://www.youtube.com/xml/schemas/2015"
_MEDIA = "http://search.yahoo.com/mrss/"
_TIMEOUT = 15.0

# YouTube is noticeably friendlier to a browser-like UA than to httpx's default.
_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
# Statuses YouTube returns when soft-throttling a busy IP. 404 is included
# because a throttled feed 404s intermittently (the same channel returns 200
# moments later), so a retry usually clears it; a genuinely dead channel just
# costs a couple of extra requests per sweep.
_RETRY_STATUSES = frozenset({404, 429, 500, 502, 503})

# channel_id -> time.monotonic() of its last Data API fallback. In memory: the
# web app is a single process, and a restart costs at most one extra quota unit
# per channel.
_api_fallback_at: dict[str, float] = {}

# playlist_id -> time.monotonic() of its last full read from the Data API
# because its feed was full (see ``_long_playlist``). In memory, as above.
_playlist_api_at: dict[str, float] = {}

# channel_id -> time.monotonic() of its last poll in a sweep. In memory for the
# same reason: after a restart every channel is simply due again.
_polled_at: dict[str, float] = {}

# A channel whose usual gap between uploads, or current silence, is longer
# than this is polled less than every sweep, stretching linearly: 3 months is
# polled hourly, a year about every 4 hours.
_DORMANT_AFTER_DAYS = 30
# How many recent gaps between uploads make up a channel's usual gap. Their
# median, so one long break (or one burst) doesn't swing it, and a channel that
# comes back from years away is on every sweep again after a few uploads.
_RECENT_GAPS = 5
_MAX_POLL_INTERVAL = timedelta(hours=12)

# How many YouTube channels in a row must fail their first request to turn
# retries off, and succeed to turn them back on. During an outage about 1 in 5
# first requests still succeeds, so 5 successes in a row almost never happen
# before it ends (0.2^5); outside one, 5 failures in a row never have.
_BREAKER_STREAK = 5


class _RetryBreaker:
    """Turns RSS retries off while YouTube is failing nearly every request.

    Fed the result of each YouTube channel's first request only, so a channel
    counts once however many retries it gets. While tripped, each channel still
    gets that one request: it's how recovery is noticed, and the ones that get
    through don't use Data API quota. In memory: a restart starts with retries
    on, and a still-running outage trips it again within a few channels.
    """

    def __init__(self) -> None:
        self.tripped = False
        # First requests in a row that went against the current state:
        # failures while retries are on, successes while they're off.
        self._streak = 0

    def record(self, ok: bool) -> None:
        if ok == self.tripped:
            self._streak += 1
        else:
            self._streak = 0
        if self._streak < _BREAKER_STREAK:
            return
        self.tripped = not self.tripped
        self._streak = 0
        if self.tripped:
            logger.warning("YouTube RSS failed for %d channels in a row: turning retries off", _BREAKER_STREAK)
        else:
            logger.info("YouTube RSS worked for %d channels in a row: retries back on", _BREAKER_STREAK)
        metrics.feed_retry_breaker.add(1, {"state": "tripped" if self.tripped else "reset"})


_rss_breaker = _RetryBreaker()


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": _USER_AGENT},
    )


def _sleep_backoff(base_delay: float, attempt: int) -> None:
    """Exponential backoff with jitter. A no-op when base_delay is 0."""
    if base_delay <= 0:
        return
    time.sleep(base_delay * (2**attempt) + random.uniform(0, base_delay))


def _fetch_feed(
    url: str,
    client: httpx.Client,
    *,
    max_retries: int,
    base_delay: float,
    platform: str = "youtube",
    breaker: _RetryBreaker | None = None,
) -> httpx.Response:
    """Fetch one channel feed, retrying transient throttling responses.

    Every attempt is counted in ``yt_rss_feed_fetch_attempts``, so throttling
    that a retry papers over still shows up. With a ``breaker``, the first
    attempt's result is fed to it, and there are no retries while it's tripped
    (including when this attempt is the one that trips it).

    Raises ``httpx.HTTPError`` once retries are exhausted, for the caller to log.
    """
    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url)
        except httpx.RequestError:
            metrics.feed_fetch_attempts.add(
                1, {"platform": platform, "status": "network_error", "attempt": attempt + 1}
            )
            if breaker is not None and attempt == 0:
                breaker.record(ok=False)
            if attempt >= max_retries or (breaker is not None and breaker.tripped):
                raise
            _sleep_backoff(base_delay, attempt)
            continue
        metrics.feed_fetch_attempts.add(
            1, {"platform": platform, "status": str(resp.status_code), "attempt": attempt + 1}
        )
        if breaker is not None and attempt == 0:
            breaker.record(ok=resp.is_success)
        retries_off = breaker is not None and breaker.tripped
        if resp.status_code in _RETRY_STATUSES and attempt < max_retries and not retries_off:
            _sleep_backoff(base_delay, attempt)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError("unreachable")  # pragma: no cover


class _Entry(NamedTuple):
    video_id: str
    title: str
    published: datetime | None
    # The channel that uploaded it: on a playlist's feed, not necessarily the
    # playlist's owner. Empty if the entry doesn't say.
    channel_id: str = ""
    author: str = ""
    # ``media:group/media:description``; None if the entry hasn't one.
    description: str | None = None
    # The entry's ``link rel="alternate"``. YouTube links a Short as
    # ``/shorts/{id}`` rather than ``/watch?v={id}``.
    link: str = ""

    @property
    def is_short(self) -> bool:
        return urlsplit(self.link).path.startswith("/shorts/")


def _alternate_link(entry: ET.Element) -> str:
    for link in entry.findall(f"{{{_ATOM}}}link"):
        if link.get("rel", "alternate") == "alternate":
            return link.get("href", "")
    return ""


def _mark_feed_shorts(db: Session, entries: list[_Entry]) -> None:
    """Record the entries the feed links as Shorts, so the Watch tab and
    channel pages can hide them without probing. Only ever marks a Short: a
    ``/watch`` link isn't taken as proof of a regular video, which is left to
    ``services.shorts`` to classify."""
    record_verdicts(db, {e.video_id: True for e in entries if e.is_short}, overwrite=True)


def _parse_entries(xml_bytes: bytes) -> list[_Entry]:
    """Extract the entries of a channel or playlist feed."""
    root = ET.fromstring(xml_bytes)
    out: list[_Entry] = []
    for entry in root.findall(f"{{{_ATOM}}}entry"):
        vid_el = entry.find(f"{{{_YT}}}videoId")
        if vid_el is None or not vid_el.text:
            continue
        title_el = entry.find(f"{{{_ATOM}}}title")
        pub_el = entry.find(f"{{{_ATOM}}}published")
        published: datetime | None = None
        if pub_el is not None and pub_el.text:
            try:
                published = datetime.fromisoformat(pub_el.text)
            except ValueError:
                logger.warning("Unparseable published date: %s", pub_el.text)
        out.append(
            _Entry(
                vid_el.text,
                (title_el.text or "") if title_el is not None else "",
                published,
                entry.findtext(f"{{{_YT}}}channelId") or "",
                entry.findtext(f"{{{_ATOM}}}author/{{{_ATOM}}}name") or "",
                entry.findtext(f"{{{_MEDIA}}}group/{{{_MEDIA}}}description"),
                _alternate_link(entry),
            )
        )
    return out


def poll_channel(channel_id: str, db: Session, client: httpx.Client | None = None) -> int:
    """Fetch one channel's feed and upsert its videos. Returns new video count.

    Pass a shared ``client`` when polling many channels; otherwise a throwaway
    one is created so callers (e.g. a manual single-channel poll) stay simple.
    """
    settings = get_settings()
    channel = db.get(Channel, channel_id)
    platform = channel.platform if channel is not None else "youtube"
    is_nebula = platform == nebula.PLATFORM
    is_playlist = platform == playlists.PLATFORM
    if is_nebula:
        url = nebula.feed_url(channel_id)
    elif is_playlist:
        url = playlists.feed_url(channel_id)
    else:
        url = FEED_URL.format(channel_id=channel_id)
    channel_attrs = {
        "platform": platform,
        "channel_id": channel_id,
        "channel": (channel.title if channel is not None else "") or channel_id,
    }
    owns_client = client is None
    client = client or _new_client()
    started = time.monotonic()
    try:
        resp = _fetch_feed(
            url,
            client,
            max_retries=settings.poll_max_retries,
            base_delay=settings.poll_channel_delay_seconds,
            platform=platform,
            # Nebula's feeds don't share YouTube's outages.
            breaker=None if is_nebula else _rss_breaker,
        )
    except httpx.HTTPError as exc:
        logger.warning("Poll failed for %s: %s", channel_id, exc)
        if isinstance(exc, httpx.HTTPStatusError):
            outcome, status = "http_error", str(exc.response.status_code)
        else:
            outcome, status = "network_error", "network_error"
        _record_poll(channel_attrs, outcome, status, started)
        content = None if is_nebula else _api_fallback(channel_id, channel_attrs, client, playlist=is_playlist)
        if content is None:
            return 0
    else:
        _record_poll(channel_attrs, "ok", str(resp.status_code), started)
        content = resp.content
        if is_playlist:
            has_cache = db.get(ChannelFeedCache, channel_id) is not None
            content = _long_playlist(channel_id, content, channel_attrs, client, has_cache=has_cache)
            if content is None:
                return 0
    finally:
        if owns_client:
            client.close()

    # Warm the feed cache so the proxy can serve readers without hitting YouTube.
    # Cached regardless of whether there are new videos — an unchanged feed is
    # still what a reader should get. store_feed skips the write when unchanged.
    store_feed(db, channel_id, content)
    if is_nebula:
        return 0
    if is_playlist:
        return _record_playlist(db, channel_id, content, channel_attrs)

    entries = _parse_entries(content)
    if not entries:
        return 0
    _mark_feed_shorts(db, entries)

    ids = [e[0] for e in entries]
    known = dict(db.execute(select(Video.video_id, Video.description).where(Video.video_id.in_(ids))).tuples().all())
    # On the feed means a regular upload, archivable like any other, even if
    # the history backfill (services.history) got to it first.
    db.execute(update(Video).where(Video.video_id.in_(ids), Video.backfilled.is_(True)).values(backfilled=False))

    new = 0
    for e in entries:
        if e.video_id in known:
            # Keep up with edits: creators often add chapter timestamps to a
            # description after upload, and the player reads them from it.
            if e.description and e.description != known[e.video_id]:
                db.execute(update(Video).where(Video.video_id == e.video_id).values(description=e.description))
            continue
        db.add(
            Video(
                video_id=e.video_id,
                channel_id=channel_id,
                title=e.title,
                published_at=e.published,
                description=e.description,
            )
        )
        new += 1
    if new:
        metrics.feed_new_videos.add(new, channel_attrs)
    return new


def _record_playlist(db: Session, playlist_id: str, content: bytes, channel_attrs: dict[str, str]) -> int:
    """Record a playlist feed's videos. Returns how many are new to the playlist.

    Each video is recorded under the channel that uploaded it, with a stub
    ``channels`` row for an uploader nobody follows yet (filled in properly if
    someone does). Ones new to ``videos`` are marked ``backfilled``: a playlist
    can turn up a channel's old uploads, which mustn't be queued for anyone
    archiving that channel. The channel's own poll clears the flag on ones
    that are recent uploads after all.
    """
    entries = [e for e in _parse_entries(content) if e.channel_id]
    if not entries:
        return 0

    ids = [e.video_id for e in entries]
    known = set(db.execute(select(Video.video_id).where(Video.video_id.in_(ids))).scalars().all())
    in_playlist = set(
        db.execute(
            select(PlaylistVideo.video_id).where(
                PlaylistVideo.playlist_id == playlist_id, PlaylistVideo.video_id.in_(ids)
            )
        )
        .scalars()
        .all()
    )
    uploaders = {e.channel_id: e.author for e in entries}
    have = set(db.execute(select(Channel.channel_id).where(Channel.channel_id.in_(uploaders))).scalars().all())
    db.add_all(Channel(channel_id=cid, title=name or cid) for cid, name in uploaders.items() if cid not in have)
    # No relationship() tells the flush which of these rows the others point
    # at, so it would insert them in mapper-name order (memberships before
    # videos), breaking the foreign keys. Hence a flush after each kind.
    db.flush()

    for e in entries:
        if e.video_id not in known:
            db.add(
                Video(
                    video_id=e.video_id,
                    channel_id=e.channel_id,
                    title=e.title,
                    published_at=e.published,
                    description=e.description,
                    backfilled=True,
                )
            )
            known.add(e.video_id)
    db.flush()
    _mark_feed_shorts(db, entries)

    new = 0
    for e in entries:
        if e.video_id not in in_playlist:
            db.add(PlaylistVideo(playlist_id=playlist_id, video_id=e.video_id))
            in_playlist.add(e.video_id)
            new += 1
    if new:
        metrics.feed_new_videos.add(new, channel_attrs)
    return new


def _record_poll(channel_attrs: dict[str, str], outcome: str, status: str, started: float) -> None:
    metrics.feed_polls.add(1, {**channel_attrs, "outcome": outcome, "status": status})
    metrics.feed_poll_duration.record(
        time.monotonic() - started,
        {"platform": channel_attrs["platform"], "outcome": outcome},
    )


def _api_fallback(
    channel_id: str, channel_attrs: dict[str, str], client: httpx.Client, *, playlist: bool = False
) -> bytes | None:
    """The channel's uploads (or the playlist's items) from the Data API, after
    its RSS feed failed.

    None when no API key is configured, when this channel already fell back
    within ``youtube_api_fallback_interval_minutes``, or when the API fails too.
    A failed call still counts toward the interval, so a bad key or an exhausted
    quota isn't retried on every sweep.
    """
    settings = get_settings()
    if not settings.youtube_api_key:
        return None
    now = time.monotonic()
    last = _api_fallback_at.get(channel_id)
    if last is not None and now - last < settings.youtube_api_fallback_interval_minutes * 60:
        metrics.feed_api_fallbacks.add(1, {**channel_attrs, "outcome": "skipped"})
        return None
    _api_fallback_at[channel_id] = now
    try:
        fetch = uploads_api.fetch_playlist_feed if playlist else uploads_api.fetch_uploads_feed
        content = fetch(channel_id, client, settings.youtube_api_key, title=channel_attrs["channel"])
    except httpx.HTTPError as exc:
        reason = uploads_api.error_reason(exc.response) if isinstance(exc, httpx.HTTPStatusError) else ""
        logger.warning(
            "Data API fallback failed for %s: %s%s",
            channel_id,
            exc,
            f" ({reason})" if reason else "",
        )
        metrics.feed_api_fallbacks.add(1, {**channel_attrs, "outcome": "error"})
        return None
    logger.info("Polled %s via the Data API after its RSS feed failed", channel_id)
    metrics.feed_api_fallbacks.add(1, {**channel_attrs, "outcome": "ok"})
    return content


def _long_playlist(
    playlist_id: str, rss: bytes, channel_attrs: dict[str, str], client: httpx.Client, *, has_cache: bool
) -> bytes | None:
    """What to record for a playlist whose RSS feed was fetched.

    The RSS feed itself unless it's full (so the playlist may run past it) and
    an API key is set. Then the playlist's newest items from the Data API, at
    most once per ``youtube_playlist_api_interval_minutes``. None in between, or
    if the API fails, to keep the cached feed from the last API read rather
    than replace it with the playlist's oldest items; but the RSS feed if
    there's no cached feed yet, since something beats a 503.
    """
    settings = get_settings()
    if not settings.youtube_api_key:
        return rss
    try:
        if len(_parse_entries(rss)) < uploads_api.FEED_SIZE:
            return rss
    except ET.ParseError:
        return rss
    fallback = None if has_cache else rss
    now = time.monotonic()
    last = _playlist_api_at.get(playlist_id)
    if last is not None and now - last < settings.youtube_playlist_api_interval_minutes * 60:
        return fallback
    _playlist_api_at[playlist_id] = now
    attrs = {**channel_attrs, "reason": "long_playlist"}
    try:
        content = uploads_api.fetch_playlist_feed(
            playlist_id, client, settings.youtube_api_key, title=channel_attrs["channel"]
        )
    except httpx.HTTPError as exc:
        reason = uploads_api.error_reason(exc.response) if isinstance(exc, httpx.HTTPStatusError) else ""
        logger.warning(
            "Data API read of long playlist %s failed: %s%s", playlist_id, exc, f" ({reason})" if reason else ""
        )
        metrics.feed_api_fallbacks.add(1, {**attrs, "outcome": "error"})
        return fallback
    metrics.feed_api_fallbacks.add(1, {**attrs, "outcome": "ok"})
    return content


def _poll_interval(uploads: list[datetime], now: datetime, base: timedelta) -> timedelta:
    """How often to poll a channel, given its recent uploads (newest first).

    The channel's quiet period is the longer of its median recent gap between
    uploads and the time since its last one. ``base`` (the sweep interval) when
    that's within ``_DORMANT_AFTER_DAYS``, or when we know of no uploads yet;
    beyond that, ``base`` scaled by how many of those periods it spans, capped
    at ``_MAX_POLL_INTERVAL``.
    """
    if not uploads:
        return base
    # SQLite drops the zone.
    uploads = [u if u.tzinfo else u.replace(tzinfo=UTC) for u in uploads]
    gaps = [(newer - older).total_seconds() for newer, older in pairwise(uploads)]
    quiet = max(now - uploads[0], timedelta(seconds=median(gaps) if gaps else 0))
    scale = max(1.0, quiet / timedelta(days=_DORMANT_AFTER_DAYS))
    return min(base * scale, max(base, _MAX_POLL_INTERVAL))


def _due_channels(db: Session, channel_ids: list[str], base: timedelta) -> list[str]:
    """The channels whose poll interval has come round since their last poll.

    A sweep of slack keeps a channel from missing its turn by seconds and
    waiting a whole extra sweep, and makes a ``base`` interval mean every sweep.
    """
    ranked = (
        select(
            Video.channel_id,
            Video.published_at,
            func.row_number().over(partition_by=Video.channel_id, order_by=Video.published_at.desc()).label("rank"),
        )
        .where(Video.channel_id.in_(channel_ids), Video.published_at.is_not(None))
        .subquery()
    )
    uploads: dict[str, list[datetime]] = defaultdict(list)
    for channel_id, published in db.execute(
        select(ranked.c.channel_id, ranked.c.published_at)
        .where(ranked.c.rank <= _RECENT_GAPS + 1)
        .order_by(ranked.c.channel_id, ranked.c.rank)
    ):
        uploads[channel_id].append(published)
    now = datetime.now(UTC)
    mono = time.monotonic()
    due = []
    for channel_id in channel_ids:
        polled = _polled_at.get(channel_id)
        interval = _poll_interval(uploads[channel_id], now, base)
        if polled is None or timedelta(seconds=mono - polled) >= interval - base:
            due.append(channel_id)
    return due


def _poll_one(channel_id: str, db: Session, client: httpx.Client) -> int:
    """Poll one channel in its own transaction, so a failure can't sink the sweep."""
    try:
        new = poll_channel(channel_id, db, client)
        db.commit()
        return new
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Poll failed for channel %s", channel_id)
        db.rollback()
        return 0


def _uncached_channel_ids(db: Session) -> set[str]:
    """Subscribed, non-ignored channels with no cached feed yet."""
    return set(
        db.execute(
            select(Subscription.channel_id)
            .outerjoin(
                ChannelFeedCache,
                ChannelFeedCache.channel_id == Subscription.channel_id,
            )
            .where(
                Subscription.ignored == False,  # noqa: E712
                ChannelFeedCache.channel_id.is_(None),
            )
        )
        .scalars()
        .all()
    )


def warm_uncached_channels(db: Session) -> int:
    """Poll only the channels whose feed has never been cached.

    Runs as a one-off job after a channel is added or an account synced, so a
    new feed URL stops 503ing in seconds. The alternative, nudging the full
    sweep, can't help while a sweep is already running: that sweep took its
    channel list when it started, and a throttled sweep can run for half an hour.

    Re-checks for uncached channels until none are left, so a channel added
    while this job is running is picked up by it too. Each channel is tried at
    most once per run; a failure is left to the regular sweep. Spaced like the
    sweep, since it can run at the same time and YouTube sees both.
    """
    delay = get_settings().poll_channel_delay_seconds
    attempted: set[str] = set()
    total = 0
    client = _new_client()
    try:
        while pending := sorted(_uncached_channel_ids(db) - attempted):
            for channel_id in pending:
                if attempted and delay > 0:
                    time.sleep(delay + random.uniform(0, delay))
                attempted.add(channel_id)
                # The running sweep may have reached it since the query above.
                if db.get(ChannelFeedCache, channel_id) is not None:
                    continue
                total += _poll_one(channel_id, db, client)
    finally:
        client.close()

    if total:
        try:
            enqueue_pending(db)
            db.commit()
        except Exception:  # noqa: BLE001  (record_failure logs it)
            record_failure(logger, "Enqueue failed")
            db.rollback()

    logger.info("Warmed %d new channels, %d new videos", len(attempted), total)
    return total


def poll_all_channels(db: Session) -> int:
    """Poll every due non-ignored subscribed channel, then enqueue downloads.

    Every Nebula channel is due; YouTube channels are skipped until their
    ``_poll_interval`` has passed, which only differs from every sweep for
    channels that usually go, or have now gone, over a month between uploads.

    Shorts and live filtering are intentionally *not* applied here — videos are
    recorded unconditionally so the feed proxy keeps full control of what gets
    surfaced. Whether a video is downloaded is a separate decision made in
    ``services.archive``.
    """
    settings = get_settings()
    delay = settings.poll_channel_delay_seconds

    rows = db.execute(
        select(Subscription.channel_id, Channel.platform)
        .outerjoin(Channel, Channel.channel_id == Subscription.channel_id)
        .where(Subscription.ignored == False)  # noqa: E712
        .distinct()
    ).all()
    # Nebula first: its feeds are cheap and never throttled, so they shouldn't
    # queue behind a YouTube sweep that can take half an hour when YouTube is
    # 404ing every request.
    nebula_ids = sorted(cid for cid, platform in rows if platform == nebula.PLATFORM)
    youtube_ids = sorted(cid for cid, platform in rows if platform != nebula.PLATFORM)
    due_ids = _due_channels(db, youtube_ids, timedelta(minutes=settings.poll_interval_minutes))

    total = 0
    client = _new_client()
    try:
        for channel_id in nebula_ids:
            total += _poll_one(channel_id, db, client)
        for i, channel_id in enumerate(due_ids):
            # Space out the YouTube sweep so ~50 channels don't look like a
            # burst. Nebula needs none of this, so it isn't spaced.
            if i and delay > 0:
                time.sleep(delay + random.uniform(0, delay))
            # Counted as polled even if it fails, so a dormant channel that's
            # also failing isn't retried every sweep.
            _polled_at[channel_id] = time.monotonic()
            total += _poll_one(channel_id, db, client)
    finally:
        client.close()

    try:
        enqueue_pending(db)
        db.commit()
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Enqueue failed")
        db.rollback()

    logger.info(
        "Polled %d channels (%d quiet ones not due yet), %d new videos",
        len(nebula_ids) + len(due_ids),
        len(youtube_ids) - len(due_ids),
        total,
    )
    return total
