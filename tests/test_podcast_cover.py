"""Show art for podcast feeds: which channels' avatars, and how they're laid out."""

from __future__ import annotations

import io

from PIL import Image

from youtube_subs_opml.web.services import podcast_cover as pc


def _items(*channels: str, art: bool = True) -> list[dict]:
    return [{"channel_id": c, "channel_art": f"https://yt3/{c}.jpg" if art else None} for c in channels]


def test_picks_the_channels_with_the_most_episodes():
    items = _items("a", "b", "b", "c", "c", "c", "d", "d", "e", "e")
    # a has the fewest; the rest are sorted so ranking swaps don't redraw.
    assert pc.cover_avatars(items) == [f"https://yt3/{c}.jpg" for c in "bcde"]


def test_reshuffled_ranking_keeps_the_same_cover():
    before = pc.cover_avatars(_items("a", "a", "b", "c"))
    after = pc.cover_avatars(_items("a", "b", "b", "c", "c", "c"))
    assert before == after
    assert pc.cover_version(before) == pc.cover_version(after)


def test_channels_without_avatars_are_left_out():
    assert pc.cover_avatars(_items("a", "b", art=False)) == []
    assert pc.cover_avatars(_items("a") + _items("b", art=False)) == ["https://yt3/a.jpg"]


def test_compose_tiles_each_avatar():
    colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
    for n in range(1, 5):
        img = Image.open(io.BytesIO(pc.compose([Image.new("RGB", (100, 100), c) for c in colors[:n]])))
        assert img.size == (pc.SIZE, pc.SIZE)
        q = pc.SIZE // 4
        # The top-left tile is the first avatar, whatever the count.
        assert _near(img.getpixel((q, q)), colors[0])
        if n == 4:
            assert _near(img.getpixel((3 * q, 3 * q)), colors[3])


def test_render_skips_avatars_that_fail_and_doesnt_cache_a_partial(monkeypatch):
    pc._cache.clear()
    calls = []

    def fetch(url):
        calls.append(url)
        return None if "bad" in url else Image.new("RGB", (10, 10))

    monkeypatch.setattr(pc, "_fetch", fetch)
    assert pc.render_cover(["https://bad", "https://good"]) is not None
    assert pc.render_cover(["https://bad", "https://good"]) is not None
    assert len(calls) == 4  # not cached, so a later try can get both
    assert pc.render_cover(["https://bad"]) is None


def _near(a, b, tol=12):
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))
