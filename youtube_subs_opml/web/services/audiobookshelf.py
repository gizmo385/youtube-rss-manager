"""Audiobookshelf API client (transcribed from the patch for review)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT = 30.0

AUTO_DOWNLOAD_SCHEDULE = "0 * * * *"


class AudiobookshelfError(RuntimeError):
    pass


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


@dataclass
class AudiobookshelfClient:
    base_url: str
    token: str = field(repr=False)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self.base_url.strip().rstrip('/')}{path}"
        try:
            resp = httpx.request(
                method,
                url,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=_TIMEOUT,
                **kwargs,
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise AudiobookshelfError(f"{method} {path} failed: {exc}") from exc
        return resp

    def me(self) -> dict:
        return self._request("GET", "/api/me").json()

    def verify(self) -> bool:
        try:
            self.me()
            return True
        except AudiobookshelfError:
            return False

    def is_admin(self) -> bool:
        return self.me().get("type") in ("admin", "root")

    def podcast_folder(self) -> Folder:
        libraries = self._request("GET", "/api/libraries").json().get("libraries", [])
        for lib in libraries:
            if lib.get("mediaType") == "podcast" and lib.get("folders"):
                folder = lib["folders"][0]
                return Folder(library_id=lib["id"], folder_id=folder["id"], path=folder["fullPath"])
        raise AudiobookshelfError("no podcast library found: create one in Audiobookshelf first")

    def podcasts(self, library_id: str) -> dict[str, str]:
        data = self._request("GET", f"/api/libraries/{library_id}/items", params={"limit": 0}).json()
        return {
            r["id"]: (r.get("media", {}).get("metadata", {}).get("feedUrl") or "")
            for r in data.get("results", [])
        }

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

    def create_podcast(self, folder: Folder, *, title: str, feed_url: str, author: str, description: str) -> str:
        path = f"{folder.path.rstrip('/')}/{_safe_dirname(title)}"
        body = {
            "libraryId": folder.library_id,
            "folderId": folder.folder_id,
            "path": path,
            "media": {
                "metadata": {"title": title, "author": author, "description": description, "feedUrl": feed_url},
                "autoDownloadEpisodes": True,
                "autoDownloadSchedule": AUTO_DOWNLOAD_SCHEDULE,
            },
        }
        item_id = self._request("POST", "/api/podcasts", json=body).json()["id"]
        try:
            self._request("GET", f"/api/podcasts/{item_id}/checknew", params={"limit": 25})
        except AudiobookshelfError:
            logger.warning("Audiobookshelf podcast %s added, but the first episode check failed", item_id, exc_info=True)
        return item_id


def _safe_dirname(title: str) -> str:
    cleaned = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in title).strip(" .")
    return cleaned or "podcast"
