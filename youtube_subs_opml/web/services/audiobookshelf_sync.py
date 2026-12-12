"""Adding podcast feeds to Audiobookshelf, and two-way listening-progress sync
between it and the Watch tab.

A podcast feed's episode is a video: its GUID and its enclosure URL
(``/media/{token}/{video_id}.m4a``) both carry the video id, which is also the
Watch tab's key for it. Each run, per user:

1. List the user's podcasts in Audiobookshelf that came from this app's feeds
   (the feed URL has the user's podcast token), and map each episode to its video.
2. For each video with progress on either side, compare both with what they
   agreed on last time (``AudiobookshelfProgress``). The side that moved wins;
   if both did, the more recently updated one.

Positions within ``TOLERANCE`` seconds count as equal, so a position that was just
copied across doesn't bounce back. Finished in Audiobookshelf marks the video
watched here and drops its resume point; a resume point that disappears here
(finished in the player) marks it finished there. Positions are the same
timeline only if the episode's audio is the video uncut, so with SponsorBlock
removing segments from podcasts they drift apart.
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
from ..models import AudiobookshelfAccount, AudiobookshelfProgress, Category, OpmlToken, User, WatchProgress
from .audiobookshelf import AudiobookshelfClient, AudiobookshelfError, Progress
from .crypto import decrypt_token
from .watch import RESUME_MIN_SECONDS, save_progress, stage_watched

logger = logging.getLogger(__name__)

TOLERANCE = 5

_user_locks: defaultdict[int, threading.Lock] = defaultdict(threading.Lock)

# routes/podcast.py: /media/{token}/{video_id}.m4a
_MEDIA_PATH = re.compile(r"/media/(?P<token>[^/]+)/(?P<video_id>[^/]+)\.m4a$")


@dataclass
class SyncResult:
    pulled: int = 0
    pushed: int = 0


def client_for(account: AudiobookshelfAccount) -> AudiobookshelfClient:
    return AudiobookshelfClient(base_url=account.base_url, token=decrypt_token(account.token_encrypted))


def video_id_of(enclosure_url: str, token: str) -> str | None:
    m = _MEDIA_PATH.search(urlsplit(enclosure_url).path)
    return m.group("video_id") if m and m.group("token") == token else None


def feed_url(token: str, slug: str | None) -> str:
    return f"{get_settings().base_url.rstrip('/')}/podcast/{token}/{slug or 'all'}.xml"


def add_feed(db: Session, user: User, client: AudiobookshelfClient, slug: str | None) -> str:
    """Add the user's podcast feed (a category's, or all channels') to
    Audiobookshelf. Returns ``"added"`` or ``"exists"``."""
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
    else:
        title, description = "Archived videos", "Audio from your archived YouTube subscriptions."
    url = feed_url(token, slug)

    folder = client.podcast_folder()
    if url in client.podcasts(folder.library_id).values():
        return "exists"
    client.create_podcast(
        folder,
        title=title,
        feed_url=url,
        author=user.display_name or "YouTube Archive",
        description=description,
    )
    return "added"


def _close(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= TOLERANCE


def _timestamp(moment: datetime) -> float:
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def sync_user(db: Session, user_id: int, client: AudiobookshelfClient) -> SyncResult:
    with _user_locks[user_id]:
        return _sync_user(db, user_id, client)


def _sync_user(db: Session, user_id: int, client: AudiobookshelfClient) -> SyncResult:
    result = SyncResult()
    user = db.get(User, user_id)
    token = db.execute(select(OpmlToken.token).where(OpmlToken.user_id == user_id)).scalar_one_or_none()
    if user is None or token is None:
        return result

    folder = client.podcast_folder()
    prefix = f"{get_settings().base_url.rstrip('/')}/podcast/{token}/"
    # (item id, episode id) -> (video id, episode's duration in Audiobookshelf)
    episodes: dict[tuple[str, str], tuple[str, float | None]] = {}
    for item_id, url in client.podcasts(folder.library_id).items():
        if not url.startswith(prefix):
            continue
        for ep in client.episodes(item_id):
            if vid := video_id_of(ep.enclosure_url, token):
                episodes[(item_id, ep.id)] = (vid, ep.duration)
    if not episodes:
        return result

    remote: dict[tuple[str, str], Progress] = {(p.item_id, p.episode_id): p for p in client.progress()}
    keys = [vid for vid, _ in episodes.values()]
    local = {
        row.video_key: row
        for row in db.execute(
            select(WatchProgress).where(WatchProgress.user_id == user_id, WatchProgress.video_key.in_(keys))
        ).scalars()
    }
    agreed = {
        row.video_key: row
        for row in db.execute(
            select(AudiobookshelfProgress).where(
                AudiobookshelfProgress.user_id == user_id, AudiobookshelfProgress.video_key.in_(keys)
            )
        ).scalars()
    }

    for (item_id, ep_id), (vid, ep_duration) in episodes.items():
        r = remote.get((item_id, ep_id))
        r_fin = bool(r and r.finished)
        r_pos = int(r.current_time) if r and not r_fin and r.current_time >= RESUME_MIN_SECONDS else None
        row = local.get(vid)
        l_pos = row.position_seconds if row else None
        base = agreed.get(vid)
        if base is None and r_pos is None and not r_fin and l_pos is None:
            continue  # nothing on either side

        if base is None:
            r_moved = r_fin or r_pos is not None
            l_moved = l_pos is not None
        else:
            r_moved = r_fin != base.finished or not _close(r_pos, None if base.finished else base.position_seconds)
            l_moved = not _close(l_pos, base.position_seconds)
        if not r_moved and not l_moved:
            continue
        if r_moved and l_moved:
            # A resume point that's gone here was finished here, which is as
            # recent as it gets.
            l_at = _timestamp(row.updated_at) if row else float("inf")
            take_remote = (r.last_update if r else 0) >= l_at
        else:
            take_remote = r_moved

        if take_remote:
            if r_fin:
                stage_watched(db, user_id, [vid], True)
                if row is not None:
                    db.delete(row)
                db.commit()
                state = (None, True)
            else:
                save_progress(user, db, vid, r.current_time if r else 0, (r.duration if r else 0) or None)
                after = db.get(WatchProgress, (user_id, vid))
                state = (after.position_seconds if after else None, False)
            result.pulled += 1
        else:
            duration = (row.duration_seconds if row else None) or ep_duration or (r.duration if r else 0) or 0
            if l_pos is None:
                # The resume point went away here: the video was finished in the player.
                client.set_progress(item_id, ep_id, current_time=duration, duration=duration, finished=True)
                state = (None, True)
            else:
                client.set_progress(item_id, ep_id, current_time=l_pos, duration=duration, finished=False)
                state = (l_pos, False)
            result.pushed += 1

        if base is None:
            db.add(AudiobookshelfProgress(user_id=user_id, video_key=vid, position_seconds=state[0], finished=state[1]))
        else:
            base.position_seconds, base.finished = state
        db.commit()
    return result


def sync_one(db: Session, user_id: int) -> SyncResult | None:
    account = db.execute(
        select(AudiobookshelfAccount).where(AudiobookshelfAccount.user_id == user_id)
    ).scalar_one_or_none()
    if account is None:
        return None
    result = sync_user(db, user_id, client_for(account))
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
