"""Downloader worker: a separate container polling Postgres as its queue.

Why not pub/sub: Redis pub/sub is fire-and-forget. A message published while
this container is restarting is simply gone, and nothing in the system knows a
video was missed. Redis Streams with consumer groups would fix that, but adds a
second stateful service to get behaviour Postgres already provides.

Here the state lives in a table. The worker claims a row, and if it dies
mid-download the row is still ``downloading`` on the next pass and gets reaped.
Restarts are a non-event.

Why not APScheduler in the web process: downloads are long-running, spawn
ffmpeg, and can hang. ``BackgroundScheduler`` runs threads inside uvicorn,
which is fine for a 6-hour API sync and bad for this. A separate container also
isolates the yt-dlp + ffmpeg image bulk and lets yt-dlp be updated
independently — which matters, because YouTube breaks extraction every few
months.
"""

from __future__ import annotations

import logging
import random
import re
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from xml.etree import ElementTree as ET

import httpx
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .. import metrics, playlists
from ..logs import configure_logging
from ..tracing import record_failure, tracer
from ..web.config import get_settings
from ..web.db import get_session_factory
from ..web.models import Channel, Download, DownloadLink, Video, VideoShort
from ..web.services import chapters
from ..web.services.archive import (
    channel_intents,
    retained_podcast_ids,
    retained_video_ids,
    user_retained_video_sources,
    video_intent,
)
from ..web.services.chapters import parse_description
from ..web.services.prefs import is_within_duration_limit, meets_duration_floor
from ..web.services.shorts import classify_videos
from ..web.services.sources import sources_of, video_sources
from . import naming, sponsor_cuts, webm, ytdlp

logger = logging.getLogger(__name__)

_IDLE_SLEEP = 30.0
# Rows stuck in 'downloading' longer than this are assumed orphaned by a crash.
_STALE_CLAIM = timedelta(hours=6)
_MAX_ATTEMPTS = 5
# How many videos each idle pass asks YouTube about again for chapters (see
# recheck_chapters). Idle passes come every _IDLE_SLEEP seconds, so this is
# also a pace: a backlog of old archive drains at a couple of requests a
# minute rather than all at once.
_CHAPTER_RECHECKS_PER_PASS = 1

_shutdown = False


def _handle_signal(signum: int, frame: FrameType | None) -> None:
    global _shutdown
    logger.info("Received signal %s, finishing current job then exiting", signum)
    _shutdown = True


def _required_path(value: str | None) -> Path:
    """A path column the caller's query has already filtered to non-NULL."""
    if value is None:
        raise ValueError("expected a non-NULL path column")
    return Path(value)


def _backoff(attempts: int) -> datetime:
    """Exponential backoff, capped at 6 hours."""
    delay = min(2**attempts * 60, 6 * 3600)
    return datetime.now(UTC) + timedelta(seconds=delay)


# yt-dlp probe errors that will never succeed from this IP/account. Skipping
# them on the first failure avoids burning five back-off'd retries over hours on
# something permanent. Deliberately conservative: "Sign in to confirm you're not
# a bot" and other throttling ARE transient and must keep retrying, so they are
# NOT listed here.
_TERMINAL_PROBE_ERRORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "geo_blocked",
        (
            "available in your country",  # "not made this video available in your country"
            "blocked it in your country",
        ),
    ),
    (
        "members_only",
        (
            "members-only",
            "available to this channel's members",
            "join this channel",
        ),
    ),
    (
        "unavailable",
        (
            "private video",
            "removed by the uploader",
            "account associated with this video has been terminated",
            "video is no longer available",
            "confirm your age",
            "age-restricted",
            "inappropriate for some users",
        ),
    ),
)


def _terminal_skip_reason(error_text: str) -> str | None:
    """A skip_reason if the probe error is permanent, else None (keep retrying)."""
    low = error_text.lower()
    for reason, needles in _TERMINAL_PROBE_ERRORS:
        if any(needle in low for needle in needles):
            return reason
    return None


def claim_one(db: Session) -> Download | None:
    """Atomically claim the oldest eligible pending row.

    ``FOR UPDATE SKIP LOCKED`` is what makes this safe to run in more than one
    container without a broker. Postgres-only; local SQLite development runs
    the loop single-threaded and the clause is dropped.
    """
    now = datetime.now(UTC)
    stmt = (
        select(Download)
        .where(
            Download.status == "pending",
            (Download.next_attempt_at.is_(None)) | (Download.next_attempt_at <= now),
        )
        .order_by(Download.created_at)
        .limit(1)
    )
    if db.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    row = db.execute(stmt).scalar_one_or_none()
    if row is None:
        return None
    row.status = "downloading"
    row.attempts += 1
    db.commit()
    return row


def reap_stale(db: Session) -> int:
    """Return crashed-mid-download rows to pending."""
    cutoff = datetime.now(UTC) - _STALE_CLAIM
    stale = (
        db.execute(select(Download).where(Download.status == "downloading", Download.created_at < cutoff))
        .scalars()
        .all()
    )
    for row in stale:
        row.status = "pending"
        row.last_error = "reclaimed after stale claim"
    if stale:
        db.commit()
        logger.warning("Reaped %d stale downloads", len(stale))
    return len(stale)


def _stored_chapters(meta: ytdlp.VideoMetadata) -> list[dict]:
    """The probe's chapters, as ``Video.chapters`` keeps them."""
    return [
        {"start": c.get("start_time"), "end": c.get("end_time"), "title": c.get("title") or ""}
        for c in meta.chapters
        if isinstance(c.get("start_time"), int | float)
    ]


