"""A channel's recent uploads from the YouTube Data API, shaped like its RSS feed.

Fallback for when YouTube's RSS endpoint (``/feeds/videos.xml``) refuses this
server, which it sometimes does for every channel for hours at a time while the
rest of YouTube (and the Data API) keeps working.

A channel's uploads are the public playlist ``UU<id>``, so an API key is enough;
no linked account, and so nothing that expires. Each call costs 1 unit of the
default 10,000/day quota (a followed playlist, paged through in full, 1 per 50
items), which is why the poller limits how often it falls back per channel.

The result mimics the RSS feed closely enough that everything downstream (the
poller's entry parsing, the feed cache, the proxy's filtering) treats it the
same. Entry ``<id>``\\ s match the real feed's, so a reader doesn't see duplicates
when a channel switches between the two.
"""

from __future__ import annotations

from datetime import datetime
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

import httpx

from youtube_subs_opml import playlists
from youtube_subs_opml.opml import FEED_URL

_PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
# What the RSS feed carries.
_MAX_RESULTS = 15
FEED_SIZE = _MAX_RESULTS
# Paging through a followed playlist: the API's largest page, and a cap so a
# huge playlist can't eat the quota (1 unit a page; 20 pages is 1,000 videos).
_PLAYLIST_PAGE_SIZE = 50
_MAX_PLAYLIST_PAGES = 20

_ATOM = "http://www.w3.org/2005/Atom"
_YT = "http://www.youtube.com/xml/schemas/2015"
_MEDIA = "http://search.yahoo.com/mrss/"

ET.register_namespace("", _ATOM)
ET.register_namespace("yt", _YT)
ET.register_namespace("media", _MEDIA)


def uploads_url(channel_id: str) -> str:
    """The playlistItems request for a channel's most recent uploads."""
    params = {
        "part": "snippet,contentDetails",
        "playlistId": "UU" + channel_id.removeprefix("UC"),
        "maxResults": _MAX_RESULTS,
    }
    return f"{_PLAYLIST_ITEMS_URL}?{urlencode(params)}"


def fetch_uploads_feed(channel_id: str, client: httpx.Client, api_key: str, *, title: str = "") -> bytes:
    """Fetch a channel's recent uploads and render them as its RSS feed would be.

    The key goes in a header rather than the query string so it stays out of
    traced URLs. Raises ``httpx.HTTPError`` on failure (quota exhausted, bad key,
    unknown channel) for the caller to log.
    """
    resp = client.get(uploads_url(channel_id), headers={"X-Goog-Api-Key": api_key})
    resp.raise_for_status()
    return build_feed(channel_id, resp.json().get("items", []), title=title)


def playlist_url(playlist_id: str, page_token: str | None = None) -> str:
    """The playlistItems request for one page of a followed playlist."""
    params = {"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": _PLAYLIST_PAGE_SIZE}
    if page_token:
        params["pageToken"] = page_token
    return f"{_PLAYLIST_ITEMS_URL}?{urlencode(params)}"


def fetch_playlist_feed(playlist_id: str, client: httpx.Client, api_key: str, *, title: str = "") -> bytes:
    """A followed playlist's ``FEED_SIZE`` newest items, rendered as the
    playlist's own RSS feed would be.

    Unlike a channel's uploads, a playlist is in whatever order its owner keeps
    it, and a series usually adds each episode at the end. Both its RSS feed and
    the API's first page are its first items, so a playlist past ``FEED_SIZE``
    would never show a new episode. This pages through the whole playlist (1
    quota unit per 50 items, up to ``_MAX_PLAYLIST_PAGES``) and keeps the ones
    added to it most recently. Raises ``httpx.HTTPError`` like
    ``fetch_uploads_feed``.
    """
    items: list[dict] = []
    token: str | None = None
    for _ in range(_MAX_PLAYLIST_PAGES):
        resp = client.get(playlist_url(playlist_id, token), headers={"X-Goog-Api-Key": api_key})
        resp.raise_for_status()
        data = resp.json()
        items.extend(data.get("items", []))
        token = data.get("nextPageToken")
        if not token:
            break
    return build_playlist_feed(playlist_id, newest_items(items), title=title)


def newest_items(items: list[dict], count: int = FEED_SIZE) -> list[dict]:
    """The ``count`` playlist items added most recently, newest first, as a
    channel's feed lists them. Added time is ``snippet.publishedAt``; ties
    (a batch added at once) go by the video's own publish time."""

    def key(item: dict) -> tuple[str, str]:
        snippet = item.get("snippet", {})
        added = snippet.get("publishedAt") or ""
        published = item.get("contentDetails", {}).get("videoPublishedAt") or ""
        return (_iso(added) if added else "", _iso(published) if published else "")

    live = [i for i in items if "videoOwnerChannelId" in i.get("snippet", {})]
    return sorted(live, key=key, reverse=True)[:count]


def fetch_uploads_page(
    channel_id: str,
    client: httpx.Client,
    api_key: str,
    page_token: str | None = None,
    *,
    page_size: int = 50,
    playlist: str = "UU",
) -> tuple[list[dict], str | None]:
    """One page of a channel's uploads, newest first, and the token for the
    next (None at the end). For the history backfill, which pages back through
    a whole channel. Raises ``httpx.HTTPError`` like ``fetch_uploads_feed``.

    ``playlist`` picks which of the channel's upload playlists: ``UU`` is
    everything; ``UUSH`` is just its Shorts. The latter isn't documented, but
    is served like any other playlist.
    """
    params: dict[str, str | int] = {
        "part": "snippet,contentDetails",
        "playlistId": playlist + channel_id.removeprefix("UC"),
        "maxResults": page_size,
    }
    if page_token:
        params["pageToken"] = page_token
    resp = client.get(_PLAYLIST_ITEMS_URL, params=params, headers={"X-Goog-Api-Key": api_key})
    resp.raise_for_status()
    data = resp.json()
    return data.get("items", []), data.get("nextPageToken")


