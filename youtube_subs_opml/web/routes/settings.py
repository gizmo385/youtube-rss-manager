from __future__ import annotations

import logging
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from ...downloader.naming import CANONICAL_SUBDIR, LIBRARIES_SUBDIR
from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user, get_optional_user
from ..forms import FormValues, form_text, form_texts
from ..models import (
    AudiobookshelfAccount,
    AudiobookshelfProgress,
    Category,
    FreshRssAccount,
    FreshRssItem,
    JellyfinAccount,
    OpmlToken,
    User,
    YoutubeAccount,
)
from ..services import branding, sponsorblock
from ..services import downloads as downloads_service
from ..services.audiobookshelf import AudiobookshelfError
from ..services.audiobookshelf_sync import add_feed
from ..services.audiobookshelf_sync import client_for as audiobookshelf_client
from ..services.audiobookshelf_sync import feed_url as audiobookshelf_feed_url
from ..services.audiobookshelf_sync import sync_one as sync_audiobookshelf_one
from ..services.crypto import decrypt_token, encrypt_token
from ..services.freshrss_sync import client_for, sync_one
from ..services.jellyfin import JellyfinClient
from ..services.prefs import (
    LINK_TARGETS,
    parse_inherit_int,
    parse_link_target,
    parse_required_int,
)
from ..services.stats import shell_stats
from ..services.sync import sync_account
from ..services.themes import AUTO_THEME, THEMES, parse_theme
from ..templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"])


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _status_or_none(value: str | None) -> str | None:
    text = _clean(value)
    return text if text in downloads_service.DOWNLOAD_STATUSES else None


def _table_context(db: Session, user: User, params: FormValues) -> dict:
    """Build the download-history table context from query/form params.

    Shared by the initial page render, the htmx filter/pagination endpoint, and
    the retry endpoints, so filters and the current page survive a retry.
    """
    channel_id = _clean(form_text(params, "channel_id"))
    category_id = _int_or_none(form_text(params, "category_id"))
    status = _status_or_none(form_text(params, "status"))
    q = _clean(form_text(params, "q"))
    page = _int_or_none(form_text(params, "page")) or 1

    data = downloads_service.list_downloads(
        db,
        user.id,
        channel_id=channel_id,
        category_id=category_id,
        status=status,
        q=q,
        page=page,
    )
    active = {
        k: v
        for k, v in (
            ("channel_id", channel_id),
            ("category_id", category_id),
            ("status", status),
            ("q", q),
        )
        if v not in (None, "")
    }
    return {
        "user": user,
        **data,
        "f_channel_id": channel_id or "",
        "f_category_id": category_id or "",
        "f_status": status or "",
        "f_q": q or "",
        # Current filters as a query string, for pagination links to preserve.
        "filter_qs": urlencode(active),
    }


