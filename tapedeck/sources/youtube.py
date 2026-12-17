"""YouTube sources: a channel's playlists, or single playlists (yt-dlp, or the Data API if a key is set)."""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request

from ..core import UNAVAILABLE_TITLES, load_env, log, ydl_base_opts

CHANNEL = re.compile(r"youtube\.com/(@[\w.-]+|channel/(UC[\w-]+)|c/[\w.-]+|user/[\w.-]+)")
PLAYLIST = re.compile(r"[?&]list=([\w-]+)")


def is_youtube(url: str) -> bool:
    return ("youtube.com" in url or "youtu.be" in url) and bool(CHANNEL.search(url) or PLAYLIST.search(url))


# ---------------------------------------------------------------- Data API (optional, faster)
def _api_get(endpoint: str, key: str, **params) -> dict:
    q = urllib.parse.urlencode(params | {"key": key})
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?{q}"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except Exception as ex:
            if attempt == 4:
                raise
            log(f"[index] YouTube API retry ({ex})")
            time.sleep(2 ** attempt)
    return {}


def _api_paged(endpoint: str, key: str, **params):
    token = None
    while True:
        extra = {"pageToken": token} if token else {}
        d = _api_get(endpoint, key, maxResults=50, **params, **extra)
        yield from d.get("items", [])
        token = d.get("nextPageToken")
        if not token:
            return


def _api_playlists(url: str, key: str) -> list[tuple[str, str]]:
    m = PLAYLIST.search(url)
    if m and "/playlist" in url:
        items = _api_get("playlists", key, part="snippet", id=m.group(1)).get("items") or []
        return [(m.group(1), items[0]["snippet"]["title"] if items else m.group(1))]
    m = CHANNEL.search(url)
    if m.group(2):
        cid = m.group(2)
    else:
        items = _api_get("channels", key, part="id", forHandle=m.group(1)).get("items")
        if not items:
            raise ValueError(f"channel {m.group(1)} not found")
        cid = items[0]["id"]
    return [(pl["id"], pl["snippet"]["title"])
            for pl in _api_paged("playlists", key, part="snippet", channelId=cid)]


def _api_tracks(pid: str, key: str) -> tuple[list, int]:
    tracks, gone = [], 0
    for it in _api_paged("playlistItems", key, part="snippet", playlistId=pid):
        sn = it["snippet"]
        vid = sn.get("resourceId", {}).get("videoId")
        if not vid:
            continue
        if sn.get("title", "").lower() in {"private video", "deleted video"} \
                and not sn.get("videoOwnerChannelTitle"):
            gone += 1
            continue
        tracks.append({"id": vid, "title": sn.get("title"),
                       "channel": sn.get("videoOwnerChannelTitle"), "duration": None})
    return tracks, gone


# ---------------------------------------------------------------- yt-dlp (no key needed)
def playlists(url: str, cfg: dict) -> list[tuple[str, str]]:
    """[(playlist_id, title)] for a channel's playlists page or a single playlist URL."""
    key = load_env().get("YOUTUBE_API_KEY")
    if key:
        return _api_playlists(url, key)
    import yt_dlp
    m = PLAYLIST.search(url)
    opts = ydl_base_opts(cfg) | {"extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        if m and "/playlist" in url:
            info = ydl.extract_info(f"https://www.youtube.com/playlist?list={m.group(1)}", download=False)
            return [(m.group(1), info.get("title") or m.group(1))]
        if not url.rstrip("/").endswith("/playlists"):
            url = url.rstrip("/") + "/playlists"
        info = ydl.extract_info(url, download=False)
        return [(e["id"], e.get("title") or e["id"]) for e in info.get("entries") or [] if e]


def tracks(pid: str, cfg: dict) -> tuple[list, int]:
    """(tracks, number of private/deleted entries) of one playlist."""
    key = load_env().get("YOUTUBE_API_KEY")
    if key:
        return _api_tracks(pid, key)
    import yt_dlp
    opts = ydl_base_opts(cfg) | {
        "extract_flat": "in_playlist",
        "sleep_interval_requests": cfg.get("download", {}).get("index_sleep_requests", 0)}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/playlist?list={pid}", download=False)
    out, gone = [], 0
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        if (e.get("title") or "").lower() in UNAVAILABLE_TITLES:
            gone += 1
            continue
        out.append({"id": e["id"], "title": e.get("title"),
                    "channel": e.get("channel") or e.get("uploader"), "duration": e.get("duration")})
    return out, gone
