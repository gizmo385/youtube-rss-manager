"""Show artwork for a podcast feed: a grid of its channels' avatars.

A category feed mixes several channels, so no one video's thumbnail stands for
it, and the newest one changes with every upload. The cover is instead the
avatars of the (up to four) channels with the most episodes in the feed, which
changes only when that line-up does. The chosen avatars are sorted, so two
channels trading places in the ranking doesn't redraw it, and the cover's URL
carries a hash of them, so a podcast app that caches by URL sees a new one.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
from collections import Counter, OrderedDict

import httpx
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

SIZE = 1400  # Apple's minimum for show art; square
MAX_TILES = 4
_TIMEOUT = 10.0
_CACHE_SIZE = 32

_cache: OrderedDict[tuple[str, ...], bytes] = OrderedDict()
_lock = threading.Lock()


def cover_avatars(items: list[dict]) -> list[str]:
    """The avatars to draw for a feed's ``items`` (from ``_podcast_items``):
    those of the channels with the most episodes, at most ``MAX_TILES``, in a
    stable order. Empty when no channel in the feed has an avatar yet."""
    counts: Counter[str] = Counter()
    avatar: dict[str, str] = {}
    for item in items:
        if item.get("channel_art"):
            counts[item["channel_id"]] += 1
            avatar[item["channel_id"]] = item["channel_art"]
    # Most episodes first; channel id breaks ties so the pick is deterministic.
    top = sorted(counts, key=lambda cid: (-counts[cid], cid))[:MAX_TILES]
    return sorted(avatar[cid] for cid in top)


def cover_version(avatars: list[str]) -> str:
    return hashlib.sha256("\n".join(avatars).encode()).hexdigest()[:12]


def _boxes(n: int) -> list[tuple[int, int, int, int]]:
    """Where each of ``n`` tiles goes, as (left, top, width, height)."""
    h = SIZE // 2
    if n == 1:
        return [(0, 0, SIZE, SIZE)]
    if n == 2:
        return [(0, 0, h, SIZE), (h, 0, h, SIZE)]
    if n == 3:
        return [(0, 0, h, SIZE), (h, 0, h, h), (h, h, h, h)]
    return [(0, 0, h, h), (h, 0, h, h), (0, h, h, h), (h, h, h, h)]


def _fetch(url: str) -> Image.Image | None:
    try:
        resp = httpx.get(url, timeout=_TIMEOUT, follow_redirects=True)
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content))
        img.load()
        return img.convert("RGB")
    except (httpx.HTTPError, OSError):  # a missing or unreadable avatar just leaves its tile out
        logger.warning("could not fetch channel avatar %s for a podcast cover", url, exc_info=True)
        return None


def compose(images: list[Image.Image]) -> bytes:
    """Lay ``images`` out on a square canvas and encode it as a JPEG."""
    canvas = Image.new("RGB", (SIZE, SIZE), (24, 24, 24))
    for img, (left, top, w, h) in zip(images, _boxes(len(images)), strict=False):
        canvas.paste(ImageOps.fit(img, (w, h), Image.Resampling.LANCZOS), (left, top))
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=88)
    return out.getvalue()


def render_cover(avatars: list[str]) -> bytes | None:
    """The cover for these avatars (from ``cover_avatars``), or None when none
    of them could be fetched. Kept in memory, since the same few are asked
    for again by every podcast app that refreshes the feed."""
    key = tuple(avatars)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    images = [img for img in map(_fetch, avatars) if img is not None]
    if not images:
        return None
    data = compose(images)
    # Only keep it when every tile made it, so a passing failure isn't kept.
    if len(images) == len(avatars):
        with _lock:
            _cache[key] = data
            while len(_cache) > _CACHE_SIZE:
                _cache.popitem(last=False)
    return data
