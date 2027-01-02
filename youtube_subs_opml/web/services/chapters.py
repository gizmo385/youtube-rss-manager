"""A video's chapters, for the in-page player: the creator's own sections,
not SponsorBlock's (see services.sponsorblock for those).

Two sources, best first:

- YouTube's own list (``Video.chapters``), which includes the auto-generated
  chapters a description can't give us. yt-dlp's probe finds the ones the
  watch page carries, but YouTube no longer puts auto-generated chapters
  there: the page's player asks for them with a second request (``next``).
  So when the probe finds none, ``look_up`` makes that request itself. It
  runs when the downloader archives a video, when it looks again at one
  that had none (downloader.worker.recheck_chapters), and when a video with
  none is played (``look_up_if_due``, from the player's chapters request).
- Timestamps in the description, read the way YouTube reads them: a list that
  starts at 0:00, has at least three entries in order, each at least ten
  seconds long. That's free and covers every video whose description we have,
  from the poller's RSS fetch, the history backfill or the probe.

YouTube is asked again only on a lengthening schedule (``lookup_due``), so a
video without chapters costs a handful of requests over its life, not one
per play: from a server's address, that many would soon get throttled.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Video

logger = logging.getLogger(__name__)

#: YouTube's rules for a description's chapter list.
MIN_CHAPTERS = 3
MIN_LENGTH = 10

# h:mm:ss, mm:ss or m:ss, not inside a longer number or another timestamp.
_TIMESTAMP = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?![\d:])")
# What surrounds a timestamp in a list: bullets, brackets and separators.
_EDGE = " \t-–—:|•·*>[](){}"


@dataclass(frozen=True)
class Chapter:
    start: float
    title: str
    end: float | None = None


def parse_description(text: str | None) -> list[Chapter]:
    """The chapter list in a video description, or [] if it hasn't one YouTube
    would show. Only the start of each is known; the next one's start (or
    the end of the video) is where it ends."""
    found: list[Chapter] = []
    for line in (text or "").splitlines():
        m = _TIMESTAMP.search(line)
        if m is None:
            continue
        hours, minutes, seconds = m.group(1), int(m.group(2)), int(m.group(3))
        if seconds >= 60 or (hours is not None and minutes >= 60):
            continue
        start = int(hours or 0) * 3600 + minutes * 60 + seconds
        title = (line[: m.start()].strip(_EDGE) + " " + line[m.end() :].strip(_EDGE)).strip()
        if start == 0:
            # A list starts at 0:00; one found earlier was something else (a
            # "skip to 4:20" note, say), so start over from here.
            found = [Chapter(0, title)]
        elif found and start > found[-1].start:
            found.append(Chapter(start, title))
        elif found:
            # Out of order: the list is over (the rest is likely a tracklist
            # or a comment's timestamps). Keep what came before.
            break
    if len(found) < MIN_CHAPTERS:
        return []
    if any(b.start - a.start < MIN_LENGTH for a, b in pairwise(found)):
        return []
    return found


def from_ytdlp(raw: list[dict] | None) -> list[Chapter]:
    """yt-dlp's ``chapters`` field (``start_time``, ``end_time``, ``title``),
    or the same as stored in ``Video.chapters``."""
    out: list[Chapter] = []
    for c in raw or []:
        start = c.get("start_time", c.get("start"))
        if not isinstance(start, int | float):
            continue
        end = c.get("end_time", c.get("end"))
        end = float(end) if isinstance(end, int | float) else None
        out.append(Chapter(float(start), str(c.get("title") or ""), end))
    return out


def to_json(chapters: list[Chapter]) -> list[dict]:
    """For the player, and as ``Video.chapters`` keeps them."""
    return [{"start": c.start, "end": c.end, "title": c.title} for c in chapters]


def for_video(db: Session, video_id: str) -> list[Chapter]:
    """The video's chapters from the best source there is, or []."""
    row = db.execute(select(Video.chapters, Video.description).where(Video.video_id == video_id)).one_or_none()
    if row is None:
        return []
    stored, description = row
    return from_ytdlp(stored) or parse_description(description)


# --- asking YouTube ------------------------------------------------------------

WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
NEXT_URL = "https://www.youtube.com/youtubei/v1/next"
_VIDEO_ID = re.compile(r"[\w-]{11}")
# The plain user agent these requests were tried with, and got the chapters.
_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en"}
_TIMEOUT = 8.0
# The watch page's client settings, which the ``next`` request has to send:
# kept a while so most lookups are one request, not two.
_CLIENT_TTL = 6 * 3600
_client_lock = threading.Lock()
_client: tuple[float, str, dict] | None = None


class ChapterLookupError(RuntimeError):
    """YouTube couldn't be asked, or answered with something unreadable."""


def _after(text: str, marker: str) -> Any:
    i = text.index(marker) + len(marker)
    return json.JSONDecoder().raw_decode(text[i:].lstrip())[0]


def _client_settings(http: httpx.Client, video_id: str) -> tuple[str, dict]:
    """The API key and ``INNERTUBE_CONTEXT`` from a watch page, cached."""
    global _client
    with _client_lock:
        if _client is not None and time.monotonic() - _client[0] < _CLIENT_TTL:
            return _client[1], _client[2]
    resp = http.get(WATCH_URL.format(video_id=video_id))
    resp.raise_for_status()
    page = resp.text
    try:
        key = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', page)
        context = _after(page, '"INNERTUBE_CONTEXT":')
    except ValueError as exc:
        raise ChapterLookupError("no client settings on the watch page") from exc
    if key is None or not isinstance(context, dict):
        raise ChapterLookupError("no client settings on the watch page")
    with _client_lock:
        _client = (time.monotonic(), key.group(1), context)
    return key.group(1), context


