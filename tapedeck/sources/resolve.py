"""Find the YouTube upload for a track known only by artist / title / length (Spotify, CSV).

Every answer is cached in DATA/resolve.json (misses are retried after resolve.retry_days), so
re-running is cheap and a run cut short by a YouTube bot check simply continues next time.
"""
from __future__ import annotations

import random
import re
import time
import unicodedata

from ..core import BOT_ERRORS, DATA, log, read_json, write_json, ydl_base_opts

CACHE = DATA / "resolve.json"
_BAD = re.compile(r"\b(live|cover|remix|karaoke|instrumental|8d|slowed|sped ?up|reverb|nightcore|"
                  r"reaction|tutorial|lesson|lyrics? video|1 hour|10 hours)\b", re.I)


class BotCheck(Exception):
    pass


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def key_of(t: dict) -> str:
    if t.get("isrc"):
        return "isrc:" + t["isrc"].upper()
    if t.get("spotify"):
        return "sp:" + t["spotify"]
    return "at:" + _norm(f"{t.get('artist')}|{t.get('title')}")


def score(t: dict, e: dict, tol: int) -> float:
    """How well a YouTube search result matches the track (higher is better; <2 = reject)."""
    title, chan = _norm(e.get("title") or ""), _norm(e.get("channel") or e.get("uploader") or "")
    want_t = _norm(re.sub(r"\s*[\(\[].*?[\)\]]|\s+-\s+.*$", "", t.get("title") or ""))
    want_a = _norm((t.get("artist") or "").split(",")[0])
    s = 0.0
    words = [w for w in want_t.split() if len(w) > 1] or want_t.split()
    if words:
        s += 2.0 * sum(w in title for w in words) / len(words)
    if want_a and (want_a in title or want_a in chan):
        s += 1.5
    if chan.endswith(" topic"):
        s += 1.5                       # auto-generated "Provided to YouTube": the release itself
    if t.get("duration") and e.get("duration"):
        d = abs(e["duration"] - t["duration"])
        if d > max(3 * tol, 20):
            s -= 2.0          # likely another version; only an otherwise exact match survives this
        else:
            s += 2.0 * max(0.0, 1 - d / (2 * tol))
    bad = set(_BAD.findall(e.get("title") or "")) - set(_BAD.findall(t.get("title") or ""))
    s -= 2.0 * len(bad)
    return s


def resolve(tracks: list[dict], cfg: dict, budget: list[int]) -> None:
    """Fill t['id'] (YouTube video id) in place where a good match is found or cached."""
    import yt_dlp
    r = cfg.get("resolve", {})
    tol, n, retry = r.get("duration_tolerance", 5), r.get("search_results", 5), r.get("retry_days", 14)
    cache = read_json(CACHE, {})
    todo = []
    for t in tracks:
        c = cache.get(key_of(t))
        if c and (c.get("yt") or time.time() - c.get("checked", 0) < retry * 86400):
            t["id"] = c.get("yt")
            if c.get("yt"):
                t["yt_title"], t["channel"] = c.get("title"), c.get("channel")
        else:
            todo.append(t)
    if not todo:
        return
    opts = ydl_base_opts(cfg) | {"extract_flat": True, "skip_download": True}
    done = 0
    with yt_dlp.YoutubeDL(opts) as ydl:
        for t in todo:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            q = f"{(t.get('artist') or '').split(',')[0]} - {t.get('title')}"
            try:
                res = ydl.extract_info(f"ytsearch{n}:{q}", download=False) or {}
            except Exception as ex:
                if BOT_ERRORS.search(str(ex)):
                    write_json(CACHE, cache)
                    raise BotCheck(str(ex)) from None
                log(f"[resolve] {q!r}: {str(ex)[:120]}")
                continue
            best, best_s = None, 2.0
            for e in list(res.get("entries") or []):
                if e and e.get("id"):
                    sc = score(t, e, tol)
                    if sc > best_s:
                        best, best_s = e, sc
            cache[key_of(t)] = {"yt": best and best["id"], "checked": time.time(),
                                "score": round(best_s, 2) if best else None, "query": q,
                                "title": best and best.get("title"),
                                "channel": best and (best.get("channel") or best.get("uploader"))}
            if best:
                t["id"], t["yt_title"], t["channel"] = best["id"], best.get("title"), best.get("channel")
            done += 1
            if done % 20 == 0:
                write_json(CACHE, cache)
            time.sleep(random.uniform(1.5, 3.5))   # stay well clear of YouTube's bot checks
    write_json(CACHE, cache)
