"""tapedeck: download."""
from __future__ import annotations


import concurrent.futures as cf
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


from .core import (DATA, alert, clear_alert, AUDIO_EXTS, BOT_ERRORS, CACHE, FAILED, MANIFEST, MAX_ATTEMPTS, META, PERMANENT_ERRORS, log, progress, read_json, write_json, ydl_base_opts)
from . import tagging

# ------------------------------------------------------------------ download
def cached_file(vid: str) -> Path | None:
    for p in CACHE.glob(f"{glob_escape(vid)}.*"):
        if p.suffix in AUDIO_EXTS:
            return p
    return None


COOLDOWN = DATA / "cooldown.json"


def cooldown_left() -> int:
    return max(0, int(read_json(COOLDOWN, {}).get("until", 0) - time.time()))


def set_cooldown(until: float) -> None:
    write_json(COOLDOWN, {"until": until})
    alert("youtube", "YouTube bot check: downloads paused until "
          + time.strftime("%H:%M", time.localtime(until)), level="info")


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


def cmd_download(cfg: dict):
    import yt_dlp

    d = cfg.get("download", {})
    if cooldown_left() > 0:
        log(f"[download] YouTube cool-down for {cooldown_left() // 60} more min; skipping")
        return
    manifest = read_json(MANIFEST, None)
    if not manifest:
        log("[download] nothing indexed yet")
        return
    failed = read_json(FAILED, {})
    CACHE.mkdir(parents=True, exist_ok=True)
    META.mkdir(parents=True, exist_ok=True)

    wanted: dict[str, dict] = {}   # themed playlists first, so their folders fill first
    for p in sorted(manifest["playlists"].values(), key=lambda p: p["kind"] != "themed"):
        if p["kind"] != "themed" and not d.get("download_unthemed", False):
            continue  # unthemed playlists stay indexed but their own tracks aren't fetched
        for t in p["tracks"]:
            wanted.setdefault(t["id"], t)
    max_dur = d.get("max_duration_minutes")
    todo = []
    for vid, t in wanted.items():
        if cached_file(vid):
            continue
        fr = failed.get(vid)
        if fr and (fr.get("permanent") or fr.get("attempts", 0) >= MAX_ATTEMPTS):
            continue
        if max_dur and (t.get("duration") or 0) > max_dur * 60:
            continue
        todo.append(vid)
    log(f"[download] {len(wanted)} unique tracks, {len(todo)} to fetch")
    progress("download", 0, len(todo), ok=0, failed=0, current="")
    if not todo:
        progress("download", 0, 0, ok=0, failed=0, finished=True)
        return

    opts = ydl_base_opts(cfg) | {
        "format": d.get("format", "bestaudio/best"),
        "outtmpl": str(CACHE / "%(id)s.%(ext)s"),
        "writethumbnail": True,
        "sleep_interval": d.get("sleep_interval", 2),
        "max_sleep_interval": d.get("max_sleep_interval", 6),
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "best"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
            {"key": "EmbedThumbnail"},
        ],
    }
    lock = threading.Lock()
    done = [0, 0]
    # YouTube bot checks: pause everything, escalating, instead of burning attempts
    cool = {"until": 0.0, "streak": 0, "level": 0}
    base_cool = d.get("cooldown_minutes", 30) * 60

    stop = threading.Event()

    def wait_cooldown():
        while True:
            with lock:
                left = cool["until"] - time.time()
            if left <= 0:
                return
            if left > 300:       # a long pause: end this run, the worker retries after the cool-down
                set_cooldown(cool["until"])
                stop.set()
                return
            progress("download", done[0] + done[1], len(todo), ok=done[0], failed=done[1],
                     current=f"YouTube bot check: cooling down until "
                             f"{time.strftime('%H:%M', time.localtime(cool['until']))}")
            time.sleep(min(left, 30))

    def one(vid: str):
        wait_cooldown()
        if stop.is_set():
            return
        progress("download", done[0] + done[1], len(todo), ok=done[0], failed=done[1],
                 current=wanted[vid].get("title") or vid)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}")
            path = Path(info["requested_downloads"][0]["filepath"])
            m = tagging.parse_tags(info)
            if wanted[vid].get("src"):      # Spotify/CSV: we already know what the song is
                sv = wanted[vid]["src"]
                m.update({k: sv[k] for k in ("artist", "title", "album") if sv.get(k)})
                if sv.get("isrc"):
                    m["isrc"] = sv["isrc"]
                m["tags_source"] = "spotify"
            tagging.write_tags(path, m)
            write_json(META / f"{vid}.json", m)
            with lock:
                failed.pop(vid, None)
                done[0] += 1
                cool["streak"] = 0
                cool["level"] = 0
            log(f"[download] ok   {vid} {m['artist']} - {m['title']}")
        except Exception as ex:
            msg = re.sub(r"\x1b\[[0-9;]*m", "", str(ex))[:300]
            if BOT_ERRORS.search(msg):
                with lock:
                    cool["streak"] += 1
                    if cool["streak"] >= 3 and time.time() >= cool["until"]:
                        secs = min(base_cool * 2 ** cool["level"], 4 * 3600)
                        cool["until"] = time.time() + secs
                        cool["level"] += 1
                        cool["streak"] = 0
                        log(f"[download] YouTube bot check x3: pausing {secs // 60} min "
                            f"(until {time.strftime('%H:%M', time.localtime(cool['until']))})")
                    fr = failed.setdefault(vid, {"attempts": 0})
                    fr.update(error=msg, throttled=True, permanent=False,
                              title=wanted[vid].get("title"),
                              last=datetime.now(timezone.utc).isoformat())
                    done[1] += 1
                log(f"[download] BOT  {vid} (will retry; not counted as an attempt)")
                return
            with lock:
                fr = failed.setdefault(vid, {"attempts": 0})
                fr.update(attempts=fr["attempts"] + 1, error=msg,
                          permanent=bool(PERMANENT_ERRORS.search(msg)),
                          title=wanted[vid].get("title"),
                          last=datetime.now(timezone.utc).isoformat())
                done[1] += 1
            log(f"[download] FAIL {vid} {msg[:160]}")
        finally:
            with lock:
                if (done[0] + done[1]) % 25 == 0:
                    write_json(FAILED, failed)
                    log(f"[download] progress {done[0]+done[1]}/{len(todo)} "
                        f"({done[1]} failed)")

    try:
        with cf.ThreadPoolExecutor(max_workers=d.get("workers", 2)) as ex:
            list(ex.map(one, todo))
    finally:
        write_json(FAILED, failed)
        for p in CACHE.glob("*"):  # leftovers from interrupted runs
            if p.suffix in {".part", ".ytdl", ".jpg", ".webp", ".png"} or ".temp" in p.name:
                p.unlink(missing_ok=True)
    if not stop.is_set() and done[0]:
        clear_alert("youtube")
    log(f"[download] finished: {done[0]} ok, {done[1]} failed (see data/failed.json)")
    progress("download", len(todo), len(todo), ok=done[0], failed=done[1], finished=True)