def _look_up_chapters(video_id: str) -> list[dict] | None:
    """YouTube's chapters for a video, auto-generated ones included, as
    ``Video.chapters`` keeps them; None if YouTube couldn't be asked."""
    try:
        return chapters.to_json(chapters.look_up(video_id))
    except chapters.ChapterLookupError as exc:
        logger.info("%s", exc)
        return None


def recheck_chapters(db: Session, *, now: datetime | None = None, limit: int = _CHAPTER_RECHECKS_PER_PASS) -> int:
    """Ask YouTube again for chapters a video didn't have when we last asked.

    New uploads are archived within minutes, often before YouTube has
    generated its chapters, and YouTube can add them any time after. So a
    video with none is asked about again on a lengthening schedule
    (services.chapters.lookup_due): at about six hours old, then each time
    its age has doubled since the last ask. Ones whose description already
    has a chapter list are left alone (the player reads those). That takes in
    videos the player looked up (services.chapters.look_up_if_due) as well as
    archived ones; ones nobody has asked about yet are left to the archive or
    the player.

    A failed ask counts as an ask: it's tried again on the same schedule.
    Returns the number that turned out to have chapters.
    """
    now = now or datetime.now(UTC)
    # Every archived video is a candidate, so only the columns the schedule
    # needs are read, and the rest only for the few that are due.
    rows = db.execute(
        select(Video.video_id, Video.chapters, Video.published_at, Video.chapters_checked_at)
        .where(
            Video.chapters.is_not(None),
            Video.published_at <= now - chapters.RECHECK_AFTER,
            or_(
                Video.chapters_checked_at.is_(None),
                Video.chapters_checked_at <= now - chapters.RECHECK_AFTER,
            ),
        )
        .order_by(Video.published_at.desc())
    ).all()
    todo: list[Video] = []
    for video_id, stored, published_at, checked_at in rows:
        # [] is asked and found none; None (which the JSON type may store
        # as a JSON null, so the query lets it through) is never asked.
        if stored != [] or not chapters.lookup_due(published_at, checked_at, now):
            continue
        video = db.get(Video, video_id)
        if video is None or parse_description(video.description):
            continue
        todo.append(video)
        if len(todo) >= limit:
            break

    found = 0
    for video in todo:
        got = _look_up_chapters(video.video_id)
        if got is not None:
            video.chapters = got
            if got:
                found += 1
        video.chapters_checked_at = now
        db.commit()
    if found:
        logger.info("Found chapters for %d videos on a later look", found)
    return found


