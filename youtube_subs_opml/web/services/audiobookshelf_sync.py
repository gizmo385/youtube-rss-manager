"""Adding podcast feeds to Audiobookshelf, and two-way listening-progress sync
between it and the Watch tab.

A podcast feed's episode is a video: its GUID and its enclosure URL
(``/media/{token}/{video_id}.m4a``) both carry the video id, which is also the
Watch tab's key for it. Each run, per user:

1. List the user's podcasts in Audiobookshelf that came from this app's feeds
   (the feed URL has the user's podcast token), and map each episode to its video.
   A video is one episode per podcast it's in: the all-channels feed and a
   category's feed both have it, say. Each podcast's cover is brought up to
   date with its feed's (see ``refresh_covers``).
2. Per video, take Audiobookshelf's side to be its most recently updated
   episode, and compare both sides with what they agreed on last time
   (``AudiobookshelfProgress``). The side that moved wins; if both did, the
   more recently updated one. The result goes to every episode of the video.

Positions within ``TOLERANCE`` seconds count as equal, so a position that was just
copied across doesn't bounce back. Finished in Audiobookshelf marks the video
watched here and drops its resume point; played to the end in the player
(``WatchProgressEnd``) marks it finished there, and moving back to the start
in the player starts it over there.

Positions are kept on the video's timeline. An episode whose audio had
SponsorBlock segments cut out runs shorter, so its positions are mapped through
the cut (``AudioCut.segments``). Which audio Audiobookshelf has is told by its
duration: it downloads an episode once, and the cut can change after that. An
episode whose duration matches neither the video nor the current cut isn't
synced, since its positions can't be placed.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...tracing import record_failure
from ..config import get_settings
from ..models import (
    AudiobookshelfAccount,
    AudiobookshelfProgress,
    Category,
    OpmlToken,
    User,
    Video,
    WatchProgress,
    WatchProgressEnd,
)
from .audiobookshelf import AudiobookshelfApi, AudiobookshelfClient, AudiobookshelfError, Progress
from .crypto import decrypt_token
from .sponsorblock import served_cuts
from .watch import RESUME_MIN_SECONDS, save_progress, stage_progress_end, stage_watched

logger = logging.getLogger(__name__)

TOLERANCE = 5

# How near an episode's duration in Audiobookshelf must be to the video's, or
# the cut's, to count as that audio. Extracted audio and YouTube's duration
# differ by a second or so.
DURATION_MATCH = 3

Range = tuple[float, float]

_user_locks: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)

# Audiobookshelf item id -> the cover URL last given to it, so a cover is sent
# again only when the feed's changes (and once after a restart).
_covers_sent: dict[str, str] = {}

# routes/podcast.py: /media/{token}/{video_id}.m4a
_MEDIA_PATH = re.compile(r"/media/(?P<token>[^/]+)/(?P<video_id>[^/]+)\.m4a$")


@dataclass
class SyncResult:
    pulled: int = 0
    pushed: int = 0


def client_for(account: AudiobookshelfAccount, timeout: float | None = None) -> AudiobookshelfClient:
    client = AudiobookshelfClient(base_url=account.base_url, token=decrypt_token(account.token_encrypted))
    if timeout is not None:
        client.timeout = timeout
    return client


def video_id_of(enclosure_url: str, token: str) -> str | None:
    m = _MEDIA_PATH.search(urlsplit(enclosure_url).path)
    return m.group("video_id") if m and m.group("token") == token else None


def feed_url(token: str, slug: str | None) -> str:
    return f"{get_settings().base_url.rstrip('/')}/podcast/{token}/{slug or 'all'}.xml"


def owner_label(user: User) -> str:
    """Who a podcast's folder belongs to, so two people's "Archived videos"
    don't land in the same folder when their libraries share one."""
    return user.display_name or (user.email or "").split("@")[0] or f"user {user.id}"


def add_feed(
    db: Session, user: User, client: AudiobookshelfApi, slug: str | None, library_id: str | None = None
) -> str:
    """Add the user's podcast feed (a category's, or all channels') to their
    Audiobookshelf podcast library (``library_id``, or the first one they can
    open). Returns ``"added"`` or ``"exists"``."""
    token = db.execute(select(OpmlToken.token).where(OpmlToken.user_id == user.id)).scalar_one_or_none()
    if token is None:
        raise AudiobookshelfError("generate a podcast token first")
    if slug:
        category = db.execute(
            select(Category).where(Category.user_id == user.id, Category.slug == slug)
        ).scalar_one_or_none()
        if category is None:
            raise AudiobookshelfError("no such category")
        title, description = category.name, f"Audio from your archived '{category.name}' subscriptions."
        category_id: int | None = category.id
    else:
        title, description = "Archived videos", "Audio from your archived YouTube subscriptions."
        category_id = None
    url = feed_url(token, slug)

    folder = client.podcast_folder(library_id)
    if url in client.podcasts(folder.library_id).values():
        return "exists"
    from ..routes.podcast import feed_cover_url  # here, not at the top: services sit below routes

    client.create_podcast(
        folder,
        title=title,
        feed_url=url,
        author=user.display_name or "YouTube Archive",
        description=description,
        dirname=f"{title} ({owner_label(user)})",
        image_url=feed_cover_url(db, user, token, category_id, slug),
    )
    return "added"


