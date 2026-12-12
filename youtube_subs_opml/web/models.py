from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    oidc_sub: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(255), server_default="")
    # What this user calls the app: shown in the header, page titles and the
    # installed app's name. Empty means the default (services/branding).
    app_name: Mapped[str] = mapped_column(String(40), server_default="", default="")
    include_shorts: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    include_live: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), default=True)
    # --- Archive preferences (root of the cascade; never NULL) ---------------
    download_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    # 0 means "keep everything". Non-zero prunes to the N most recent per
    # channel. NULL is reserved for "inherit" at the category/subscription
    # levels, so the user level uses 0 rather than NULL for unlimited.
    keep_last_n: Mapped[int] = mapped_column(Integer, server_default=text("15"), default=15)
    # The same window for podcast audio, which is ~12x cheaper per episode than
    # the video and so usually wants keeping for longer. NULL means "same as
    # keep_last_n" — the one place a user-level archive pref may be NULL,
    # because here NULL resolves against a sibling column rather than needing a
    # level above it to terminate the cascade.
    keep_last_n_audio: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 0 means "no limit". Videos longer than this are marked skipped rather
    # than downloaded, so six-hour streams don't eat the disk.
    max_duration_seconds: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    # 0 means "no floor" — the default, so nothing is filtered out by length.
    # Non-zero skips anything shorter, for keeping clips and quick updates out
    # of an archive (or a podcast feed) meant for longer-form content.
    min_duration_seconds: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    generate_podcast: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    # 'youtube' | 'when_ready' | 'hold' — see services/prefs.LinkTarget.
    link_target: Mapped[str] = mapped_column(String(16), server_default="youtube", default="youtube")
    # --- Playback preferences ------------------------------------------------
    # When playing a video in the app marks it watched: 'open' (as soon as it
    # starts) | 'finish' (once most of it has played) — see services/watch.
    mark_watched_at: Mapped[str] = mapped_column(String(8), server_default="open", default="open")
    # SponsorBlock in the in-page player: 'off' | 'show' | 'skip' — see
    # services/sponsorblock.
    sponsorblock: Mapped[str] = mapped_column(String(8), server_default="off", default="off")
    # Which segment kinds count, comma-separated (services/sponsorblock.CATEGORIES).
    # User level only: it's a matter of taste, not of the channel.
    sponsorblock_categories: Mapped[str] = mapped_column(
        String(255), server_default="sponsor,selfpromo,interaction", default="sponsor,selfpromo,interaction"
    )
    # SponsorBlock in podcast feeds: 'off' | 'remove', and which kinds it
    # cuts — separate from the player's, so a segment can be marked in the
    # video and cut from the episode.
    podcast_sponsorblock: Mapped[str] = mapped_column(String(8), server_default="off", default="off")
    podcast_sponsorblock_categories: Mapped[str] = mapped_column(
        String(255), server_default="sponsor,selfpromo,interaction", default="sponsor,selfpromo,interaction"
    )
    # --- Appearance ------------------------------------------------------------
    # Colour theme key, or 'auto' to follow the device — see services/themes.
    theme: Mapped[str] = mapped_column(String(16), server_default="ember", default="ember")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    youtube_accounts: Mapped[list[YoutubeAccount]] = relationship(back_populates="user", cascade="all, delete-orphan")
    categories: Mapped[list[Category]] = relationship(back_populates="user", cascade="all, delete-orphan")