def process(row: Download, db: Session) -> None:
    """Probe, duration-check, download, write NFO, record result."""
    settings = get_settings()
    video = db.get(Video, row.video_id)
    if video is None:
        row.status = "skipped"
        row.skip_reason = "unavailable"
        db.commit()
        return

    channel = db.get(Channel, video.channel_id)
    channel_title = channel.title if channel else video.channel_id

    # --- Probe first: never fetch media for something we'll reject ----------
    try:
        meta = ytdlp.probe(row.video_id)
    except ytdlp.ProbeError as exc:
        msg = str(exc)
        row.last_error = msg[:2000]
        terminal = _terminal_skip_reason(msg)
        if terminal is not None:
            # Permanent (geo-block, private, removed, members-only, age-gated):
            # don't waste retries — it will never succeed from here.
            logger.info("Skipping %s permanently (%s)", row.video_id, terminal)
            row.status = "skipped"
            row.skip_reason = terminal
        elif row.attempts >= _MAX_ATTEMPTS:
            logger.warning("Giving up on %s after %d attempts: %s", row.video_id, row.attempts, exc)
            row.status = "skipped"
            row.skip_reason = "unavailable"
        else:
            logger.warning("Probe failed for %s (attempt %d): %s", row.video_id, row.attempts, exc)
            row.status = "pending"
            row.next_attempt_at = _backoff(row.attempts)
        db.commit()
        return

    if meta.duration_seconds is not None:
        video.duration_seconds = meta.duration_seconds
    # Persist the description so podcast feeds can surface it. The poller
    # saves the feed's copy too, but only for the ~15 videos on the feed.
    video.description = meta.description
    # The in-page player shows these (services.chapters). yt-dlp only sees
    # the ones on the watch page, which no longer carries YouTube's
    # auto-generated chapters, so when it finds none we ask for those.
    video.chapters = _stored_chapters(meta)
    if not video.chapters and not parse_description(meta.description):
        video.chapters = _look_up_chapters(row.video_id) or []
    video.chapters_checked_at = datetime.now(UTC)

    # Merged across its channel and any playlists it's in.
    intent = video_intent(db, row.video_id)
    if intent is None or not (intent.download or intent.generate_podcast):
        row.status = "skipped"
        row.skip_reason = "no_subscribers"
        db.commit()
        return

    # The channel intent says which media kinds are wanted *at all*; the
    # retention sets say whether this particular episode is still inside each
    # window. They differ once the audio window is wider than the video one —
    # without this, a channel keeping 5 videos and 30 podcast episodes would
    # fetch a 500 MiB .mkv for episode 30 only for run_prune to delete it
    # minutes later. Also covers a window tightened after the row was enqueued.
    wants_video = row.video_id in retained_video_ids(db)
    wants_audio = row.video_id in retained_podcast_ids(db)
    if not (wants_video or wants_audio):
        row.status = "skipped"
        row.skip_reason = "no_subscribers"
        db.commit()
        return

    if not is_within_duration_limit(video.duration_seconds, intent.max_duration_seconds):
        logger.info(
            "Skipping %s: %ss exceeds cap of %ss",
            row.video_id,
            video.duration_seconds,
            intent.max_duration_seconds,
        )
        row.status = "skipped"
        row.skip_reason = "too_long"
        db.commit()
        return

    if not meets_duration_floor(video.duration_seconds, intent.min_duration_seconds):
        logger.info(
            "Skipping %s: %ss is under the floor of %ss",
            row.video_id,
            video.duration_seconds,
            intent.min_duration_seconds,
        )
        row.status = "skipped"
        row.skip_reason = "too_short"
        db.commit()
        return

    # No subscriber who archives this channel wants its Shorts: probe (result is
    # cached, so per-user retention/library reconcile can read it) and skip if it
    # is one. The probe lives here rather than in the poller so it stays on the
    # rate-limited downloader path, one video at a time.
    if not intent.include_shorts and classify_videos([row.video_id], db).get(row.video_id):
        logger.info("Skipping %s: Short excluded for its channel", row.video_id)
        row.status = "skipped"
        row.skip_reason = "short"
        db.commit()
        return

    # --- Fetch: the video if archived, the audio if a podcast is wanted -----
    # A channel wanted only as a podcast (archive off, podcasts on) fetches just
    # the audio: no .mkv, no Jellyfin sidecars, never linked into a library. An
    # episode that has aged out of the video window but not the audio one takes
    # the same path.
    episode_number = naming.date_episode_number(video.published_at)
    basename = naming.episode_basename(channel_title, video.published_at, episode_number, video.title or meta.title)
    target_dir = naming.canonical_episode_dir(settings.media_root, channel_title, video.published_at)
    target = target_dir / basename

    if wants_video:
        try:
            produced = ytdlp.download(
                row.video_id,
                target,
                video_format=settings.ytdlp_format,
                sleep_interval=settings.ytdlp_sleep_interval,
                max_retries=settings.ytdlp_max_retries,
                sponsorblock=intent.sponsorblock,
            )
        except ytdlp.DownloadError as exc:
            logger.warning("Download failed for %s: %s", row.video_id, exc)
            row.last_error = str(exc)
            if row.attempts >= _MAX_ATTEMPTS:
                row.status = "failed"
            else:
                row.status = "pending"
                row.next_attempt_at = _backoff(row.attempts)
            db.commit()
            return
        # Best-effort: a file left as Matroska still plays everywhere but Firefox.
        webm.convert(produced)

        nfo = naming.build_nfo(
            title=video.title or meta.title,
            channel_title=channel_title,
            published_at=video.published_at,
            episode_number=episode_number,
            description=meta.description,
            video_id=row.video_id,
        )
        (target_dir / f"{basename}.nfo").write_bytes(nfo)
        row.file_path = str(produced)
        row.file_size_bytes = produced.stat().st_size

    if wants_audio:
        try:
            audio = ytdlp.extract_audio(
                row.video_id,
                target,
                sleep_interval=settings.ytdlp_sleep_interval,
            )
            row.audio_path = str(audio)
            row.audio_size_bytes = audio.stat().st_size
        except ytdlp.DownloadError as exc:
            if wants_video:
                # The video already succeeded; the podcast item just won't
                # appear until a later backfill_audio pass retries the audio.
                logger.warning("Audio extraction failed for %s: %s", row.video_id, exc)
            else:
                # Audio-only: nothing was produced, so retry with back-off
                # rather than marking the row complete with no media at all.
                logger.warning("Audio-only fetch failed for %s: %s", row.video_id, exc)
                row.last_error = str(exc)
                if row.attempts >= _MAX_ATTEMPTS:
                    row.status = "failed"
                else:
                    row.status = "pending"
                    row.next_attempt_at = _backoff(row.attempts)
                db.commit()
                return

    row.status = "complete"
    row.completed_at = datetime.now(UTC)
    row.last_error = None
    db.commit()
    kind = "video+audio" if wants_video and wants_audio else "video" if wants_video else "audio"
    logger.info("Fetched %s (%s)", row.video_id, kind)


def _unlink_all(mkv_path: Path) -> None:
    """Remove an episode's .mkv and its sidecars, then any Season/Channel dirs
    the removal has emptied, ignoring already-gone files.

    Without the directory cleanup a fully-pruned channel leaves an empty
    ``{Channel}/Season {YYYY}/`` tree behind, which Jellyfin keeps showing as an
    empty series. The climb is bounded to those two levels — the layout is
    ``{root}/{Channel}/Season {YYYY}/…`` — so it can never reach the library or
    canonical root. ``rmdir`` only removes an empty dir, so a season still
    holding other episodes (or a channel with other seasons) is left untouched.
    """
    for p in naming.episode_files(mkv_path):
        p.unlink(missing_ok=True)

    season_dir = mkv_path.parent
    channel_dir = season_dir.parent
    for d in (season_dir, channel_dir):
        # Art-aware: a dir left holding only poster/backdrop sidecars is
        # logically empty and should go, so a fully-pruned channel doesn't
        # linger as an empty series in Jellyfin.
        if not naming.rmdir_if_stripped(d):
            break  # still holds episodes (or couldn't be removed) — stop climbing


