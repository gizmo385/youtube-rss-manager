from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from ...tracing import record_failure, tracer
from ..config import get_settings
from ..db import get_session_factory
from ..models import YoutubeAccount
from .sync import sync_account

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()


@tracer.start_as_current_span("job sync_all_accounts")
def sync_all_accounts() -> None:
    """Scheduled job: sync every YoutubeAccount."""
    db = get_session_factory()()
    settings = get_settings()
    try:
        accounts = db.execute(select(YoutubeAccount)).scalars().all()
        for account in accounts:
            try:
                count = sync_account(account, db, settings)
                db.commit()
                logger.info(
                    "Synced account %s (%s): %d subs",
                    account.id,
                    account.channel_title,
                    count,
                )
            except Exception:  # noqa: BLE001  (record_failure logs it)
                record_failure(logger, "Sync failed for account %s", account.id)
                db.rollback()
    finally:
        db.close()


@tracer.start_as_current_span("job poll_videos")
def poll_videos() -> None:
    """Scheduled job: persist new videos from channel RSS and enqueue downloads.

    Cheap enough to live in the web process — it's HTTP fetches and inserts,
    not media. The actual downloading runs in a separate container.
    """
    from .poller import poll_all_channels
    from .shorts import classify_recent
    from .watch import WINDOW

    db = get_session_factory()()
    try:
        poll_all_channels(db)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Video poll failed")
        db.rollback()
    # Then classify what's new, so the Watch tab can hide Shorts the feed
    # didn't mark as such. A separate step: a failed poll still leaves earlier
    # uploads to classify.
    try:
        classify_recent(db, since=datetime.now(UTC) - WINDOW)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Shorts classification failed")
        db.rollback()
    # And look up the length of what's new (and some of the backlog), which
    # the feed doesn't carry.
    try:
        import httpx

        from .durations import fill_durations

        with httpx.Client(timeout=30.0) as client:
            fill_durations(db, get_settings(), client)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Video length lookup failed")
        db.rollback()
    finally:
        db.close()


@tracer.start_as_current_span("job backfill_history")
def backfill_history() -> None:
    """Scheduled job: fetch a few pages of channels' older uploads, for search."""
    import httpx

    from . import history

    db = get_session_factory()()
    try:
        with httpx.Client(timeout=30.0) as client:
            history.backfill_history(db, get_settings(), client)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "History backfill failed")
        db.rollback()
    finally:
        db.close()


@tracer.start_as_current_span("job sync_jellyfin")
def sync_jellyfin() -> None:
    """Scheduled job: resolve item ids and reconcile Jellyfin playlists.

    HTTP + DB only (no media I/O), so it lives in the web process. A no-op for
    users without a Jellyfin account configured.
    """
    from .jellyfin_sync import sync_all

    db = get_session_factory()()
    try:
        sync_all(db)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Jellyfin sync failed")
        db.rollback()
    finally:
        db.close()


@tracer.start_as_current_span("job sync_freshrss")
def sync_freshrss(user_id: int | None = None) -> None:
    """Scheduled job: reconcile watched state with FreshRSS read state, for
    everyone or just ``user_id``. A no-op for users without FreshRSS set up."""
    from .freshrss_sync import sync_all, sync_one

    db = get_session_factory()()
    try:
        if user_id is None:
            sync_all(db)
        else:
            sync_one(db, user_id)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "FreshRSS sync failed")
        db.rollback()
    finally:
        db.close()


@tracer.start_as_current_span("job sync_audiobookshelf")
def sync_audiobookshelf() -> None:
    """Scheduled job: sync listening progress with Audiobookshelf. A no-op for
    users without an Audiobookshelf account."""
    from .audiobookshelf_sync import sync_all

    db = get_session_factory()()
    try:
        sync_all(db)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Audiobookshelf sync failed")
        db.rollback()
    finally:
        db.close()