class YoutubeAccount(Base):
    __tablename__ = "youtube_accounts"
    __table_args__ = (UniqueConstraint("user_id", "channel_id", name="uq_user_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[str] = mapped_column(String(64))
    channel_title: Mapped[str] = mapped_column(String(255), server_default="")
    refresh_token_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="youtube_accounts")


class Channel(Base):
    __tablename__ = "channels"

    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 'youtube' | 'nebula' | 'youtube_playlist'. Nebula channels (ids
    # ``nebula:{slug}``) are feed-only: no account sync, no Shorts/live
    # filtering and no archive — see youtube_subs_opml.nebula. YouTube
    # playlists (ids ``PL…``) are followed and archived like channels — see
    # youtube_subs_opml.playlists.
    platform: Mapped[str] = mapped_column(String(16), server_default="youtube", default="youtube")
    title: Mapped[str] = mapped_column(String(255), server_default="")
    description: Mapped[str] = mapped_column(Text, server_default="")
    # Channel avatar and banner URLs (for a playlist, its cover and no banner),
    # used as Jellyfin series/season posters and backdrops. NULL until the
    # downloader probes the channel (see downloader.worker.backfill_channel_art);
    # YouTube's RSS feed doesn't carry them, so they're fetched separately and
    # cached here.
    thumbnail_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    banner_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Native array on Postgres; JSON on SQLite (for local/dev use).
    youtube_topics: Mapped[list[str] | None] = mapped_column(ARRAY(String).with_variant(JSON, "sqlite"), nullable=True)
    # History backfill (services/history): where it's got to in the channel's
    # uploads playlist, and when it reached the end. Both NULL until it starts.
    backfill_page_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    backfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Then the same through its Shorts playlist, to classify what it found.
    shorts_page_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    shorts_backfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Subscription(Base):
    __tablename__ = "subscriptions"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        primary_key=True,
    )
    account_id: Mapped[int | None] = mapped_column(ForeignKey("youtube_accounts.id", ondelete="CASCADE"), nullable=True)
    ignored: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    include_shorts: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    include_live: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # NULL == inherit from category, then user.
    download_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    keep_last_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # NULL == inherit; falls back to this level's keep_last_n before the level
    # above is consulted (see services/archive._audio_keep).
    keep_last_n_audio: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generate_podcast: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    link_target: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sponsorblock: Mapped[str | None] = mapped_column(String(8), nullable=True)
    podcast_sponsorblock: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # Which SponsorBlock segment kinds count for this channel, in the player
    # and in podcasts, comma-separated like the user's. NULL == the user's
    # choice; '' == none (see services/sponsorblock.channel_categories).
    sponsorblock_categories: Mapped[str | None] = mapped_column(String(255), nullable=True)
    podcast_sponsorblock_categories: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("user_id", "slug", name="uq_user_slug"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(255))
    include_shorts: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    include_live: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # NULL == inherit from user.
    download_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    keep_last_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # NULL == inherit; falls back to this level's keep_last_n before the level
    # above is consulted (see services/archive._audio_keep).
    keep_last_n_audio: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    generate_podcast: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    link_target: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sponsorblock: Mapped[str | None] = mapped_column(String(8), nullable=True)
    podcast_sponsorblock: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="categories")