def reconcile_links(db: Session, media_root: str) -> tuple[int, int]:
    """Make per-user hardlinks match each user's retained set. Idempotent.

    Each subscriber's library is a subtree of hardlinks into the canonical
    files. This reconciles that subtree against ``user_retained_video_sources``:
    videos a user gained (new subscription, or a fresh download) get linked in;
    videos they no longer retain get unlinked. Runs after every download and on
    each idle pass, so subscription changes take effect without a re-download.

    A link goes in the series of the channel or playlist the video is filed
    under for that user, so a followed playlist is a show of its own. That's
    decided when the link is made: if it changes later (the user starts
    following the video's channel as well, say) the link stays where it is,
    since moving it would lose the user's Jellyfin watched state.

    Returns ``(created, removed)`` link counts.
    """
    desired = user_retained_video_sources(db)

    # Only completed downloads with a real canonical file can be linked.
    completed = {
        d.video_id: d
        for d in db.execute(select(Download).where(Download.status == "complete")).scalars().all()
        if d.file_path
    }
    channels = {c.channel_id: c for c in db.execute(select(Channel)).scalars().all()}
    existing = {(link.user_id, link.video_id): link for link in db.execute(select(DownloadLink)).scalars().all()}

    # (user, video) -> the channel or playlist it's filed under.
    wanted: dict[tuple[int, str], str] = {
        (user_id, vid): source_id
        for user_id, by_video in desired.items()
        for vid, source_id in by_video.items()
        if vid in completed
    }
    missing = set(wanted) - set(existing)
    # Publish dates for just the videos being linked (usually none): this runs
    # every idle pass and after every download, and the table holds every
    # backfilled upload too.
    published = (
        dict(
            db.execute(
                select(Video.video_id, Video.published_at).where(Video.video_id.in_({vid for _, vid in missing}))
            )
            .tuples()
            .all()
        )
        if missing
        else {}
    )

    created = removed = 0

    # Add missing links.
    for user_id, vid in missing:
        download = completed[vid]
        series = channels.get(wanted[(user_id, vid)])
        series_title = series.title if series else wanted[(user_id, vid)]
        src_mkv = _required_path(download.file_path)
        if not src_mkv.exists():
            logger.warning("Canonical file missing, skipping link: %s", src_mkv)
            continue
        user_dir = naming.user_episode_dir(media_root, user_id, series_title, published.get(vid))
        try:
            for src in naming.episode_files(src_mkv):
                naming.hardlink(src, user_dir / src.name)
        except OSError as exc:
            logger.warning("Hardlink failed for user %s / %s: %s", user_id, vid, exc)
            continue
        db.add(
            DownloadLink(
                user_id=user_id,
                video_id=vid,
                link_path=str(user_dir / src_mkv.name),
                linked_at=datetime.now(UTC),
            )
        )
        created += 1

    # Remove links no user wants any more.
    for key in set(existing) - set(wanted):
        link = existing[key]
        if link.link_path:
            _unlink_all(Path(link.link_path))
        db.delete(link)
        removed += 1

    if created or removed:
        db.commit()
        logger.info("Reconciled links: +%d, -%d", created, removed)
    return created, removed


# The ``S{YYYY}E{NN}`` token inside a canonical basename. Group 1 keeps the
# season prefix so we can swap only the episode digits when renumbering.
_EPISODE_TOKEN = re.compile(r"(S\d{4}E)\d+")


def _rename_episode_files(old_mkv: Path, new_stem: str) -> dict[Path, Path]:
    """Rename an episode's .mkv and its sidecars to ``new_stem`` in place.

    Returns ``{old path: new path}`` for every file moved, so callers can update
    *all* the columns that point into the tree — the ``.mkv`` is only one of
    them; the extracted ``.m4a`` a podcast feed serves is renamed here too, and
    a stale ``audio_path`` is an episode that 404s in a podcast app. Sidecars
    keep their suffix (``.nfo``, ``-thumb.jpg``) — only the shared stem changes.
    """
    old_stem = old_mkv.stem
    moved: dict[Path, Path] = {}
    for f in naming.episode_files(old_mkv):
        target = f.with_name(new_stem + f.name[len(old_stem) :])
        if target == f:
            continue
        f.rename(target)
        moved[f] = target
    return moved


def renumber_episodes(db: Session, media_root: str) -> int:
    """Migrate downloaded episodes to date-based numbering. Idempotent.

    Episode numbers used to be a monotonic download-order counter, which put
    backfilled (newest-first) videos in reverse chronological order in Jellyfin.
    They are now the upload date's ``MMDD`` (``naming.date_episode_number``). This
    one-off pass rewrites the ``S{YYYY}E{NN}`` token in each already-downloaded
    file's name and its NFO ``<episode>`` to the new number, and — while it has
    the NFO open — backfills ``Video.description`` from ``<plot>`` so older
    episodes gain podcast notes without a re-probe. Renamed episodes have their
    stale per-user hardlinks dropped so ``reconcile_links`` rebuilds them under
    the new names. A no-op once every file already matches.

    Returns the number of episodes renamed.
    """
    renamed = 0
    relinked: set[str] = set()
    downloads = [
        d for d in db.execute(select(Download).where(Download.status == "complete")).scalars().all() if d.file_path
    ]
    for download in downloads:
        video = db.get(Video, download.video_id)
        if video is None:
            continue
        new_num = naming.date_episode_number(video.published_at)
        old_mkv = _required_path(download.file_path)
        old_stem = old_mkv.stem
        new_stem = _EPISODE_TOKEN.sub(rf"\g<1>{new_num:04d}", old_stem, count=1)

        if new_stem != old_stem:
            if not old_mkv.exists():
                logger.warning("Canonical file missing, skipping renumber: %s", old_mkv)
                continue
            moved = _rename_episode_files(old_mkv, new_stem)
            new_mkv = moved.get(old_mkv, old_mkv)
            download.file_path = str(new_mkv)
            # The .m4a moved with the rest of the stem; follow it, or the
            # podcast enclosure points at a name that no longer exists.
            if download.audio_path:
                new_audio = moved.get(Path(download.audio_path))
                if new_audio is not None:
                    download.audio_path = str(new_audio)
            relinked.add(download.video_id)
            renamed += 1
        else:
            new_mkv = old_mkv

        nfo = new_mkv.parent / f"{new_stem}.nfo"
        if not nfo.exists():
            continue
        try:
            tree = ET.parse(nfo)
        except ET.ParseError:
            continue
        root = tree.getroot()
        ep = root.find("episode")
        if ep is not None and ep.text != str(new_num):
            ep.text = str(new_num)
            tree.write(nfo, encoding="utf-8", xml_declaration=True)
        if video.description is None:
            plot = root.find("plot")
            if plot is not None and plot.text:
                video.description = plot.text

    # Drop stale hardlinks for renamed episodes; reconcile_links recreates them
    # from the new canonical names on the next idle pass.
    if relinked:
        for link in db.execute(select(DownloadLink).where(DownloadLink.video_id.in_(relinked))).scalars().all():
            if link.link_path:
                _unlink_all(Path(link.link_path))
            db.delete(link)

    db.commit()
    if renamed:
        logger.info("Renumbered %d episode(s) to date-based numbering", renamed)
    return renamed