def sync_freshrss_soon(user_id: int, delay_seconds: float = 3) -> None:
    """Schedule a one-off FreshRSS sync for ``user_id``, to push a watched change
    made here without waiting for the interval. A burst of changes (marking a
    category, toggling back and forth) collapses into the one pending run.
    Best-effort: if it doesn't run, the interval job catches up."""
    try:
        scheduler.add_job(
            sync_freshrss,
            "date",
            args=[user_id],
            run_date=datetime.now(UTC) + timedelta(seconds=delay_seconds),
            id=f"sync_freshrss_{user_id}",
            replace_existing=True,
            misfire_grace_time=60,
        )
    except Exception:
        logger.debug("Could not schedule FreshRSS sync (scheduler not running?)", exc_info=True)


def start_scheduler() -> None:
    scheduler.add_job(
        sync_all_accounts,
        "interval",
        hours=6,
        id="sync_all",
        replace_existing=True,
    )
    settings = get_settings()
    interval = settings.poll_interval_minutes
    scheduler.add_job(
        poll_videos,
        "interval",
        minutes=interval,
        id="poll_videos",
        replace_existing=True,
        # Warm the feed cache right after startup instead of a full interval
        # later: the feed proxy now serves only from cache, so an empty cache
        # after a deploy means every feed 503s until the first sweep runs.
        next_run_time=datetime.now(UTC) + timedelta(seconds=10),
        # A slow sweep must never overlap itself once the interval also fires.
        max_instances=1,
        coalesce=True,
    )
    jellyfin_interval = settings.jellyfin_sync_interval_minutes
    scheduler.add_job(
        sync_jellyfin,
        "interval",
        minutes=jellyfin_interval,
        id="sync_jellyfin",
        replace_existing=True,
    )
    freshrss_interval = settings.freshrss_sync_interval_minutes
    scheduler.add_job(
        sync_freshrss,
        "interval",
        minutes=freshrss_interval,
        id="sync_freshrss",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        sync_audiobookshelf,
        "interval",
        minutes=settings.audiobookshelf_sync_interval_minutes,
        id="sync_audiobookshelf",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    if settings.youtube_api_key and settings.youtube_backfill_daily_units > 0:
        scheduler.add_job(
            backfill_history,
            "interval",
            minutes=15,
            id="backfill_history",
            replace_existing=True,
            # After the startup poll has warmed the feeds.
            next_run_time=datetime.now(UTC) + timedelta(minutes=5),
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    logger.info(
        "Schedulers started (subscription sync every 6h, video poll every %dm, Jellyfin sync every %dm, "
        "FreshRSS sync every %dm)",
        interval,
        jellyfin_interval,
        freshrss_interval,
    )


@tracer.start_as_current_span("job warm_new_channels")
def warm_new_channels() -> None:
    """One-off job: poll channels that have no cached feed yet."""
    from .poller import warm_uncached_channels

    db = get_session_factory()()
    try:
        warm_uncached_channels(db)
    except Exception:  # noqa: BLE001  (record_failure logs it)
        record_failure(logger, "Warming new channels failed")
        db.rollback()
    finally:
        db.close()


def warm_new_channels_soon(delay_seconds: float = 1) -> None:
    """Schedule a one-off poll of just the channels with no cached feed.

    Called after a channel is added or an account synced, so a freshly-visible
    channel's feed URL stops 503ing in seconds. It's a separate job rather than
    a nudge of ``poll_videos`` so it isn't stuck behind a sweep that's already
    running. Best-effort: a no-op if the scheduler isn't running (e.g. tests).
    """
    try:
        scheduler.add_job(
            warm_new_channels,
            "date",
            run_date=datetime.now(UTC) + timedelta(seconds=delay_seconds),
            id="warm_new_channels",
            # A run already in progress re-checks for uncached channels before it
            # exits, so replacing the pending run (or being skipped while one is
            # in progress) doesn't drop a new channel.
            replace_existing=True,
            misfire_grace_time=60,
        )
    except Exception:
        logger.debug("Could not schedule warm job (scheduler not running?)", exc_info=True)


def stop_scheduler() -> None:
    scheduler.shutdown(wait=False)