def error_reason(resp: httpx.Response) -> str:
    """Google's machine-readable reason for a failed call (e.g.
    ``API_KEY_HTTP_REFERRER_BLOCKED``, ``quotaExceeded``), which the status
    code alone doesn't tell apart. Empty if the body isn't Google's error JSON."""
    try:
        error = resp.json()["error"]
    except (ValueError, KeyError, TypeError):
        return ""
    for detail in error.get("details", []):
        if detail.get("reason"):
            return detail["reason"]
    for item in error.get("errors", []):
        if item.get("reason"):
            return item["reason"]
    return error.get("status", "")


def _iso(value: str) -> str:
    """The API's ``...Z`` timestamps in the feed's ``+00:00`` form."""
    return datetime.fromisoformat(value).isoformat()


def _sub(parent: ET.Element, ns: str, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, f"{{{ns}}}{tag}", attrs)
    if text is not None:
        el.text = text
    return el


def build_feed(channel_id: str, items: list[dict], *, title: str = "") -> bytes:
    """Render playlistItems results as an Atom feed in YouTube's RSS layout."""
    channel_url = f"https://www.youtube.com/channel/{channel_id}"
    title = next(
        (i["snippet"]["channelTitle"] for i in items if i.get("snippet", {}).get("channelTitle")),
        title,
    )

    feed = ET.Element(f"{{{_ATOM}}}feed")
    _sub(feed, _ATOM, "link", rel="self", href=FEED_URL.format(channel_id=channel_id))
    # The real feed drops the UC prefix here (but not in entries).
    _sub(feed, _ATOM, "id", f"yt:channel:{channel_id.removeprefix('UC')}")
    _sub(feed, _YT, "channelId", channel_id.removeprefix("UC"))
    _sub(feed, _ATOM, "title", title)
    _sub(feed, _ATOM, "link", rel="alternate", href=channel_url)
    author = _sub(feed, _ATOM, "author")
    _sub(author, _ATOM, "name", title)
    _sub(author, _ATOM, "uri", channel_url)

    for item in items:
        _add_entry(feed, item, channel_id, title)

    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def build_playlist_feed(playlist_id: str, items: list[dict], *, title: str = "") -> bytes:
    """``build_feed`` for a playlist. As in its real feed, each entry names
    the channel that uploaded the video, which needn't own the playlist."""
    feed = ET.Element(f"{{{_ATOM}}}feed")
    _sub(feed, _ATOM, "link", rel="self", href=playlists.feed_url(playlist_id))
    _sub(feed, _ATOM, "id", f"yt:playlist:{playlist_id}")
    _sub(feed, _YT, "playlistId", playlist_id)
    _sub(feed, _ATOM, "title", title)
    _sub(feed, _ATOM, "link", rel="alternate", href=playlists.page_url(playlist_id))

    for item in items:
        snippet = item.get("snippet", {})
        _add_entry(feed, item, snippet.get("videoOwnerChannelId", ""), snippet.get("videoOwnerChannelTitle", ""))

    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def _add_entry(feed: ET.Element, item: dict, channel_id: str, author_name: str) -> None:
    """One playlistItems result as a feed ``<entry>``, uploaded by ``channel_id``."""
    snippet = item.get("snippet", {})
    video_id = snippet.get("resourceId", {}).get("videoId")
    # Private and deleted videos can linger in the playlist without an owner.
    if not video_id or "videoOwnerChannelId" not in snippet:
        return
    published = _iso(item.get("contentDetails", {}).get("videoPublishedAt") or snippet["publishedAt"])
    video_title = snippet.get("title", "")
    channel_url = f"https://www.youtube.com/channel/{channel_id}"

    entry = _sub(feed, _ATOM, "entry")
    _sub(entry, _ATOM, "id", f"yt:video:{video_id}")
    _sub(entry, _YT, "videoId", video_id)
    _sub(entry, _YT, "channelId", channel_id)
    _sub(entry, _ATOM, "title", video_title)
    _sub(entry, _ATOM, "link", rel="alternate", href=f"https://www.youtube.com/watch?v={video_id}")
    author = _sub(entry, _ATOM, "author")
    _sub(author, _ATOM, "name", author_name)
    _sub(author, _ATOM, "uri", channel_url)
    _sub(entry, _ATOM, "published", published)
    _sub(entry, _ATOM, "updated", published)
    group = _sub(entry, _MEDIA, "group")
    _sub(group, _MEDIA, "title", video_title)
    _sub(
        group,
        _MEDIA,
        "content",
        url=f"https://www.youtube.com/v/{video_id}?version=3",
        type="application/x-shockwave-flash",
        width="640",
        height="390",
    )
    _sub(
        group,
        _MEDIA,
        "thumbnail",
        url=f"https://i1.ytimg.com/vi/{video_id}/hqdefault.jpg",
        width="480",
        height="360",
    )
    _sub(group, _MEDIA, "description", snippet.get("description", ""))