def repair_audio_paths(db: Session) -> int:
    """Re-point ``audio_path`` rows whose ``.m4a`` isn't where the DB says.

    An earlier renumber pass renamed each episode's files (the ``.m4a``
    included) but only wrote the new ``.mkv`` name back, so any archive migrated
    before that was fixed still has podcast enclosures pointing at names that no
    longer exist — the episode is listed in the feed and 404s on play. Renumber
    can't heal that itself: the files already carry their final names, so it has
    nothing left to rename.

    So reconcile the column against the disk directly. The audio for an episode
    always sits beside its video under the same stem (``extract_audio`` is given
    the same target), which is the candidate we look for. Failing that the audio
    is genuinely gone and the column is cleared, which puts the row back in
    ``backfill_audio``'s sights; a row left with no media at all is requeued
    outright. Only safe to call when the media root is mounted — otherwise every
    file looks missing.

    Returns the number of rows changed.
    """
    rows = (
        db.execute(
            select(Download).where(
                Download.status == "complete",
                Download.audio_path.is_not(None),
            )
        )
        .scalars()
        .all()
    )

    repaired = 0
    cleared = 0
    for download in rows:
        if _required_path(download.audio_path).is_file():
            continue

        candidate = Path(download.file_path).with_suffix(".m4a") if download.file_path else None
        if candidate is not None and candidate.is_file():
            download.audio_path = str(candidate)
            download.audio_size_bytes = candidate.stat().st_size
            repaired += 1
            continue

        download.audio_path = None
        download.audio_size_bytes = None
        cleared += 1
        if not download.file_path:
            # Nothing left on disk for this row at all (an audio-only channel):
            # backfill_audio only tops up rows that still have a video, so send
            # it back through the queue instead of leaving it "complete".
            download.status = "pending"
            download.attempts = 0
            download.next_attempt_at = None

    if repaired or cleared:
        db.commit()
        logger.info(
            "Audio paths: %d re-pointed after rename, %d cleared for refetch",
            repaired,
            cleared,
        )
    return repaired + cleared


def _unlink_video_files(mkv_path: Path) -> None:
    """Remove an episode's video artifacts (.mkv, .nfo, thumbnail) but leave any
    extracted ``.m4a`` in place, then tidy now-empty dirs.

    Used when a channel goes audio-only: the podcast audio stays, the video and
    its Jellyfin sidecars go. The surviving ``.m4a`` keeps the season dir alive
    (``rmdir_if_stripped`` sees a non-artwork file), so the climb stops there.
    """
    for p in naming.episode_files(mkv_path):
        if p.suffix == ".m4a":
            continue
        p.unlink(missing_ok=True)
    season_dir = mkv_path.parent
    channel_dir = season_dir.parent
    for d in (season_dir, channel_dir):
        if not naming.rmdir_if_stripped(d):
            break


def run_prune(db: Session) -> int:
    """Reconcile on-disk media against what any user still retains.

    Video files and podcast audio are retained independently: a video's ``.mkv``
    (and its Jellyfin sidecars) survives while any user wants the channel
    archived; its ``.m4a`` survives while any user wants it as a podcast. So a
    channel switched from archive to audio-only loses its video here but keeps
    the audio, and the ``Download`` row is deleted only once neither is wanted.

    Per-user hardlinks are already gone by the time a video is dropped (reconcile
    removes a link the moment no user's library wants it), so unlinking the
    canonical file drops the inode's last reference and frees the disk;
    ``download_links`` cascades on row deletion.

    Returns the number of ``Download`` rows deleted (fully pruned).
    """
    video_keep = retained_video_ids(db)
    audio_keep = retained_podcast_ids(db)
    completed = db.execute(select(Download).where(Download.status == "complete")).scalars().all()

    deleted = 0
    modified = 0
    for download in completed:
        wants_video = download.video_id in video_keep
        wants_audio = download.video_id in audio_keep

        if not wants_video and not wants_audio:
            # Nothing wanted: sweep every artifact (episode_files catches the
            # .mkv, its sidecars and the .m4a together) and delete the row.
            anchor = download.file_path or download.audio_path
            if anchor:
                _unlink_all(Path(anchor))
            db.delete(download)
            deleted += 1
            continue

        if not wants_video and download.file_path:
            # Audio-only now: drop the video + Jellyfin sidecars, keep the audio.
            _unlink_video_files(Path(download.file_path))
            download.file_path = None
            download.file_size_bytes = None
            modified += 1

        if not wants_audio and download.audio_path:
            # Video-only now: drop the extracted audio, keep the video.
            Path(download.audio_path).unlink(missing_ok=True)
            download.audio_path = None
            download.audio_size_bytes = None
            modified += 1

    if deleted or modified:
        db.commit()
    if deleted:
        logger.info("Pruned %d downloads", deleted)
    return deleted