def refresh_covers(db: Session, user: User, token: str, client: AudiobookshelfApi, podcasts: dict[str, str]) -> None:
    """Give each of the user's podcasts (``item id -> feed URL``, all from this
    app) its feed's channel-avatar cover. Audiobookshelf keeps the cover it was
    given when the podcast was added, which for older ones was that day's
    newest video thumbnail. A cover is sent when the feed's line-up of channels
    changes, and once after this app restarts, so it replaces one set by hand
    in Audiobookshelf. None is sent while the feed has no channel avatars yet,
    or uses the configured ``podcast_cover_url``."""
    from ..routes.podcast import feed_cover_url  # here, not at the top: services sit below routes

    slugs = dict(db.execute(select(Category.slug, Category.id).where(Category.user_id == user.id)).all())
    drawn = f"{get_settings().base_url.rstrip('/')}/podcast/{token}/cover/"
    for item_id, url in podcasts.items():
        name = url.rsplit("/", 1)[-1].removesuffix(".xml")
        slug = None if name == "all" else name
        if slug is not None and slug not in slugs:
            continue  # the category is gone
        cover = feed_cover_url(db, user, token, slugs.get(slug) if slug else None, slug)
        if not cover.startswith(drawn) or _covers_sent.get(item_id) == cover:
            continue
        try:
            client.set_cover(item_id, cover)
        except AudiobookshelfError:
            logger.warning("could not update the cover of Audiobookshelf podcast %s", item_id, exc_info=True)
            continue
        _covers_sent[item_id] = cover


