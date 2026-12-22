"""Audiobookshelf API client: add podcast feeds, read and write listening progress.

Auth is an API token from Audiobookshelf (a user's token, or an API key from
Settings → API Keys), sent as ``Authorization: Bearer <token>`` and encrypted
at rest like the other integrations' secrets. Adding a podcast needs an admin.

Endpoint shapes checked against the Audiobookshelf server source (December 2026):

- ``GET /api/me`` is the token's user, with ``mediaProgress`` (``libraryItemId``,
  ``episodeId``, ``currentTime``, ``duration``, ``isFinished``, ``lastUpdate`` in
  epoch milliseconds).
- ``PATCH /api/me/progress/{libraryItemId}/{episodeId}`` takes ``currentTime``,
  ``duration``, ``progress`` and ``isFinished``.
- ``GET /api/libraries/{id}/items?limit=0`` lists every item, each with
  ``media.metadata.feedUrl``; ``GET /api/items/{id}?expanded=1`` adds the
  episodes, each with its ``enclosure.url``.
- ``POST /api/podcasts`` needs ``libraryId``, ``folderId``, a ``path`` inside that
  folder and ``media.metadata`` (title, feedUrl, ...). It sets the podcast's
  ``lastEpisodeCheck`` to now, and ``GET /api/podcasts/{id}/checknew`` only
  downloads episodes published after that, so a new podcast would get none of
  the feed's back catalog. ``PATCH /api/items/{id}/media`` with
  ``lastEpisodeCheck: 0`` moves it back first; ``maxNewEpisodesToDownload: 0``
  there lifts the default cap of 3 episodes per scheduled check.
- ``POST /api/items/{id}/cover`` with ``url`` downloads that image as the
  item's cover (needs upload permission). A podcast's cover is otherwise only
  what ``imageUrl`` was when it was added: a feed refresh doesn't change it, and
  it keeps no art per episode (item-level ``<itunes:image>`` is dropped).
- ``GET /api/libraries`` lists only the libraries the token's user can open, so
  each person picks among their own.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = 30.0

# Hourly, so new episodes arrive without anyone opening Audiobookshelf.
AUTO_DOWNLOAD_SCHEDULE = "0 * * * *"

# How much of a feed's back catalog Audiobookshelf downloads when it's added.
# It keeps its own copy of each episode's audio, so not all of it.
BACKFILL_EPISODES = 25


class AudiobookshelfError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # Audiobookshelf's HTTP status, when it answered


@dataclass(frozen=True)
class Progress:
    item_id: str
    episode_id: str
    current_time: float
    duration: float
    finished: bool
    last_update: float  # epoch seconds


@dataclass(frozen=True)
class Episode:
    id: str
    enclosure_url: str
    duration: float | None


@dataclass(frozen=True)
class Folder:
    library_id: str
    folder_id: str
    path: str


@dataclass(frozen=True)
class Library:
    id: str
    name: str


class AudiobookshelfApi(Protocol):
    """What the sync uses of ``AudiobookshelfClient``, so tests can stand in for it."""

    def podcast_folder(self, library_id: str | None = None) -> Folder: ...

    def podcasts(self, library_id: str) -> dict[str, str]: ...

    def episodes(self, item_id: str) -> list[Episode]: ...

    def progress(self) -> list[Progress]: ...

    def set_progress(
        self, item_id: str, episode_id: str, *, current_time: float, duration: float, finished: bool
    ) -> None: ...

    def create_podcast(
        self,
        folder: Folder,
        *,
        title: str,
        feed_url: str,
        author: str,
        description: str,
        dirname: str | None = None,
        image_url: str = "",
    ) -> str: ...

    def set_cover(self, item_id: str, image_url: str) -> None: ...


@dataclass
class AudiobookshelfClient:
    base_url: str
    token: str = field(repr=False)
    timeout: float = _TIMEOUT

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self.base_url.strip().rstrip('/')}{path}"
        try:
            resp = httpx.request(
                method,
                url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout,
                **kwargs,
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise AudiobookshelfError(f"{method} {path} failed: {exc}", exc.response.status_code) from exc
        except httpx.HTTPError as exc:
            raise AudiobookshelfError(f"{method} {path} failed: {exc}") from exc
        return resp

    def me(self) -> dict:
        return self._request("GET", "/api/me").json()

    def verify(self) -> bool:
        """Cheap credential check for the settings page."""
        try:
            self.me()
            return True
        except AudiobookshelfError:
            return False

    def is_admin(self) -> bool:
        return self.me().get("type") in ("admin", "root")

    def _podcast_libraries(self) -> list[dict]:
        libraries = self._request("GET", "/api/libraries").json().get("libraries", [])
        return [lib for lib in libraries if lib.get("mediaType") == "podcast" and lib.get("folders")]

    def libraries(self) -> list[Library]:
        """The podcast libraries the token's user can open."""
        return [Library(id=lib["id"], name=lib.get("name") or lib["id"]) for lib in self._podcast_libraries()]

    def podcast_folder(self, library_id: str | None = None) -> Folder:
        """The first folder of the chosen podcast library, or of the first one
        when none is chosen."""
        for lib in self._podcast_libraries():
            if library_id is None or lib["id"] == library_id:
                folder = lib["folders"][0]
                return Folder(library_id=lib["id"], folder_id=folder["id"], path=folder["fullPath"])
        if library_id is not None:
            raise AudiobookshelfError("the chosen podcast library is gone or not open to this token's user")
        raise AudiobookshelfError("no podcast library found: create one in Audiobookshelf first")

    def podcasts(self, library_id: str) -> dict[str, str]:
        """Map ``library item id -> feed URL`` for every podcast in the library."""
        data = self._request("GET", f"/api/libraries/{library_id}/items", params={"limit": 0}).json()
        return {r["id"]: (r.get("media", {}).get("metadata", {}).get("feedUrl") or "") for r in data.get("results", [])}

    def episodes(self, item_id: str) -> list[Episode]:
        data = self._request("GET", f"/api/items/{item_id}", params={"expanded": 1}).json()
        return [
            Episode(
                id=e["id"],
                enclosure_url=(e.get("enclosure") or {}).get("url") or "",
                duration=e.get("duration") or None,
            )
            for e in data.get("media", {}).get("episodes", [])
        ]

    def progress(self) -> list[Progress]:
        out = []
        for p in self.me().get("mediaProgress", []):
            if not p.get("episodeId"):
                continue  # a book
            out.append(
                Progress(
                    item_id=p["libraryItemId"],
                    episode_id=p["episodeId"],
                    current_time=float(p.get("currentTime") or 0),
                    duration=float(p.get("duration") or 0),
                    finished=bool(p.get("isFinished")),
                    last_update=float(p.get("lastUpdate") or 0) / 1000,
                )
            )
        return out

    def set_progress(
        self, item_id: str, episode_id: str, *, current_time: float, duration: float, finished: bool
    ) -> None:
        self._request(
            "PATCH",
            f"/api/me/progress/{item_id}/{episode_id}",
            json={
                "currentTime": current_time,
                "duration": duration,
                "progress": (current_time / duration) if duration else 0,
                "isFinished": finished,
            },
        )

    def set_cover(self, item_id: str, image_url: str) -> None:
        """Have Audiobookshelf download ``image_url`` as the item's cover."""
        self._request("POST", f"/api/items/{item_id}/cover", json={"url": image_url})

    def create_podcast(
        self,
        folder: Folder,
        *,
        title: str,
        feed_url: str,
        author: str,
        description: str,
        dirname: str | None = None,
        image_url: str = "",
    ) -> str:
        """Add a podcast that follows ``feed_url`` and fetches its episodes
        (hourly, and now: the newest ``BACKFILL_EPISODES`` of the feed's back
        catalog). It goes in ``dirname`` (default: the title) under the folder.
        Audiobookshelf takes the cover from ``image_url`` here, once, rather
        than from the feed. Returns the library item id."""
        path = f"{folder.path.rstrip('/')}/{_safe_dirname(dirname or title)}"
        body = {
            "libraryId": folder.library_id,
            "folderId": folder.folder_id,
            "path": path,
            "media": {
                "metadata": {
                    "title": title,
                    "author": author,
                    "description": description,
                    "feedUrl": feed_url,
                    **({"imageUrl": image_url} if image_url.startswith("http") else {}),
                },
                "autoDownloadEpisodes": True,
                "autoDownloadSchedule": AUTO_DOWNLOAD_SCHEDULE,
            },
        }
        item_id = self._request("POST", "/api/podcasts", json=body).json()["id"]
        try:
            # Count every episode as new (the podcast starts out checked "now",
            # so the check below would find none), and take every new one at
            # the hourly checks rather than 3.
            self._request(
                "PATCH", f"/api/items/{item_id}/media", json={"lastEpisodeCheck": 0, "maxNewEpisodesToDownload": 0}
            )
            # Fetch the newest of the feed now rather than at the next hour.
            self._request("GET", f"/api/podcasts/{item_id}/checknew", params={"limit": BACKFILL_EPISODES})
        except AudiobookshelfError:
            logger.warning(
                "Audiobookshelf podcast %s added, but the first episode check failed", item_id, exc_info=True
            )
        return item_id


def _safe_dirname(title: str) -> str:
    cleaned = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in title).strip(" .")
    return cleaned or "podcast"
