from __future__ import annotations

import base64
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Stable, deterministic local secrets so encryption survives restarts locally.
# Never used in production — only filled in when LOCAL_MODE is set.
_LOCAL_SESSION_SECRET = "local-insecure-session-secret-do-not-use-in-prod"
_LOCAL_FERNET_KEY = base64.urlsafe_b64encode(b"local-fernet-key-not-secure-0000").decode()
_LOCAL_DATABASE_URL = "sqlite:///./local.db"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # When true, bypass Keycloak auth and fill in ephemeral defaults for the
    # secrets/database below so the app runs locally with no external services.
    local_mode: bool = Field(False)
    local_user_email: str = Field("local@example.com")

    database_url: str = Field("")
    base_url: str = Field("http://localhost:8000")
    session_secret: str = Field("")
    fernet_key: str = Field("")

    oidc_issuer: str = Field("")
    oidc_client_id: str = Field("")
    oidc_client_secret: str = Field("")

    youtube_client_id: str = Field("")
    youtube_client_secret: str = Field("")

    # --- Video archive ------------------------------------------------------
    # Root of the Jellyfin-visible media tree. Must be the same path inside the
    # downloader container and (via the same bind mount) inside Jellyfin.
    media_root: str = Field("/media/youtube")
    # Refuse to download unless media_root is a real mount, so a forgotten
    # volume doesn't silently fill the container's ephemeral layer. Set True for
    # local development, where the store is just a folder (see local-mode
    # defaults below).
    allow_unmounted_media: bool = Field(False)
    # How often the poller re-reads channel RSS. YouTube's feed only carries
    # the ~15 most recent entries, so this bounds what can be captured for
    # prolific channels — 6 hours would silently lose videos.
    poll_interval_minutes: int = Field(20)
    # Politeness for the poller's per-channel fetches. Polling every subscribed
    # channel back-to-back looks like a burst and YouTube soft-throttles the IP
    # (intermittent 404/429/500). A small delay between channels plus a couple of
    # backoff retries keeps a sweep under the radar. Base delay also seeds the
    # retry backoff. Set to 0 to disable spacing (e.g. in tests). Retries are
    # turned off while YouTube is failing most requests (see poller._RetryBreaker).
    poll_channel_delay_seconds: float = Field(2.0)
    poll_max_retries: int = Field(2)
    # YouTube Data API key (no OAuth) for when a channel's RSS feed fails: the
    # poller reads the channel's uploads playlist instead. YouTube's RSS endpoint
    # sometimes 404s every request from this server for hours. Empty disables it.
    youtube_api_key: str = Field("")
    # Minimum gap between API fallbacks for one channel. Each costs 1 unit of the
    # 10,000/day quota. Chosen when an RSS outage made every channel burn its
    # retries and a sweep took ~35 minutes; retries now turn off during an
    # outage, so sweeps keep to the 20-minute interval and a channel falls back
    # on every other one. At 60, channels went ~90 minutes between refreshes.
    youtube_api_fallback_interval_minutes: int = Field(30)
    # Minimum gap between Data API reads of a followed playlist whose RSS feed is
    # full. That feed is the playlist's first 15 items, not its newest, so a
    # series that adds episodes at the end needs the API to see them. Each read
    # pages through the whole playlist: 1 unit per 50 videos.
    youtube_playlist_api_interval_minutes: int = Field(60)
    # Quota units a day the history backfill may spend fetching channels' older
    # uploads (beyond the ~15 on their feed) for search: 1 unit per 50 videos,
    # so the default covers ~100,000 videos a day and leaves most of the
    # 10,000/day quota for the fallback above. Needs youtube_api_key; 0 disables.
    youtube_backfill_daily_units: int = Field(2000)
    # Quota units a day spent looking up the length of videos the downloader
    # hasn't probed (the RSS feed doesn't carry it): 1 unit per 50 videos, so new
    # uploads cost a unit or two a day and the default drains a large backlog
    # (backfilled history included) at ~25,000 videos a day. Needs
    # youtube_api_key; 0 disables.
    youtube_duration_daily_units: int = Field(500)
    # Keep this at 1. Concurrent downloads from one IP are the fastest route to
    # "Sign in to confirm you're not a bot".
    download_concurrency: int = Field(1)
    ytdlp_format: str = Field("bestvideo[height<=1080]+bestaudio/best[height<=1080]")
    # Politeness knobs passed through to yt-dlp.
    ytdlp_sleep_interval: int = Field(5)
    ytdlp_max_retries: int = Field(3)
    # Pause between consecutive downloads so a large queue (e.g. a bulk retry of
    # failed items) doesn't fire back-to-back metadata probes at YouTube. The
    # worker sleeps this many seconds plus up to the same again as jitter after
    # each processed download — negligible next to a real download's runtime, but
    # it smooths the burst when many items fail/skip quickly. 0 disables it.
    download_delay_seconds: float = Field(5.0)
    # How often to resolve Jellyfin item ids and reconcile playlists. HTTP-only,
    # runs in the web process. A no-op for users without a Jellyfin account.
    jellyfin_sync_interval_minutes: int = Field(30)
    # How often to reconcile Watch-tab watched state with FreshRSS read state.
    # Watched changes made here are pushed within seconds regardless; this is
    # how quickly reads in FreshRSS show up here. A no-op for users without a
    # FreshRSS account.
    freshrss_sync_interval_minutes: int = Field(5)
    # How often to reconcile listening progress with Audiobookshelf. A no-op for
    # users without an Audiobookshelf account.
    audiobookshelf_sync_interval_minutes: int = Field(2)
    # --- Podcast feeds ------------------------------------------------------
    # RSS <language> for generated podcast feeds.
    podcast_language: str = Field("en")
    # Optional channel-level artwork. Apple requires a square image ≥1400px over
    # HTTPS for *directory submission*; "Add a Show by URL" is lenient, so this
    # is optional. When unset, no <itunes:image> is emitted. Point it at a
    # public URL you control (e.g. a static asset served by this app).
    podcast_cover_url: str = Field("")

    @model_validator(mode="after")
    def _apply_mode_defaults(self) -> Settings:
        if self.local_mode:
            self.database_url = self.database_url or _LOCAL_DATABASE_URL
            self.session_secret = self.session_secret or _LOCAL_SESSION_SECRET
            self.fernet_key = self.fernet_key or _LOCAL_FERNET_KEY
            # Local media is a plain folder, not a mount.
            self.allow_unmounted_media = True
            return self

        missing = [name for name in ("database_url", "session_secret", "fernet_key") if not getattr(self, name)]
        if missing:
            raise ValueError(
                f"Missing required settings: {', '.join(missing)}. Set them, or enable LOCAL_MODE for local defaults."
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