def backfill_audio(db: Session, settings) -> int:
    """Extract audio for completed downloads that should have a podcast but don't.

    So enabling ``generate_podcast`` on an already-archived channel — or widening
    the audio window over an archive that already holds the video — produces
    audio without re-downloading it: on each idle pass we look for ``complete``
    downloads that the podcast retention set wants but which have no
    ``audio_path`` yet, and extract audio from YouTube for them. A
    failure (e.g. throttling) is non-fatal and simply retried on a later pass,
    since ``audio_path`` stays NULL.

    Returns the number of downloads given audio this pass.
    """
    # Gated on the retention set, not the channel intent: an episode outside the
    # audio window would otherwise be extracted here and deleted by the very next
    # run_prune, forever.
    audio_keep = retained_podcast_ids(db)
    rows = (
        db.execute(
            select(Download).where(
                Download.status == "complete",
                Download.audio_path.is_(None),
                Download.file_path.is_not(None),
            )
        )
        .scalars()
        .all()
    )

    done = 0
    for download in rows:
        if download.video_id not in audio_keep:
            continue
        output = _required_path(download.file_path).with_suffix("")
        try:
            audio = ytdlp.extract_audio(
                download.video_id,
                output,
                sleep_interval=settings.ytdlp_sleep_interval,
            )
        except ytdlp.DownloadError as exc:
            logger.warning("Audio backfill failed for %s: %s", download.video_id, exc)
            continue
        download.audio_path = str(audio)
        download.audio_size_bytes = audio.stat().st_size
        db.commit()
        done += 1
    if done:
        logger.info("Backfilled audio for %d downloads", done)
    return done


def backfill_shorts(db: Session, *, limit: int = 15) -> int:
    """Classify already-archived videos on Shorts-excluded channels for pruning.

    Shorts filtering only started gating the download path recently, so channels
    that exclude Shorts may already hold some on disk. This probes a bounded
    batch of their still-unclassified completed downloads each idle pass (each
    video probed at most once — ``classify_videos`` caches the verdict), so
    ``run_prune`` running right after can drop the ones found to be Shorts.

    Kept small per pass so the ``/shorts`` probes stay gentle; the rest are
    picked up on later passes. Returns the number newly identified as Shorts.
    """
    intents = channel_intents(db)
    excluded = {cid for cid, intent in intents.items() if intent.download and not intent.include_shorts}
    if not excluded:
        return 0

    # Completed downloads with no verdict yet, then the ones among them in an
    # excluding channel or playlist. Both lookups go by video id: verdicts and
    # video sources cover every backfilled upload, far more than were ever
    # downloaded, so reading them whole each idle pass is what not to do.
    unclassified = (
        db.execute(
            select(Download.video_id).where(
                Download.status == "complete",
                ~select(VideoShort.video_id).where(VideoShort.video_id == Download.video_id).exists(),
            )
        )
        .scalars()
        .all()
    )
    if not unclassified:
        return 0
    sources = sources_of(db, unclassified)
    todo = sorted(v for v in unclassified if sources[v] & excluded)[:limit]
    if not todo:
        return 0

    verdicts = classify_videos(todo, db)
    found = sum(1 for v in todo if verdicts.get(v))
    if found:
        logger.info("Backfill classified %d archived Shorts for pruning", found)
    return found


# YouTube serves avatars/banners more reliably to a browser-like UA, same as
# the poller's feed fetches.
_ART_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


def _fetch_image(url: str, dest: Path) -> bool:
    """Download ``url`` to ``dest`` atomically. Returns success.

    Non-fatal on failure — artwork is a nicety, and a later idle pass retries
    since the destination file stays absent.
    """
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True, headers={"User-Agent": _ART_UA}) as client:
            resp = client.get(url)
            resp.raise_for_status()
            data = resp.content
    except httpx.HTTPError as exc:
        logger.warning("Artwork fetch failed for %s: %s", url, exc)
        return False
    if not data:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return True


def backfill_channel_art(db: Session, *, limit: int = 5) -> int:
    """Fetch avatar/banner URLs for archived channels that lack them, and
    cover art for archived playlists.

    Only channels and playlists with at least one completed download are
    probed, so we never hit YouTube for one we don't archive. Bounded per
    pass to keep these extra requests gentle. A successful probe with no
    images still records an empty ``thumbnail_url`` sentinel so the channel
    isn't re-probed forever; genuine failures leave it NULL to retry later.

    Returns the number of channels newly given art this pass.
    """
    vs = video_sources()
    archived = (
        select(vs.c.source_id)
        .join(Download, Download.video_id == vs.c.video_id)
        .where(Download.status == "complete")
        .distinct()
    )
    channels = (
        db.execute(
            select(Channel).where(
                Channel.channel_id.in_(archived),
                Channel.thumbnail_url.is_(None),
            )
        )
        .scalars()
        .all()[:limit]
    )

    done = 0
    for channel in channels:
        if channel.platform == playlists.PLATFORM:
            # A playlist has no avatar or banner, just its cover.
            try:
                channel.thumbnail_url = playlists.fetch_cover(channel.channel_id) or ""
            except httpx.HTTPError as exc:
                logger.warning("Playlist cover fetch failed for %s: %s", channel.channel_id, exc)
                continue
            db.commit()
            done += 1
            continue
        try:
            art = ytdlp.probe_channel(channel.channel_id)
        except ytdlp.ProbeError as exc:
            logger.warning("Channel art probe failed for %s: %s", channel.channel_id, exc)
            continue
        # "" is the "probed, none found" sentinel; a real URL is truthy.
        channel.thumbnail_url = art.avatar_url or ""
        channel.banner_url = art.banner_url
        db.commit()
        done += 1
    if done:
        logger.info("Fetched channel art for %d channels", done)
    return done


