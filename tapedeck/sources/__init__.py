"""Index every source into DATA/manifest.json.

Sources are managed in the app (DATA/sources.json; seeded from SOURCES in .env the first time):
YouTube channel/playlist URLs, `spotify:me`, `spotify:liked`, Spotify playlist URLs, and uploaded
Spotify data-export zips / CSV files (`upload:<file>`). Tracks that aren't on YouTube natively are
matched to a YouTube upload (sources.resolve). A source that fails keeps its previous snapshot, so a
bad run never empties the library.
"""
from __future__ import annotations

import re
import shutil
import time
from datetime import datetime, timezone

from ..core import (DATA, DROP_DIR, IMPORTS, MANIFEST, alert, clear_alert, load_sources, log, progress,
                    read_json, save_sources, write_json)
from . import resolve, spotify, youtube

MODES = ("auto", "folder", "index_only")


def kind_of(title: str, pid: str, mode: str, cfg: dict, overrides: dict) -> str | None:
    """'themed' = own folder, downloaded; 'unthemed' = index only (already heard); None = skip."""
    o = overrides.get(pid)
    if o == "skip":
        return None
    if o in ("folder", "index_only"):
        return "themed" if o == "folder" else "unthemed"
    if mode in ("folder", "index_only"):
        return "themed" if mode == "folder" else "unthemed"
    for pat in cfg.get("source", {}).get("index_only_patterns", []):
        if re.search(pat, title, re.I):
            return "unthemed"
    return "themed"


def adopt_drop_folder() -> None:
    """Files dropped in the optional ./import folder become uploaded sources (idempotent)."""
    if not DROP_DIR.is_dir():
        return
    d = load_sources()
    have = {s["url"] for s in d["sources"]}
    for f in sorted(DROP_DIR.iterdir()):
        if f.suffix.lower() not in (".zip", ".csv", ".json") or f"upload:{f.name}" in have:
            continue
        IMPORTS.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, IMPORTS / f.name)
        d["sources"].append({"id": f"s{int(time.time() * 1000)}", "url": f"upload:{f.name}",
                             "mode": "auto", "added": time.time()})
        log(f"[index] added {f.name} from the import folder")
    save_sources(d)


def read_source(src: dict, cfg: dict) -> list[tuple[str, str, object]]:
    """[(playlist_id, title, fetch)]: fetch is a callable -> (tracks, gone) for YouTube, or a list
    of artist/title tracks for Spotify/CSV."""
    url = src["url"]
    if url.startswith("upload:"):
        f = IMPORTS / url[7:]
        if not f.exists():
            raise FileNotFoundError(f"uploaded file {f.name} is missing")
        if f.suffix.lower() == ".csv":
            return spotify.read_csv(f)
        return spotify.read_export(f)
    if youtube.is_youtube(url):
        return [(pid, title, lambda pid=pid: youtube.tracks(pid, cfg))
                for pid, title in youtube.playlists(url, cfg)]
    if spotify.is_spotify(url):
        return spotify.api_playlists(url)
    raise ValueError("not a YouTube, Spotify or upload source")


def cmd_index(cfg: dict):
    adopt_drop_folder()
    d = load_sources(cfg)
    skip = set(cfg.get("source", {}).get("skip_playlists", []))
    old = read_json(MANIFEST, {}).get("playlists", {})
    entries, failed_sources = [], set()
    for src in d["sources"]:
        key = f"source:{src['id']}"
        try:
            for pid, title, fetch in read_source(src, cfg):
                entries.append((pid, title, fetch, src))
            clear_alert(key)
            if src["url"].startswith("spotify:") or "spotify.com" in src["url"]:
                clear_alert("spotify")
        except spotify.SpotifyAuthError as ex:
            failed_sources.add(src["id"])
            alert("spotify", f"Spotify: {ex}")
            log(f"[index] Spotify: {ex}")
        except Exception as ex:
            failed_sources.add(src["id"])
            alert(key, f"Couldn't read {src['url']}: {str(ex)[:160]}")
            log(f"[index] {src['url']}: {ex}")
    known = {s["id"] for s in d["sources"]}
    budget = [cfg.get("resolve", {}).get("max_per_run", 400)]
    out, unresolved, bot = {}, {}, False
    for i, (pid, title, fetch, src) in enumerate(entries, 1):
        progress("index", i - 1, len(entries), current=title)
        kind = kind_of(title or pid, pid, src.get("mode", "auto"), cfg, d["playlists"])
        if kind is None or pid in skip or title in skip:
            continue
        try:
            if callable(fetch):
                tracks, gone = fetch()
            else:                       # Spotify / CSV: match each track to a YouTube upload
                if not bot:
                    try:
                        resolve.resolve(fetch, cfg, budget)
                    except resolve.BotCheck:
                        bot = True
                        log("[index] YouTube bot check while matching; the rest waits for the next run")
                tracks = [{"id": t["id"],
                           "title": t.get("yt_title") or f"{t.get('artist')} - {t.get('title')}",
                           "channel": t.get("channel"), "duration": t.get("duration"),
                           "src": {k: t.get(k) for k in ("artist", "title", "album", "isrc", "year",
                                                          "duration", "spotify") if t.get(k)}}
                          for t in fetch if t.get("id")]
                missing = [f"{t.get('artist')} - {t.get('title')}" for t in fetch if not t.get("id")]
                gone = len(missing)
                if missing:
                    unresolved[pid] = missing[:500]
        except Exception as ex:          # keep the previous snapshot if a fetch fails
            log(f"[index] {title!r}: fetch failed ({ex}); keeping previous contents")
            if pid in old:
                out[pid] = old[pid]
            continue
        seen, uniq = set(), []
        for t in tracks:                # a playlist can list the same upload twice
            if t["id"] not in seen:
                seen.add(t["id"])
                uniq.append(t)
        out[pid] = {"title": title or pid, "kind": kind, "tracks": uniq, "unavailable": gone,
                    "source": src["id"], "url": src["url"] if not callable(fetch) else
                    f"https://www.youtube.com/playlist?list={pid}"}
        log(f"[index] {i}/{len(entries)} {title!r}: {len(uniq)} tracks"
            + (f" ({gone} unavailable/unmatched)" if gone else "")
            + ("" if kind == "themed" else "  [index only]"))
    for pid, p in old.items():          # a source that failed this time keeps its playlists
        if pid not in out and p.get("source") in failed_sources:
            out[pid] = p
    out = {pid: p for pid, p in out.items() if p.get("source") in known or "source" not in p}
    write_json(MANIFEST, {"updated": datetime.now(timezone.utc).isoformat(), "playlists": out,
                          "unresolved": unresolved})
    n = sum(map(len, unresolved.values()))
    if n:
        alert("unresolved", f"{n} Spotify/CSV tracks not matched on YouTube yet"
              + (" (bot check: continuing next run)" if bot else ""), level="info")
    else:
        clear_alert("unresolved")
    uniq_all = {t["id"] for p in out.values() for t in p["tracks"]}
    log(f"[index] {len(out)} playlists, {len(uniq_all)} unique tracks")
    progress("index", len(entries), len(entries), finished=True)
    (DATA / "manifest.partial.json").unlink(missing_ok=True)