def _forget_client_settings() -> None:
    global _client
    with _client_lock:
        _client = None


def _text(o: Any) -> str:
    if not isinstance(o, dict):
        return ""
    return o.get("simpleText") or "".join(r.get("text", "") for r in o.get("runs") or [] if isinstance(r, dict))


def _lists_of(o: Any, key: str) -> Iterator[list[dict]]:
    """Every list in ``o`` made of ``{key: {...}}`` items, outermost first."""
    if isinstance(o, dict):
        for v in o.values():
            yield from _lists_of(v, key)
    elif isinstance(o, list):
        if o and all(isinstance(i, dict) and isinstance(i.get(key), dict) for i in o):
            yield [i[key] for i in o]
        else:
            for v in o:
                yield from _lists_of(v, key)


def _clean(found: list[Chapter]) -> list[Chapter]:
    out: list[Chapter] = []
    for c in sorted(found, key=lambda c: c.start):
        if not out or c.start > out[-1].start:
            out.append(c)
    return out


def parse_next(data: dict) -> list[Chapter]:
    """The chapters in a ``next`` response, or [] if it has none.

    The player bar's list (``chapterRenderer`` items, in milliseconds) comes
    first; the chapters panel (``macroMarkersListItemRenderer`` items, with the
    time as text) is the fallback, read only from a panel that says it holds
    chapters, not from the other kinds of markers it's also used for."""
    for items in _lists_of(data.get("playerOverlays"), "chapterRenderer"):
        found = [
            Chapter(int(c["timeRangeStartMillis"]) / 1000, _text(c.get("title")))
            for c in items
            if str(c.get("timeRangeStartMillis", "")).isdigit()
        ]
        if found := _clean(found):
            return found
    for panel in data.get("engagementPanels") or []:
        section = panel.get("engagementPanelSectionListRenderer") if isinstance(panel, dict) else None
        if not isinstance(section, dict):
            continue
        name = str(section.get("targetId") or (section.get("identifier") or {}).get("tag") or "")
        if "chapters" not in name:
            continue
        for items in _lists_of(section.get("content"), "macroMarkersListItemRenderer"):
            found = []
            for c in items:
                m = _TIMESTAMP.fullmatch(_text(c.get("timeDescription")).strip())
                if m is None:
                    continue
                start = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
                found.append(Chapter(start, _text(c.get("title"))))
            if found := _clean(found):
                return found
    return []


def look_up(video_id: str, *, http: httpx.Client | None = None) -> list[Chapter]:
    """Ask YouTube for a video's chapters, auto-generated ones included, the
    way its watch page does. [] if it has none; raises ``ChapterLookupError`` if
    YouTube couldn't be asked. One request usually, two when the watch page's
    client settings need fetching first."""
    if not _VIDEO_ID.fullmatch(video_id):
        return []
    own = http is None
    http = http or httpx.Client(headers=_HEADERS, timeout=_TIMEOUT, follow_redirects=True)
    try:
        key, context = _client_settings(http, video_id)
        resp = http.post(
            NEXT_URL,
            params={"key": key, "prettyPrint": "false"},
            json={"context": context, "videoId": video_id},
        )
        if resp.status_code in (400, 403):
            # Stale client settings, most likely: fetch fresh ones next time.
            _forget_client_settings()
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ChapterLookupError(f"chapter lookup failed for {video_id}: {exc}") from exc
    finally:
        if own:
            http.close()
    if not isinstance(data, dict):
        raise ChapterLookupError(f"unreadable chapter lookup for {video_id}")
    return parse_next(data)


#: The shortest wait before asking YouTube again about a video it had no
#: chapters for: for the downloader, which looks while a video is new and
#: YouTube may not have generated them yet...
RECHECK_AFTER = timedelta(hours=6)
#: ...and for the player, which asks because someone is watching.
PLAYED_RECHECK_AFTER = timedelta(days=1)


def _aware(dt: datetime) -> datetime:
    # SQLite hands timestamps back without their zone; they're stored in UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def lookup_due(
    published_at: datetime | None,
    checked_at: datetime | None,
    now: datetime,
    *,
    min_gap: timedelta = RECHECK_AFTER,
) -> bool:
    """Whether to ask YouTube again about a video that had no chapters when it
    last asked (``checked_at``; None if never).

    The wait doubles with the video's age: asked when it was an hour old,
    again at about six hours (``min_gap``), then at 12, 24, 48 and so on, so
    one that never gets chapters costs a few requests, however often it's
    played. One without an upload date waits 30 days between asks."""
    if checked_at is None:
        return True
    checked_at = _aware(checked_at)
    gap = checked_at - _aware(published_at) if published_at is not None else timedelta(days=30)
    return now - checked_at >= max(min_gap, gap)


def look_up_if_due(db: Session, video_id: str, *, now: datetime | None = None) -> list[Chapter]:
    """For the player: a video with no chapters from either source gets one
    lookup, if ``lookup_due`` says it's time, and keeps what it finds. Returns
    the chapters found, or []."""
    now = now or datetime.now(UTC)
    video = db.get(Video, video_id)
    if video is None or video.chapters or parse_description(video.description):
        return []
    if not lookup_due(video.published_at, video.chapters_checked_at, now, min_gap=PLAYED_RECHECK_AFTER):
        return []
    try:
        found = look_up(video_id)
    except ChapterLookupError as exc:
        logger.info("%s", exc)
        found = []
    else:
        video.chapters = to_json(found)
    # A failed lookup counts too, so an outage isn't retried on every play.
    video.chapters_checked_at = now
    db.commit()
    return found