def _ensure_art_link(src: Path, dst: Path) -> bool:
    """Hardlink ``src`` to ``dst`` if ``src`` exists and ``dst`` doesn't."""
    if src.exists() and not dst.exists():
        naming.hardlink(src, dst)
        return True
    return False


def _canonical_art_dir(media_root: str, series: Channel) -> Path:
    """Where a series' canonical poster/backdrop live. By id for a playlist,
    so one titled like a channel can't share that channel's art."""
    name = series.channel_id if series.platform == playlists.PLATFORM else series.title
    return naming.canonical_channel_dir(media_root, name)


def sync_library_art(db: Session, media_root: str) -> int:
    """Materialise channel/season posters into each user's library. Idempotent.

    Two steps: (1) fetch each archived channel's avatar/banner (a playlist's
    cover) into a single canonical ``poster.jpg``/``backdrop.jpg`` under
    ``.canonical/``, then (2) hardlink those into every subscriber's
    ``{Channel}/`` (series art) and ``{Channel}/Season {YYYY}/`` (season art)
    folders, sharing one inode the same way episodes do. Season posters reuse
    the channel avatar so seasons aren't blank tiles. Returns the number of art
    hardlinks created this pass.
    """
    channels = {c.channel_id: c for c in db.execute(select(Channel)).scalars().all()}
    links = [link for link in db.execute(select(DownloadLink)).scalars().all() if link.link_path]
    linked_ids = {link.video_id for link in links}
    sources = sources_of(db, linked_ids)
    # Just the linked videos' uploaders, not the whole (backfilled) table.
    uploaders = dict(
        db.execute(select(Video.video_id, Video.channel_id).where(Video.video_id.in_(linked_ids))).tuples().all()
    )

    def series_for(link: DownloadLink) -> Channel | None:
        """The channel or playlist whose series folder ``link`` is in — by the
        folder's name, since that's what ``reconcile_links`` named it after."""
        folder = _required_path(link.link_path).parent.parent.name
        uploader_id = uploaders.get(link.video_id)
        uploader = channels.get(uploader_id) if uploader_id else None
        named = (channels.get(cid) for cid in sorted(sources.get(link.video_id, ())))
        # Failing a match, its channel: one renamed since keeps its old folder.
        series = next((ch for ch in named if ch is not None and naming.sanitize(ch.title) == folder), uploader)
        # A blank thumbnail_url means "probed, no art" — nothing to place.
        return series if series is not None and series.thumbnail_url else None

    linked = [(link, series) for link in links if (series := series_for(link)) is not None]

    # Step 1: ensure the canonical art files exist for every linked series.
    for series in {series.channel_id: series for _, series in linked}.values():
        cdir = _canonical_art_dir(media_root, series)
        poster = cdir / naming.POSTER_NAME
        if series.thumbnail_url and not poster.exists():
            _fetch_image(series.thumbnail_url, poster)
        if series.banner_url:
            backdrop = cdir / naming.BACKDROP_NAME
            if not backdrop.exists():
                _fetch_image(series.banner_url, backdrop)

    # Step 2: hardlink canonical art into each user's channel + season dirs.
    created = 0
    for link, series in linked:
        cdir = _canonical_art_dir(media_root, series)
        canon_poster = cdir / naming.POSTER_NAME
        canon_backdrop = cdir / naming.BACKDROP_NAME
        season_dir = _required_path(link.link_path).parent
        user_channel_dir = season_dir.parent
        try:
            created += _ensure_art_link(canon_poster, user_channel_dir / naming.POSTER_NAME)
            created += _ensure_art_link(canon_poster, season_dir / naming.POSTER_NAME)
            created += _ensure_art_link(canon_backdrop, user_channel_dir / naming.BACKDROP_NAME)
        except OSError as exc:
            logger.warning("Art hardlink failed for %s: %s", link.link_path, exc)
    if created:
        logger.info("Linked %d library art files", created)
    return created


def _sleep_between_downloads(settings) -> None:
    """Space out consecutive downloads so a big queue doesn't look like a burst.

    Jittered like the poller's per-channel delay: sleep the base delay plus up
    to the same again. A no-op when the delay is 0 (tests, or explicit opt-out)
    or when a shutdown has been signalled, so SIGTERM stays responsive.
    """
    delay = settings.download_delay_seconds
    if delay <= 0 or _shutdown:
        return
    time.sleep(delay + random.uniform(0, delay))