@router.get("/settings")
def settings_page(
    request: Request,
    tab: str | None = None,
    jellyfin_test: str | None = None,
    jellyfin_sync: str | None = None,
    audiobookshelf_test: str | None = None,
    audiobookshelf_sync: str | None = None,
    audiobookshelf_add: str | None = None,
    freshrss_test: str | None = None,
    freshrss_sync: str | None = None,
    dl: str | None = None,
    dl_n: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    accounts = db.execute(select(YoutubeAccount).where(YoutubeAccount.user_id == user.id)).scalars().all()

    opml_token = db.execute(select(OpmlToken).where(OpmlToken.user_id == user.id)).scalar_one_or_none()

    categories = db.execute(select(Category).where(Category.user_id == user.id).order_by(Category.name)).scalars().all()

    jellyfin = db.execute(select(JellyfinAccount).where(JellyfinAccount.user_id == user.id)).scalar_one_or_none()
    audiobookshelf = db.execute(
        select(AudiobookshelfAccount).where(AudiobookshelfAccount.user_id == user.id)
    ).scalar_one_or_none()
    freshrss = db.execute(select(FreshRssAccount).where(FreshRssAccount.user_id == user.id)).scalar_one_or_none()

    abs_libraries, abs_feed_urls = _audiobookshelf_state(audiobookshelf)
    abs_feeds = None
    if abs_feed_urls is not None and opml_token is not None:
        abs_feeds = {
            slug
            for slug in ["", *(c.slug for c in categories)]
            if audiobookshelf_feed_url(opml_token.token, slug or None) in abs_feed_urls
        }

    settings = get_settings()
    # The subtree an admin points this user's Jellyfin library at. The relative
    # subpath is the only structure the app imposes; the absolute path just shows
    # where it lands inside the container's media root. Kept in sync with the
    # worker's layout via the shared naming constants.
    library_subpath = f"{LIBRARIES_SUBDIR}/{user.id}"
    library_path = f"{settings.media_root}/{library_subpath}"

    active_tab = "downloads" if tab in ("downloads", "downloader") else "settings"

    context = {
        "user": user,
        "accounts": accounts,
        "opml_token": opml_token,
        "categories": categories,
        "base_url": settings.base_url,
        "jellyfin": jellyfin,
        "jellyfin_test": jellyfin_test,
        "jellyfin_sync": jellyfin_sync,
        "audiobookshelf": audiobookshelf,
        "audiobookshelf_test": audiobookshelf_test,
        "audiobookshelf_sync": audiobookshelf_sync,
        "audiobookshelf_add": audiobookshelf_add,
        # Podcast libraries the token's user can open (None: couldn't ask), and
        # which of this user's podcast feeds are already in the chosen one,
        # keyed by category slug ("" for all channels).
        "audiobookshelf_libraries": abs_libraries,
        "audiobookshelf_feeds": abs_feeds,
        "freshrss": freshrss,
        "freshrss_test": freshrss_test,
        "freshrss_sync": freshrss_sync,
        "library_path": library_path,
        "library_subpath": library_subpath,
        "canonical_subdir": CANONICAL_SUBDIR,
        "media_root": settings.media_root,
        "link_targets": LINK_TARGETS,
        "sponsorblock_modes": [("off", "Off"), ("show", "Show"), ("skip", "Skip")],
        "podcast_sponsorblock_modes": [("off", "Off"), ("remove", "Remove")],
        "sponsorblock_categories": sponsorblock.CATEGORIES,
        "themes": THEMES,
        "auto_theme": AUTO_THEME,
        "user_sponsorblock_categories": sponsorblock.user_categories(user),
        "user_podcast_sponsorblock_categories": sponsorblock.user_categories(user, podcast=True),
        "max_duration_minutes": user.max_duration_seconds // 60,
        "min_duration_minutes": user.min_duration_seconds // 60,
        "active_nav": active_tab,
        "active_tab": active_tab,
        "stats": shell_stats(user, db),
        # Downloader tab: summary counts, retry-all count, filter options, and
        # the first page of the (unfiltered) history table.
        "download_counts": downloads_service.status_counts(db, user.id),
        "recoverable": downloads_service.recoverable_count(db, user.id),
        "filter_channels": downloads_service.subscribed_channels(db, user.id),
        "download_statuses": downloads_service.DOWNLOAD_STATUSES,
        "dl": dl,
        "dl_n": dl_n,
    }
    context.update(_table_context(db, user, request.query_params))
    return templates.TemplateResponse(request, "settings.html", context=context)


@router.post("/sync/{account_id}")
def trigger_sync(
    account_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    account = db.execute(
        select(YoutubeAccount).where(
            YoutubeAccount.id == account_id,
            YoutubeAccount.user_id == user.id,
        )
    ).scalar_one_or_none()
    if account is None:
        raise HTTPException(status_code=404, detail="YouTube account not found")

    sync_account(account, db, get_settings())
    db.commit()

    # Newly-synced subscriptions have no cached feed yet; warm just those so their
    # feed URLs work in seconds rather than 503ing until a sweep reaches them.
    from ..services.scheduler import warm_new_channels_soon

    warm_new_channels_soon()

    return RedirectResponse("/settings", status_code=303)


@router.get("/manifest.webmanifest")
def web_manifest(user: User | None = Depends(get_optional_user)) -> JSONResponse:
    """The install manifest, named the way this user named the app.

    Never cached: a renamed app should install under its new name.
    """
    return JSONResponse(
        branding.manifest(user),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/settings/defaults")
async def update_defaults(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    form = await request.form()
    user.app_name = branding.parse_app_name(form_text(form, "app_name"))
    user.mark_watched_at = "finish" if form_text(form, "mark_watched_at") == "finish" else "open"
    user.include_shorts = "include_shorts" in form
    user.include_live = "include_live" in form

    # Archive defaults (the root of the cascade — never NULL).
    user.download_enabled = "download_enabled" in form
    user.generate_podcast = "generate_podcast" in form
    user.keep_last_n = parse_required_int(form_text(form, "keep_last_n"), 15)
    # Blank means "same window as the video" rather than "inherit from a level
    # above" — there is no level above the user.
    user.keep_last_n_audio = parse_inherit_int(form_text(form, "keep_last_n_audio"))
    user.max_duration_seconds = parse_required_int(form_text(form, "max_duration_minutes"), 0) * 60
    user.min_duration_seconds = parse_required_int(form_text(form, "min_duration_minutes"), 0) * 60
    user.link_target = parse_link_target(form_text(form, "link_target"), allow_inherit=False)

    user.sponsorblock = sponsorblock.parse_mode(form_text(form, "sponsorblock"), allow_inherit=False)
    user.sponsorblock_categories = sponsorblock.parse_categories(form_texts(form, "sponsorblock_categories"))
    user.podcast_sponsorblock = sponsorblock.parse_mode(
        form_text(form, "podcast_sponsorblock"), allow_inherit=False, modes=sponsorblock.PODCAST_MODES
    )
    user.podcast_sponsorblock_categories = sponsorblock.parse_categories(
        form_texts(form, "podcast_sponsorblock_categories")
    )
    db.commit()
    if request.headers.get("HX-Request"):
        # Saved as it changed; the page already shows the new value.
        return Response(status_code=204)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/theme")
async def update_theme(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Save the colour theme. The picker has already applied it to the page."""
    form = await request.form()
    user.theme = parse_theme(form_text(form, "theme"))
    db.commit()
    if request.headers.get("HX-Request"):
        return Response(status_code=204)
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/jellyfin")
async def update_jellyfin(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Save the user's Jellyfin connection.

    The API key is write-only in the UI: a blank field on an existing account
    leaves the stored key untouched, so the page can render without echoing the
    secret back. Creating a new account requires a key.
    """
    form = await request.form()
    base_url = (form_text(form, "base_url") or "").strip()
    api_key = (form_text(form, "api_key") or "").strip()
    jellyfin_user_id = (form_text(form, "jellyfin_user_id") or "").strip()

    if not base_url:
        raise HTTPException(status_code=400, detail="Jellyfin base URL is required")

    account = db.execute(select(JellyfinAccount).where(JellyfinAccount.user_id == user.id)).scalar_one_or_none()

    if account is None:
        if not api_key:
            raise HTTPException(status_code=400, detail="An API key is required")
        db.add(
            JellyfinAccount(
                user_id=user.id,
                base_url=base_url,
                api_key_encrypted=encrypt_token(api_key),
                jellyfin_user_id=jellyfin_user_id,
            )
        )
    else:
        account.base_url = base_url
        account.jellyfin_user_id = jellyfin_user_id
        if api_key:
            account.api_key_encrypted = encrypt_token(api_key)

    db.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/jellyfin/test")
def test_jellyfin(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Verify stored Jellyfin credentials against the live instance."""
    account = db.execute(select(JellyfinAccount).where(JellyfinAccount.user_id == user.id)).scalar_one_or_none()
    if account is None:
        return RedirectResponse("/settings?jellyfin_test=missing", status_code=303)

    client = JellyfinClient(
        base_url=account.base_url,
        api_key=decrypt_token(account.api_key_encrypted),
    )
    if client.verify():
        account.last_verified_at = func.now()
        db.commit()
        return RedirectResponse("/settings?jellyfin_test=ok", status_code=303)
    return RedirectResponse("/settings?jellyfin_test=fail", status_code=303)


@router.post("/settings/jellyfin/sync")
def sync_jellyfin_now(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Run the Jellyfin playlist sync for this user on demand.

    The same work the scheduled job does — resolve item ids for downloaded
    files and reconcile each category's playlist — but triggered from the
    settings page so a user isn't waiting on the next interval. Needs the user
    GUID: without it item ids can't be scoped and playlists can't be created.
    """
    account = db.execute(select(JellyfinAccount).where(JellyfinAccount.user_id == user.id)).scalar_one_or_none()
    if account is None:
        return RedirectResponse("/settings?jellyfin_sync=missing", status_code=303)
    if not account.jellyfin_user_id:
        return RedirectResponse("/settings?jellyfin_sync=no_guid", status_code=303)

    from ..services.jellyfin_sync import sync_user

    client = JellyfinClient(
        base_url=account.base_url,
        api_key=decrypt_token(account.api_key_encrypted),
    )
    try:
        sync_user(db, user.id, account.jellyfin_user_id, client)
    except Exception:
        logger.exception("Manual Jellyfin sync failed for user %s", user.id)
        db.rollback()
        return RedirectResponse("/settings?jellyfin_sync=fail", status_code=303)
    return RedirectResponse("/settings?jellyfin_sync=ok", status_code=303)


def _audiobookshelf_state(account: AudiobookshelfAccount | None) -> tuple[list | None, set[str] | None]:
    """The podcast libraries Audiobookshelf offers this account, and the feed
    URLs already in its chosen library. ``None`` for what it couldn't answer,
    so the page still renders (with every "Add" button) when it's down."""
    if account is None:
        return None, None
    client = audiobookshelf_client(account, timeout=5.0)
    try:
        libraries = client.libraries()
    except AudiobookshelfError:
        logger.warning("Couldn't list Audiobookshelf libraries for the settings page", exc_info=True)
        return None, None
    try:
        folder = client.podcast_folder(account.library_id)
        feeds = set(client.podcasts(folder.library_id).values())
    except AudiobookshelfError:
        feeds = None
    return libraries, feeds


def _audiobookshelf_account(db: Session, user: User) -> AudiobookshelfAccount | None:
    return db.execute(
        select(AudiobookshelfAccount).where(AudiobookshelfAccount.user_id == user.id)
    ).scalar_one_or_none()


@router.post("/settings/audiobookshelf")
async def update_audiobookshelf(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Save the user's Audiobookshelf connection. Like the Jellyfin key, the
    token is write-only: blank on an existing account keeps the stored one."""
    form = await request.form()
    base_url = (form_text(form, "base_url") or "").strip()
    token = (form_text(form, "token") or "").strip()
    library_id = (form_text(form, "library_id") or "").strip() or None

    if not base_url:
        raise HTTPException(status_code=400, detail="Audiobookshelf URL is required")

    account = _audiobookshelf_account(db, user)
    if account is None:
        if not token:
            raise HTTPException(status_code=400, detail="An API token is required")
        db.add(
            AudiobookshelfAccount(
                user_id=user.id, base_url=base_url, token_encrypted=encrypt_token(token), library_id=library_id
            )
        )
    else:
        if account.base_url != base_url or token:
            account.last_verified_at = None
        if account.base_url != base_url:
            account.library_id = None  # another server's library ids mean nothing
        elif "library_id" in form:
            account.library_id = library_id
        account.base_url = base_url
        if token:
            account.token_encrypted = encrypt_token(token)
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/audiobookshelf/delete")
def delete_audiobookshelf(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Disconnect Audiobookshelf: stop syncing and forget what was agreed.
    Progress on both sides is left as it is."""
    account = _audiobookshelf_account(db, user)
    if account is not None:
        db.delete(account)
    db.execute(delete(AudiobookshelfProgress).where(AudiobookshelfProgress.user_id == user.id))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/audiobookshelf/test")
def test_audiobookshelf(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    account = _audiobookshelf_account(db, user)
    if account is None:
        return RedirectResponse("/settings?audiobookshelf_test=missing", status_code=303)
    if audiobookshelf_client(account).verify():
        account.last_verified_at = func.now()
        db.commit()
        return RedirectResponse("/settings?audiobookshelf_test=ok", status_code=303)
    return RedirectResponse("/settings?audiobookshelf_test=fail", status_code=303)


@router.post("/settings/audiobookshelf/sync")
def sync_audiobookshelf_now(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Sync listening progress now rather than at the next interval."""
    if _audiobookshelf_account(db, user) is None:
        return RedirectResponse("/settings?audiobookshelf_sync=missing", status_code=303)
    try:
        sync_audiobookshelf_one(db, user.id)
    except Exception:
        logger.exception("Manual Audiobookshelf sync failed for user %s", user.id)
        db.rollback()
        return RedirectResponse("/settings?audiobookshelf_sync=fail", status_code=303)
    return RedirectResponse("/settings?audiobookshelf_sync=ok", status_code=303)


@router.post("/settings/audiobookshelf/add-feed")
async def add_audiobookshelf_feed(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Add one of the user's podcast feeds (``slug``: a category's; blank: all
    channels') to Audiobookshelf as a podcast."""
    form = await request.form()
    slug = (form_text(form, "slug") or "").strip() or None
    account = _audiobookshelf_account(db, user)
    if account is None:
        return RedirectResponse("/settings?audiobookshelf_add=missing", status_code=303)
    try:
        # In a worker thread, not on the event loop: Audiobookshelf answers the
        # episode check only after fetching the feed back from this app, which
        # a blocked loop can't serve, so it would time out (30 s) with nothing.
        outcome = await run_in_threadpool(add_feed, db, user, audiobookshelf_client(account), slug, account.library_id)
    except AudiobookshelfError as exc:
        logger.exception("Adding a feed to Audiobookshelf failed for user %s", user.id)
        # Audiobookshelf lets only admins add podcasts.
        outcome = "not_admin" if exc.status == 403 else "fail"
        return RedirectResponse(f"/settings?audiobookshelf_add={outcome}", status_code=303)
    return RedirectResponse(f"/settings?audiobookshelf_add={outcome}", status_code=303)


@router.post("/settings/freshrss")
async def update_freshrss(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Save the user's FreshRSS connection.

    Like the Jellyfin key, the API password is write-only: blank on an existing
    account keeps the stored one. Creating a new account requires it.
    """
    form = await request.form()
    base_url = (form_text(form, "base_url") or "").strip()
    username = (form_text(form, "username") or "").strip()
    api_password = form_text(form, "api_password") or ""

    if not base_url or not username:
        raise HTTPException(status_code=400, detail="FreshRSS URL and username are required")

    account = db.execute(select(FreshRssAccount).where(FreshRssAccount.user_id == user.id)).scalar_one_or_none()

    if account is None:
        if not api_password:
            raise HTTPException(status_code=400, detail="An API password is required")
        db.add(
            FreshRssAccount(
                user_id=user.id,
                base_url=base_url,
                username=username,
                api_password_encrypted=encrypt_token(api_password),
            )
        )
    else:
        if (account.base_url, account.username) != (base_url, username) or api_password:
            account.last_verified_at = None
        account.base_url = base_url
        account.username = username
        if api_password:
            account.api_password_encrypted = encrypt_token(api_password)

    db.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/freshrss/delete")
def delete_freshrss(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Disconnect FreshRSS: stop syncing and forget the item map. Watched state
    here and read state there are both left as they are."""
    account = db.execute(select(FreshRssAccount).where(FreshRssAccount.user_id == user.id)).scalar_one_or_none()
    if account is not None:
        db.delete(account)
    db.execute(delete(FreshRssItem).where(FreshRssItem.user_id == user.id))
    db.commit()
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/freshrss/test")
def test_freshrss(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Verify stored FreshRSS credentials against the live instance."""
    account = db.execute(select(FreshRssAccount).where(FreshRssAccount.user_id == user.id)).scalar_one_or_none()
    if account is None:
        return RedirectResponse("/settings?freshrss_test=missing", status_code=303)

    if client_for(account).verify():
        account.last_verified_at = func.now()
        db.commit()
        return RedirectResponse("/settings?freshrss_test=ok", status_code=303)
    return RedirectResponse("/settings?freshrss_test=fail", status_code=303)


@router.post("/settings/freshrss/sync")
def sync_freshrss_now(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Run the watched/read sync for this user now, rather than on the next
    interval — handy right after connecting, to see the first sync land."""
    if db.execute(select(FreshRssAccount.id).where(FreshRssAccount.user_id == user.id)).scalar_one_or_none() is None:
        return RedirectResponse("/settings?freshrss_sync=missing", status_code=303)
    try:
        sync_one(db, user.id)
    except Exception:
        logger.exception("Manual FreshRSS sync failed for user %s", user.id)
        db.rollback()
        return RedirectResponse("/settings?freshrss_sync=fail", status_code=303)
    return RedirectResponse("/settings?freshrss_sync=ok", status_code=303)


@router.get("/settings/downloads/table")
def downloads_table(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """htmx partial: a filtered, paginated page of the download history table."""
    ctx = _table_context(db, user, request.query_params)
    return templates.TemplateResponse(request, "partials/downloads_table.html", ctx)


def _retry_response(request: Request, db: Session, user: User, form: FormData, *, dl: str, dl_n: int):
    """Refresh the table + summary in place for htmx; redirect otherwise.

    Retry and dismiss buttons send the current filters and page (via
    hx-include), so the table re-renders on the same page the user was looking
    at, and the summary (which drives the stat tiles and the 'retry all' /
    'dismiss all' counts) and the nav's failure badge are swapped out-of-band
    so they stay in sync.
    """
    if request.headers.get("HX-Request"):
        ctx = _table_context(db, user, form)
        ctx["download_counts"] = downloads_service.status_counts(db, user.id)
        ctx["recoverable"] = downloads_service.recoverable_count(db, user.id)
        ctx["stats"] = shell_stats(user, db)
        ctx["active_nav"] = "downloads"
        return templates.TemplateResponse(request, "partials/downloads_refresh.html", ctx)
    return RedirectResponse(f"/settings?tab=downloads&dl={dl}&dl_n={dl_n}", status_code=303)


@router.post("/settings/downloads/{video_id}/retry")
async def retry_download(
    video_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Requeue a single failed/skipped download for this user."""
    ok = downloads_service.retry_one(db, user.id, video_id)
    form = await request.form()
    return _retry_response(
        request,
        db,
        user,
        form,
        dl="retried" if ok else "notfound",
        dl_n=1 if ok else 0,
    )


@router.post("/settings/downloads/retry-all")
async def retry_all_downloads(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Requeue every recoverable (failed / unavailable) download for this user."""
    n = downloads_service.retry_all_recoverable(db, user.id)
    form = await request.form()
    return _retry_response(request, db, user, form, dl="retried" if n else "none", dl_n=n)


@router.post("/settings/downloads/{video_id}/dismiss")
async def dismiss_download(
    video_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Dismiss a single failed download so it stops counting as a failure."""
    ok = downloads_service.dismiss_one(db, user.id, video_id)
    form = await request.form()
    return _retry_response(
        request,
        db,
        user,
        form,
        dl="dismissed" if ok else "notdismissed",
        dl_n=1 if ok else 0,
    )


@router.post("/settings/downloads/dismiss-all")
async def dismiss_all_downloads(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Dismiss every failed download for this user."""
    n = downloads_service.dismiss_all_failed(db, user.id)
    form = await request.form()
    return _retry_response(request, db, user, form, dl="dismissed" if n else "nofailed", dl_n=n)


@router.post("/settings/opml-token/rotate")
def rotate_opml_token(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    token_row = db.execute(select(OpmlToken).where(OpmlToken.user_id == user.id)).scalar_one_or_none()

    new_token = secrets.token_urlsafe(32)

    if token_row is None:
        db.add(OpmlToken(user_id=user.id, token=new_token))
    else:
        token_row.token = new_token

    db.commit()
    return RedirectResponse("/settings", status_code=303)