def _close(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= TOLERANCE


def _timestamp(moment: datetime) -> float:
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def parse_ranges(segments: str) -> list[Range]:
    """``AudioCut.segments`` ("start-end,..." in video seconds) as ranges."""
    out = []
    for part in segments.split(","):
        start, _, end = part.partition("-")
        if start and end:
            out.append((float(start), float(end)))
    return sorted(out)


def audio_to_video(t: float, cuts: list[Range]) -> float:
    """A position in audio with ``cuts`` removed, on the video's timeline."""
    for start, end in cuts:
        if t >= start:  # ``t`` has been shifted onto the video's timeline so far
            t += end - start
        else:
            break
    return t


def video_to_audio(t: float, cuts: list[Range]) -> float:
    """A position in the video, in audio with ``cuts`` removed. Inside a cut
    segment is where the segment was."""
    removed = 0.0
    for start, end in cuts:
        if t >= end:
            removed += end - start
        elif t > start:
            return start - removed
        else:
            break
    return t - removed


def timeline(
    ep_duration: float | None, video_duration: int | None, cut_duration: int | None, cuts: list[Range]
) -> list[Range] | None:
    """The cuts in the audio Audiobookshelf has for an episode, told by its
    duration: ``cuts`` if it matches the cut copy, none if it matches the
    video, None (don't sync) if it matches neither. Without a duration to go
    on, the audio is assumed to be what the feed serves now."""
    if ep_duration is None:
        return cuts
    if cuts and cut_duration is not None and abs(ep_duration - cut_duration) <= DURATION_MATCH:
        return cuts
    if video_duration is None and not cuts:
        return []
    if video_duration is not None and abs(ep_duration - video_duration) <= DURATION_MATCH:
        return []
    return None


@dataclass(frozen=True)
class _Copy:
    """One episode of a video in Audiobookshelf."""

    item_id: str
    episode_id: str
    duration: float | None  # of the audio Audiobookshelf has
    cuts: list[Range]


def _state(p: Progress | None, cuts: list[Range]) -> tuple[int | None, bool]:
    """Audiobookshelf's progress as (resume point on the video's timeline, finished)."""
    if p is None:
        return None, False
    if p.finished:
        return None, True
    pos = int(audio_to_video(p.current_time, cuts))
    return (pos if p.current_time >= RESUME_MIN_SECONDS else None), False


def sync_user(db: Session, user_id: int, client: AudiobookshelfApi, library_id: str | None = None) -> SyncResult:
    with _user_locks[user_id]:
        return _sync_user(db, user_id, client, library_id)


def _sync_user(db: Session, user_id: int, client: AudiobookshelfApi, library_id: str | None) -> SyncResult:
    result = SyncResult()
    user = db.get(User, user_id)
    token = db.execute(select(OpmlToken.token).where(OpmlToken.user_id == user_id)).scalar_one_or_none()
    if user is None or token is None:
        return result

    folder = client.podcast_folder(library_id)
    prefix = f"{get_settings().base_url.rstrip('/')}/podcast/{token}/"
    ours = {item_id: url for item_id, url in client.podcasts(folder.library_id).items() if url.startswith(prefix)}
    refresh_covers(db, user, token, client, ours)
    # video id -> [(item id, episode id, episode's duration in Audiobookshelf)]
    found: dict[str, list[tuple[str, str, float | None]]] = {}
    for item_id in ours:
        for ep in client.episodes(item_id):
            if vid := video_id_of(ep.enclosure_url, token):
                found.setdefault(vid, []).append((item_id, ep.id, ep.duration))
    if not found:
        return result

    keys = list(found)
    durations = dict(db.execute(select(Video.video_id, Video.duration_seconds).where(Video.video_id.in_(keys))).all())
    cut_rows = served_cuts(db, user, keys)
    copies: dict[str, list[_Copy]] = {}
    for vid, eps in found.items():
        cut = cut_rows.get(vid)
        cuts = parse_ranges(cut.segments) if cut and cut.segments else []
        for item_id, ep_id, ep_duration in eps:
            ranges = timeline(ep_duration, durations.get(vid), cut.duration_seconds if cut else None, cuts)
            if ranges is None:
                logger.info("Audiobookshelf's copy of %s matches neither the video nor its cut; not syncing it", vid)
                continue
            copies.setdefault(vid, []).append(_Copy(item_id, ep_id, ep_duration, ranges))
    if not copies:
        return result
    keys = list(copies)

    remote: dict[tuple[str, str], Progress] = {(p.item_id, p.episode_id): p for p in client.progress()}

    def rows(model):
        return {
            row.video_key: row
            for row in db.execute(select(model).where(model.user_id == user_id, model.video_key.in_(keys))).scalars()
        }

    local: dict[str, WatchProgress] = rows(WatchProgress)
    ends: dict[str, WatchProgressEnd] = rows(WatchProgressEnd)
    agreed: dict[str, AudiobookshelfProgress] = rows(AudiobookshelfProgress)

    for vid, vcopies in copies.items():
        # Audiobookshelf's side: whichever of the video's episodes moved last.
        latest = max(
            ((remote[(c.item_id, c.episode_id)], c) for c in vcopies if (c.item_id, c.episode_id) in remote),
            key=lambda pc: pc[0].last_update,
            default=None,
        )
        r = latest[0] if latest else None
        r_pos, r_fin = _state(r, latest[1].cuts) if latest else (None, False)

        row = local.get(vid)
        end = ends.get(vid)
        l_pos = row.position_seconds if row else None
        l_fin = row is None and end is not None and end.finished
        base = agreed.get(vid)
        if base is None and r_pos is None and not r_fin and l_pos is None and not l_fin:
            continue  # nothing on either side

        def moved(pos: int | None, fin: bool, base=base) -> bool:
            if base is None:
                return fin or pos is not None
            return fin != base.finished or (not fin and not _close(pos, base.position_seconds))

        r_moved, l_moved = moved(r_pos, r_fin), moved(l_pos, l_fin)
        if not r_moved and not l_moved:
            continue
        if r_moved and l_moved:
            l_at = _timestamp(row.updated_at) if row else _timestamp(end.ended_at) if end else 0.0
            take_remote = (r.last_update if r else 0.0) >= l_at
        else:
            take_remote = r_moved

        if take_remote:
            if r_fin:
                stage_watched(db, user_id, [vid], True)
                stage_progress_end(db, user_id, vid, finished=True)
                if row is not None:
                    db.delete(row)
                db.commit()
                state: tuple[int | None, bool] = (None, True)
            else:
                save_progress(user, db, vid, r_pos or 0, durations.get(vid))
                after = db.get(WatchProgress, (user_id, vid))
                state = (after.position_seconds if after else None, False)
            result.pulled += 1
        else:
            state = (l_pos, l_fin)
            result.pushed += 1

        # Bring every episode of the video to the agreed state, not just the
        # one that moved, so the others don't look like they've moved next time.
        for c in vcopies:
            p = remote.get((c.item_id, c.episode_id))
            have = _state(p, c.cuts)
            if have[1] == state[1] and _close(have[0], state[0]):
                continue
            if p is None and state == (None, False):
                continue  # never started there, and nothing to start it at
            duration = c.duration or (p.duration if p else 0) or float(durations.get(vid) or 0)
            if state[1]:
                client.set_progress(c.item_id, c.episode_id, current_time=duration, duration=duration, finished=True)
            else:
                at = video_to_audio(state[0], c.cuts) if state[0] is not None else 0.0
                client.set_progress(c.item_id, c.episode_id, current_time=at, duration=duration, finished=False)

        if base is None:
            base = AudiobookshelfProgress(user_id=user_id, video_key=vid)
            db.add(base)
            agreed[vid] = base
        base.position_seconds, base.finished = state
        db.commit()
    return result


def sync_one(db: Session, user_id: int) -> SyncResult | None:
    account = db.execute(
        select(AudiobookshelfAccount).where(AudiobookshelfAccount.user_id == user_id)
    ).scalar_one_or_none()
    if account is None:
        return None
    result = sync_user(db, user_id, client_for(account), account.library_id)
    account.last_synced_at = datetime.now(UTC)
    db.commit()
    return result


def sync_all(db: Session) -> None:
    for user_id in db.execute(select(AudiobookshelfAccount.user_id)).scalars().all():
        try:
            sync_one(db, user_id)
        except Exception:  # noqa: BLE001  (record_failure logs it)
            record_failure(logger, f"Audiobookshelf sync failed for user {user_id}")
            db.rollback()