def _record_download(row: Download, seconds: float) -> str:
    """Count one ``process()`` attempt from the state it left the row in.

    Returns the outcome: 'complete', 'skipped', 'failed', 'retry' (back to
    pending with a backoff) or 'error' (``process()`` raised mid-way).
    """
    try:
        status, reason = row.status, row.skip_reason
        video_bytes, audio_bytes = row.file_size_bytes, row.audio_size_bytes
    except Exception:  # noqa: BLE001
        # The session can be unusable after process() failed; don't let
        # bookkeeping mask the original error.
        status = reason = video_bytes = audio_bytes = None
    if status in ("complete", "skipped", "failed"):
        outcome = status
    elif status == "pending":
        outcome = "retry"
    else:
        outcome = "error"
    metrics.downloads.add(1, {"outcome": outcome, "reason": reason or ""})
    metrics.download_duration.record(seconds, {"outcome": outcome})
    if outcome == "complete":
        if video_bytes:
            metrics.downloaded_bytes.add(video_bytes, {"kind": "video"})
        if audio_bytes:
            metrics.downloaded_bytes.add(audio_bytes, {"kind": "audio"})
    return outcome


def run_forever() -> None:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    configure_logging()
    settings = get_settings()
    session_factory = get_session_factory()
    media_root = settings.media_root
    logger.info("Downloader worker started (media_root=%s)", media_root)

    # Edge-triggered so we log the transition once, not every idle tick.
    media_ready_last: bool | None = None
    # One-off migration to date-based episode numbering plus the audio-path
    # repair that goes with it, run the first time we see ready media (so files
    # are actually reachable — and so a missing file means missing, not
    # unmounted). Idempotent, but there's no reason to re-scan every download on
    # each iteration once it's done.
    renumbered = False

    while not _shutdown:
        ready = naming.media_is_ready(media_root, allow_unmounted=settings.allow_unmounted_media)
        if ready != media_ready_last:
            if ready:
                logger.info("media_root %s is ready; downloads enabled", media_root)
            else:
                logger.warning(
                    "media_root %s is not a writable mount — downloads paused "
                    "until storage is attached. Pending items will wait.",
                    media_root,
                )
            media_ready_last = ready
        if not ready:
            # Worker stays alive; it just doesn't claim or download anything, so
            # nothing lands in the container's ephemeral filesystem.
            time.sleep(_IDLE_SLEEP)
            continue

        if not renumbered:
            db = session_factory()
            # Its own root span, so a failure here shows as a failed trace
            # and its log carries a trace id like the iterations' do.
            with tracer.start_as_current_span("renumber episodes"):
                try:
                    renumber_episodes(db, media_root)
                    # Heals archives migrated by an earlier renumber that left
                    # audio_path pointing at the pre-rename name.
                    repair_audio_paths(db)
                except Exception:  # noqa: BLE001  (record_failure logs it)
                    record_failure(logger, "Episode renumber pass failed")
                    db.rollback()
                finally:
                    db.close()
            renumbered = True

        db = session_factory()
        processed = False
        # Set on the idle and error paths, which sleep once the iteration's
        # span has ended so the trace covers the work rather than the wait.
        back_off = False
        with tracer.start_as_current_span("worker iteration") as span:
            try:
                reap_stale(db)
                row = claim_one(db)
                if row is None:
                    span.update_name("maintenance")
                    # Idle: classify any archived Shorts on channels that now
                    # exclude them, reconcile per-user libraries against current
                    # subscriptions, backfill podcast audio for channels newly
                    # opted in and cut SponsorBlock segments from it, and prune
                    # anything no user retains (including those
                    # freshly-identified Shorts).
                    #
                    # Each step gets its own span, so a trace shows which one
                    # its SQL and HTTP calls belong to.
                    with tracer.start_as_current_span("backfill_shorts"):
                        backfill_shorts(db)
                    # Pick up chapters YouTube added after a video was archived.
                    with tracer.start_as_current_span("recheck_chapters"):
                        recheck_chapters(db)
                    with tracer.start_as_current_span("reconcile_links"):
                        reconcile_links(db, media_root)
                    with tracer.start_as_current_span("backfill_audio"):
                        backfill_audio(db, settings)
                    with tracer.start_as_current_span("refresh_audio_cuts"):
                        sponsor_cuts.refresh_audio_cuts(db, media_root)
                    # Give channels their avatars/banners, then materialise
                    # series/season posters into each user's library so Jellyfin
                    # views don't blend together.
                    with tracer.start_as_current_span("backfill_channel_art"):
                        backfill_channel_art(db)
                    with tracer.start_as_current_span("sync_library_art"):
                        sync_library_art(db, media_root)
                    with tracer.start_as_current_span("run_prune"):
                        run_prune(db)
                    back_off = True
                else:
                    span.update_name("download")
                    span.set_attribute("video.id", row.video_id)
                    started = time.monotonic()
                    try:
                        process(row, db)
                    finally:
                        outcome = _record_download(row, time.monotonic() - started)
                        span.set_attribute("download.outcome", outcome)
                    # Link the freshly downloaded file into its subscribers'
                    # libraries immediately, rather than waiting for the next
                    # idle pass.
                    reconcile_links(db, media_root)
                    processed = True
            except Exception:  # noqa: BLE001  (record_failure logs it)
                record_failure(logger, "Worker iteration failed")
                db.rollback()
                back_off = True
            finally:
                db.close()

        if back_off:
            time.sleep(_IDLE_SLEEP)
            continue

        # Space out real downloads (session closed first, so we don't hold it
        # open while sleeping). Only after an actual attempt — the idle path
        # already sleeps, and errors back off on their own.
        if processed:
            _sleep_between_downloads(settings)

    logger.info("Downloader worker stopped")


if __name__ == "__main__":
    run_forever()