class ChannelCategory(Base):
    __tablename__ = "channel_categories"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "channel_id"],
            ["subscriptions.user_id", "subscriptions.channel_id"],
            ondelete="CASCADE",
            name="fk_channel_categories_subscription",
        ),
    )

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="CASCADE"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VideoShort(Base):
    """Permanent cache of whether a video id is a YouTube Short.

    A video's Short-ness never changes, so rows are written once and never
    expire. Shorts the poller sees linked as ``/shorts/`` on a feed are
    recorded straight away; the rest of the recent uploads of channels that
    hide Shorts are probed after each poll (``services.shorts.classify_recent``),
    and the feed proxy probes whatever it finds still missing.
    """

    __tablename__ = "video_shorts"

    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    is_short: Mapped[bool] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class VideoLiveStatus(Base):
    """Cache of a video's live/premiere status: 'none' | 'upcoming' | 'live'.

    Only partly immutable: 'none' (a regular upload or an aired stream/premiere)
    is terminal and cached permanently, while 'upcoming'/'live' are transient
    and re-probed after a short TTL (see services.live).
    """

    __tablename__ = "video_live_status"

    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Video(Base):
    """A video seen on a channel's RSS feed.

    Populated by the scheduled poller (services.poller), *not* by the feed
    proxy — the proxy only runs when an RSS reader polls it, which would make
    the archive depend on the reader's schedule and on which OPML feeds happen
    to be subscribed.

    Note that YouTube's channel feed only returns the ~15 most recent entries,
    so the poll interval bounds what can be captured for prolific channels.
    Older uploads come from the history backfill (services.history) instead,
    flagged ``backfilled``.
    """

    __tablename__ = "videos"

    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        index=True,
    )
    title: Mapped[str] = mapped_column(String(512), server_default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # The RSS feed doesn't carry duration: filled in from the Data API after
    # each poll (services.durations, when an API key is set), and overwritten
    # by the downloader's metadata probe. NULL means "not known yet".
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # From the feed's media:description (kept up to date while the video is
    # on it), the history backfill or the probe; surfaced as podcast episode
    # notes, and read for chapters. NULL means "not seen yet"; an empty string
    # means the video genuinely has none.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The chapters yt-dlp found when the downloader probed it, as
    # ``[{"start": s, "end": s, "title": t}, ...]``: YouTube's own, including
    # the auto-generated ones a description can't give us. NULL means "not
    # probed"; the player then parses them out of the description (see
    # services.chapters).
    chapters: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    # When the probe last read ``chapters``. A video probed straight after
    # upload often has none yet (YouTube adds its auto-generated ones later),
    # so the downloader looks again a few hours on (see
    # downloader.worker.recheck_chapters). NULL means not known.
    chapters_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Found other than on its channel's feed — by the history backfill, or on a
    # followed playlist's feed, which can turn up a channel's old uploads: there
    # for search and channel pages, but never archived (see services.archive).
    # The poller clears it if the video turns up on the channel's feed after all.
    backfilled: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlaylistVideo(Base):
    """A video seen on a followed playlist's feed.

    A playlist's videos belong to the channels that uploaded them
    (``Video.channel_id``), so membership is recorded here instead: a video can
    be in several playlists, and in a followed channel too. Rows are only ever
    added: the feed shows only part of the playlist, so a video dropping off it
    doesn't mean it left the playlist.
    """

    __tablename__ = "playlist_videos"

    playlist_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        primary_key=True,
    )
    video_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Download(Base):
    """Download state for a video. One row per video, globally.

    Deliberately *not* per-user: the file on disk is shared. Per-user intent is
    resolved at enqueue/prune time by unioning across every user who subscribes
    to the channel (see services/retention.py), so the most permissive
    retention wins and nobody's videos vanish because a housemate set
    keep_last_n lower.

    Status flow:
        pending -> probing -> downloading -> complete
                     |            |
                     v            v
                  skipped       failed -> (retry) pending
    """

    __tablename__ = "downloads"

    video_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("videos.video_id", ondelete="CASCADE"),
        primary_key=True,
    )
    status: Mapped[str] = mapped_column(String(16), server_default="pending", default="pending", index=True)
    # Why a row is terminal-but-not-complete: 'too_long' | 'unavailable' |
    # 'members_only' | 'no_subscribers' — kept so we don't re-probe forever.
    skip_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    # Retry backoff: the worker ignores pending rows until this passes.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    file_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Separate audio extraction for podcast feeds. NULL if not requested.
    audio_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    audio_size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # NB: the Jellyfin item id is *not* here — the same file is hardlinked into
    # each subscriber's own library, so it has a distinct item id per user. That
    # mapping lives on DownloadLink.

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AudioCut(Base):
    """A copy of a video's podcast audio with SponsorBlock segments cut out.

    The extracted audio is shared by everyone with the channel as a podcast,
    so it's never cut itself. Instead there's a copy per distinct choice of
    segment kinds among the subscribers who want them removed — in practice
    one or two per episode — and each subscriber's feed serves the one
    matching their choice (see services/sponsorblock.podcast_cut).

    Segments keep being submitted after a video goes up, so the downloader
    re-checks recent episodes for a while and re-cuts when they've changed
    (see downloader/sponsor_cuts). No foreign key: a row outliving its
    download is how that pass finds a file to delete.
    """

    __tablename__ = "audio_cuts"

    video_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # The kinds cut, comma-separated in services/sponsorblock.CATEGORIES order.
    categories: Mapped[str] = mapped_column(String(255), primary_key=True)
    # What was cut, as "start-end" ranges; '' when there was nothing to cut
    # (so the original is served), NULL when cutting failed.
    segments: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The cut copy; NULL when there's nothing to serve but the original.
    path: Mapped[str | None] = mapped_column(Text, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DownloadLink(Base):
    """A per-user hardlink of a completed download into that user's library.

    Files are downloaded once to a canonical path (``Download.file_path``) that
    no Jellyfin library scans, then hardlinked into a subtree per subscribing
    user. Each user points their own Jellyfin library at their subtree, giving
    true per-user visibility and independent watched state without duplicating a
    byte on disk — the inode is shared, and its data is freed only when the last
    link is removed.

    A row here means "this user should have this video visible in their
    library". The worker reconciles the actual hardlinks against these rows.
    """

    __tablename__ = "download_links"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    video_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("downloads.video_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    # The .mkv hardlink path in the user's subtree. NULL until the worker has
    # actually created the link.
    link_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # This user's Jellyfin item id, set after their library is scanned (Phase 3).
    # Distinct from any other user's id for the same underlying file.
    jellyfin_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class JellyfinAccount(Base):
    """Per-user Jellyfin credentials.

    Jellyfin has no OAuth authorization-code flow, and this deployment
    authenticates users through Keycloak via the SSO plugin, so most users have
    no local password to exchange for a token. That leaves an API key generated
    in the Jellyfin dashboard and pasted here. The key is encrypted with the
    same Fernet key used for YouTube refresh tokens.

    ``jellyfin_user_id`` is the GUID of the Jellyfin user that playlists should
    be created for — an admin API key can act on behalf of a user, but it has
    to be told which one.
    """

    __tablename__ = "jellyfin_accounts"
    __table_args__ = (UniqueConstraint("user_id", name="uq_jellyfin_account_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    base_url: Mapped[str] = mapped_column(String(512))
    api_key_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    jellyfin_user_id: Mapped[str] = mapped_column(String(64), server_default="")
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AudiobookshelfAccount(Base):
    """Per-user Audiobookshelf connection: its address and an API token
    (encrypted like the Jellyfin key), used to add podcast feeds there and to
    sync listening progress with the Watch tab."""

    __tablename__ = "audiobookshelf_accounts"
    __table_args__ = (UniqueConstraint("user_id", name="uq_audiobookshelf_account_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    base_url: Mapped[str] = mapped_column(String(512))
    token_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    # The podcast library feeds go in and are synced from; None is the first
    # one the token's user can open. One per person when several people use it.
    library_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AudiobookshelfProgress(Base):
    """What the Watch tab and Audiobookshelf last agreed a video's progress was
    (``services.audiobookshelf_sync``), so the next sync can tell which side has
    moved since. ``position_seconds`` is NULL when neither had a resume point;
    ``finished`` is Audiobookshelf's finished flag."""

    __tablename__ = "audiobookshelf_progress"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    video_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    position_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    finished: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)


class CategoryPlaylist(Base):
    """Maps a category to the Jellyfin playlist mirroring it.

    Files live once on disk under a single path; categories are expressed as
    playlists rather than directories. That sidesteps the many-to-many problem
    (a channel in both Aviation and Engineering needs no hardlinks) and keeps
    per-user views separate.
    """

    __tablename__ = "category_playlists"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="CASCADE"), primary_key=True)
    playlist_id: Mapped[str] = mapped_column(String(64))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChannelFeedCache(Base):
    """Last good raw Atom XML for a channel's YouTube RSS feed.

    The feed proxy serves readers from this cache rather than fetching YouTube on
    every request: an RSS reader polls every feed URL at once, and proxying each
    to YouTube synchronously turned that into a burst the IP got throttled for.
    The scheduled poller — which already fetches these feeds on a spread-out,
    backed-off cadence — writes the raw XML here, and the proxy reads it. One row
    per channel; the upstream feed is per-channel and user-independent (filtering
    happens after), so it's shared across all subscribers.
    """

    __tablename__ = "channel_feed_cache"

    channel_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("channels.channel_id", ondelete="CASCADE"),
        primary_key=True,
    )
    xml: Mapped[bytes] = mapped_column(LargeBinary)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WatchedVideo(Base):
    """A video the user has marked watched on the Watch tab.

    Keyed by a free-form ``video_key`` rather than a foreign key to ``videos``:
    YouTube videos use their video id, but Nebula videos never land in
    ``videos`` (they're read straight from the cached feed), so they're keyed
    ``nebula:{video slug}``. A row's presence is the whole state — unmarking
    deletes it.
    """

    __tablename__ = "watched_videos"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    video_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    watched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WatchProgress(Base):
    """Where the user left off in a video played in the in-page player, so the
    next play resumes there and the Watch tab can offer it under "Continue
    watching".

    Keyed like ``WatchedVideo``. Only in-progress videos have a row: saving a
    position too near the start or the end deletes it (see
    ``services.watch.save_progress``). Independent of watched state — playing a
    video marks it watched straight away, long before it's finished.
    """

    __tablename__ = "watch_progress"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    video_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    position_seconds: Mapped[int] = mapped_column(Integer)
    # As the player reported it; NULL when it didn't know yet.
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WatchProgressEnd(Base):
    """How and when a video's resume point last went away: played to the end
    (``finished``), or moved back to the start. Kept so a sync can tell the two
    apart, since both leave no ``WatchProgress`` row (see
    ``services.watch.save_progress``). Saving a new resume point deletes it.
    """

    __tablename__ = "watch_progress_ends"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    video_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    finished: Mapped[bool] = mapped_column(Boolean)
    ended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FreshRssAccount(Base):
    """Per-user FreshRSS credentials, for syncing watched state with read state.

    FreshRSS's Google Reader API authenticates with the username plus an *API
    password* the user sets in FreshRSS (Profile → API management) — separate
    from their login, which here goes through Keycloak. The API password is
    encrypted with the same Fernet key as the other stored credentials.
    """

    __tablename__ = "freshrss_accounts"
    __table_args__ = (UniqueConstraint("user_id", name="uq_freshrss_account_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    base_url: Mapped[str] = mapped_column(String(512))
    username: Mapped[str] = mapped_column(String(255))
    api_password_encrypted: Mapped[bytes] = mapped_column(LargeBinary)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FreshRssItem(Base):
    """A FreshRSS item seen by the read-state sync, and what it maps to.

    FreshRSS's API doesn't expose an item's feed guid, only its link, so mapping
    an item to a ``video_key`` takes a contents fetch; recording it here means
    each item is fetched once. Items that aren't one of this app's videos are
    recorded too (``video_key`` null) so they aren't fetched again either.

    ``synced_read`` is the state both sides agreed on at the last sync (null
    until the first one). Comparing each side against it is how the sync tells
    which side changed. ``item_id`` is FreshRSS's id: the crawl time in
    microseconds, which is also what old rows are pruned by.
    """

    __tablename__ = "freshrss_items"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    video_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    synced_read: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class OpmlToken(Base):
    __tablename__ = "opml_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
