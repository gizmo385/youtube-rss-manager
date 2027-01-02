"""The Watch tab: recent uploads by category, with per-user watched state.

The page ships its whole feed as embedded JSON and the client does the
filtering, layout switching and keyboard navigation — those are all instant,
local operations on a few hundred items. Only watched-state changes round-trip.

Archived videos play in the page straight from the archive mount (``/media``),
rather than through Jellyfin: streaming from Jellyfin would put the account's
API key — an admin-level dashboard key — in the browser. The key stays
server-side and is only used to mark the item played (``/played``).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...downloader import webm
from ..db import get_db
from ..deps import get_current_user
from ..models import Download, DownloadLink, JellyfinAccount, User, Video
from ..services import chapters, sponsorblock
from ..services.crypto import decrypt_token
from ..services.jellyfin import JellyfinClient, JellyfinError
from ..services.sources import followed_video_ids
from ..services.stats import shell_stats
from ..services.watch import build_watch_feed, channel_section, save_progress, search_videos, set_watched
from ..templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/watch", tags=["watch"])


class WatchedUpdate(BaseModel):
    # Bounded so "mark the whole category watched" fits but nothing silly does.
    keys: list[str] = Field(max_length=2000)
    watched: bool


class ProgressUpdate(BaseModel):
    key: str = Field(max_length=255)
    position: float = Field(ge=0)
    duration: float | None = Field(default=None, ge=0)


@router.get("")
def watch_page(
    request: Request,
    channel: str | None = Query(None, max_length=255),
    play: str | None = Query(None, max_length=255),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """The Watch tab. ``channel`` and ``play`` come from a video clicked on a
    channel page: that channel's videos are shown as a section of their own
    (the video may be older than the feed reaches) and ``play`` starts in
    the player."""
    opened = channel_section(user, db, channel) if channel else None
    if opened is not None:
        opened["play"] = play
    return templates.TemplateResponse(
        request,
        "watch.html",
        context={
            "user": user,
            "active_nav": "watch",
            "stats": shell_stats(user, db),
            "feed": build_watch_feed(user, db),
            "opened": opened,
        },
    )


@router.get("/feed")
def watch_feed(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """The same feed the page embeds, for its periodic refresh."""
    return build_watch_feed(user, db)


@router.get("/search")
def search(
    q: str = Query("", max_length=200),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Videos matching ``q`` across everything stored, beyond the feed's
    window and including descriptions — what the page shows under its own
    matches."""
    return {"query": q, "videos": search_videos(user, db, q)}


@router.post("/watched", status_code=204)
def update_watched(
    body: WatchedUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    set_watched(user, db, [k[:255] for k in body.keys], body.watched)
    # Push the change to FreshRSS (a no-op without an account there).
    from ..services.scheduler import sync_freshrss_soon

    sync_freshrss_soon(user.id)
    return Response(status_code=204)


@router.post("/progress", status_code=204)
def update_progress(
    body: ProgressUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the in-page player's position, for resuming and "Continue watching"."""
    save_progress(user, db, body.key, body.position, body.duration)
    return Response(status_code=204)


@router.get("/segments/{video_id}")
def video_segments(
    video_id: str,
    channel: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """The SponsorBlock mode for this video and, unless it's off, the segments
    to show or skip, in seconds. The mode and kinds are the ones for
    ``channel``, the channel or playlist the video is being played from,
    falling back to the video's own channel."""
    channel_id = channel or db.execute(select(Video.channel_id).where(Video.video_id == video_id)).scalar_one_or_none()
    mode = sponsorblock.resolve_mode(db, user, channel_id) if channel_id else "off"
    if mode == "off" or not channel_id:
        return {"mode": mode, "segments": []}
    found = sponsorblock.segments(video_id, sponsorblock.resolve_categories(db, user, channel_id))
    return {
        "mode": mode,
        "segments": [{"start": s.start, "end": s.end, "category": s.category} for s in found],
    }


@router.get("/chapters/{video_id}")
def video_chapters(
    video_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """The video's own chapters (not SponsorBlock's), in seconds, or none.
    ``end`` is null where only the start is known: the next chapter's start,
    or the end of the video, ends it.

    One we have none for may be asked about on YouTube first (see
    services.chapters.look_up_if_due). The player asks for these once the
    video is playing, so the wait for that doesn't hold anything up."""
    found = chapters.for_video(db, video_id) or chapters.look_up_if_due(db, video_id)
    return {"chapters": chapters.to_json(found)}


@router.get("/media/{video_id}")
def archived_media(
    video_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Stream an archived video for the in-page player, with range support
    for seeking. Only for channels and playlists the user subscribes to, so
    this isn't an open file server over the archive."""
    path = db.execute(
        select(Download.file_path).where(
            Download.video_id == video_id,
            Download.video_id.in_(followed_video_ids(user.id, include_ignored=True)),
            Download.status == "complete",
            Download.file_path.is_not(None),
        )
    ).scalar_one_or_none()
    if path is None or not os.path.isfile(path):
        # Not archived, or the media volume isn't mounted into this container.
        raise HTTPException(status_code=404)
    # Most archived files are WebM inside despite the .mkv name (see
    # downloader/webm.py). Saying so lets Safari, which won't touch
    # video/x-matroska, try them.
    media_type = "video/webm" if webm.doctype(Path(path)) == "webm" else "video/x-matroska"
    return FileResponse(path, media_type=media_type)


@router.post("/played/{video_id}", status_code=204)
def mark_played_in_jellyfin(
    video_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Mark an archived video played in the user's Jellyfin, after they've
    watched it in the in-page player — so Jellyfin doesn't keep offering it."""
    account = db.execute(select(JellyfinAccount).where(JellyfinAccount.user_id == user.id)).scalar_one_or_none()
    item_id = db.execute(
        select(DownloadLink.jellyfin_item_id).where(DownloadLink.user_id == user.id, DownloadLink.video_id == video_id)
    ).scalar_one_or_none()
    if account is None or not account.jellyfin_user_id or not item_id:
        raise HTTPException(status_code=404)
    client = JellyfinClient(base_url=account.base_url, api_key=decrypt_token(account.api_key_encrypted))
    try:
        client.mark_played(item_id, account.jellyfin_user_id)
    except JellyfinError as exc:
        logger.warning("Couldn't mark %s played in Jellyfin for user %s: %s", video_id, user.id, exc)
        raise HTTPException(status_code=502, detail="Jellyfin request failed") from exc
    return Response(status_code=204)
