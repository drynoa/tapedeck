"""tapedeck: tagging."""
from __future__ import annotations


import concurrent.futures as cf
import json
import re
import subprocess
import threading
import time
import tomllib
import unicodedata
from datetime import datetime, timezone
from pathlib import Path


from .core import (DATA, META, ROOT, log, progress, read_json, write_json)
from . import download
from . import upgrade

# ------------------------------------------------------------------ metadata
NOISE = re.compile(
    r"\s*[\(\[\{][^\)\]\}]*\b(official|lyrics?|audio|video|hd|hq|4k|1080p|720p|"
    r"visuali[sz]er|explicit|clip|full song|mv|m/v)\b[^\)\]\}]*[\)\]\}]", re.I)
SPLIT = re.compile(r"\s+[-–—~|]\s+|\s*[–—]\s*")
CHANNEL_NOISE = re.compile(r"(\s*-\s*Topic|VEVO|\s*Official)$", re.I)


def parse_tags(info: dict) -> dict:
    title = info.get("title") or info["id"]
    channel = CHANNEL_NOISE.sub("", info.get("channel") or info.get("uploader") or "").strip()
    artist = None
    if info.get("track") and (info.get("artists") or info.get("artist")):
        artist = ", ".join(dict.fromkeys(info.get("artists") or [info["artist"]]))
        track = info["track"]
    else:
        clean = NOISE.sub("", title).strip()
        parts = SPLIT.split(clean, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            artist, track = parts[0].strip(), parts[1].strip()
        else:
            artist, track = channel or "Unknown Artist", clean
        track = track.strip(" \"'“”‘’")
    year = (info.get("release_year") or (info.get("release_date") or "")[:4]
            or (info.get("upload_date") or "")[:4] or None)
    return {"id": info["id"], "artist": artist, "title": track, "album": info.get("album"),
            "year": sane_year(year), "duration": info.get("duration"),
            "youtube_title": title, "channel": info.get("channel") or info.get("uploader"),
            "url": f"https://www.youtube.com/watch?v={info['id']}"}


def dedupe_artists(a: str) -> str:
    """'cutters, Brendan Stringer, Brendan Stringer' -> 'cutters, Brendan Stringer'"""
    parts = [x.strip() for x in (a or "").split(", ")]
    return ", ".join(dict.fromkeys(x for x in parts if x)) if len(parts) > 1 else a


def write_tags(path: Path, m: dict):
    if m.get("artist"):
        m["artist"] = dedupe_artists(m["artist"])
    import mutagen
    from mutagen.mp4 import MP4

    f = mutagen.File(path)
    if f is None:
        return
    if isinstance(f, MP4):
        f["\xa9nam"], f["\xa9ART"] = m["title"], m["artist"]
        if m["album"]:
            f["\xa9alb"] = m["album"]
        if m["year"]:
            f["\xa9day"] = m["year"]
        f["\xa9cmt"] = m["url"]
        if m.get("track"):
            f["trkn"] = [(int(m["track"]), 0)]
        if m.get("disc"):
            f["disk"] = [(int(m["disc"]), 0)]
    else:  # vorbis comments (opus/ogg/flac)
        f["title"], f["artist"] = m["title"], m["artist"]
        if m["album"]:
            f["album"] = m["album"]
        if m["year"]:
            f["date"] = m["year"]
        f["comment"] = m["url"]
        f["youtube_id"] = m["id"]
        if m.get("track"):
            f["tracknumber"] = str(m["track"])
        if m.get("disc"):
            f["discnumber"] = str(m["disc"])
    f.save()


# ----------------------------------------------------------------- tag/cover
COVERS = DATA / "covers"         # <id>.jpg square cover per track (embedded + for the web app)
OVERRIDES = ROOT / "overrides.toml"
MB_UA = "tapedeck/1.0 (self-hosted music library tool)"
_mb_last = [0.0]
_mb_lock = threading.Lock()
_rel_lock = threading.Lock()      # mb_releases.json read-modify-write


def _http(url: str, timeout: int = 30, binary: bool = False):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": MB_UA, "Accept": "application/json"})
    for attempt in range(7):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                return data if binary else json.loads(data)
        except urllib.error.HTTPError as ex:
            if ex.code == 404:
                return None
            if ex.code in (429, 500, 502, 503, 504) and attempt < 6:
                time.sleep(min(1.5 * (attempt + 1) ** 2, 120))   # MusicBrainz 503 = slow down
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 6:
                raise
            time.sleep(min(5 * 2 ** attempt, 120))


def _mb(path: str, **params):
    """MusicBrainz web service, max 1 request/second as their rules require."""
    import urllib.parse
    with _mb_lock:
        wait = 1.05 - (time.time() - _mb_last[0])
        if wait > 0:
            time.sleep(wait)
        _mb_last[0] = time.time()
    q = urllib.parse.urlencode(params | {"fmt": "json"})
    return _http(f"https://musicbrainz.org/ws/2/{path}?{q}")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(the|and|feat|ft|featuring)\b|&", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _similar(a: str, b: str) -> float:
    import difflib
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0 if min(len(a), len(b)) >= 4 else 0.8
    return difflib.SequenceMatcher(None, a, b).ratio()


def _lucene(s: str) -> str:
    return re.sub(r'([+\-!(){}\[\]^"~*?:\\/]|&&|\|\|)', r"\\\1", s)


def mb_match(m: dict) -> dict | None:
    """Best MusicBrainz recording for parsed artist/title (+duration), or None."""
    title = re.sub(r"\s*[\(\[][^\)\]]*(remaster|version|mono|stereo|mix|edit|live|"
                   r"single|demo|19\d\d|20\d\d)[^\)\]]*[\)\]]", "", m["title"], flags=re.I).strip()
    title = re.sub(r"\s+(feat\.?|ft\.?|featuring)\s.*$", "", title, flags=re.I) or m["title"]
    artist = re.split(r",|&| x | feat\.? | ft\.? ", m["artist"] or "", flags=re.I)[0].strip()
    if not artist or not title:
        return None
    res = {}
    if m.get("isrc"):        # Spotify gives the exact recording's ISRC
        res = _mb("recording", query=f"isrc:{_lucene(m['isrc'])}", limit=25) or {}
    if not res.get("recordings"):
        res = _mb("recording", query=f'recording:"{_lucene(title)}" AND artist:"{_lucene(artist)}"',
                  limit=25) or {}
    best, best_score = None, 0.0
    same_song = []          # every recording of this song (remasters/compilation recordings too)
    dur = m.get("duration")
    for r in res.get("recordings", []):
        credit = "".join(c.get("name", "") + c.get("joinphrase", "")
                         for c in r.get("artist-credit", []))
        ts, as_ = _similar(title, r.get("title", "")), _similar(artist, credit)
        if ts < 0.85 or as_ < 0.75:
            continue
        score = ts + as_ + r.get("score", 0) / 100
        if dur and r.get("length"):
            diff = abs(r["length"] / 1000 - dur)
            if diff > 15:
                continue
            score += 1 - min(diff, 10) / 10
        rels = r.get("releases") or []
        if rels:
            score += 0.3 + min(len(rels), 10) * 0.05     # well-known versions have many
        if any(x.get("release-group", {}).get("primary-type") in ("Album", "Single", "EP")
               and not x.get("release-group", {}).get("secondary-types") for x in rels):
            score += 0.6                                  # appears on a regular release
        if r.get("video"):
            score -= 1.0                                  # music-video recordings
        else:
            same_song.append(r)
        if score > best_score:
            best, best_score = (r, credit), score
    if not best:
        return None
    r, credit = best

    # The cover/album should be the song's ORIGINAL release: the earliest studio album, else the
    # earliest EP/single. Never soundtracks/films, compilations, live, remix/DJ-mix, bootlegs.
    # Releases are pooled over all recordings of the song, since reissues often get their own.
    pool = [(rel, rec) for rec in (same_song or [r]) for rel in rec.get("releases", [])]
    rel, rec = pick_original_release(pool) or ({}, r)
    if rec is not r:
        r = rec
        credit = "".join(c.get("name", "") + c.get("joinphrase", "")
                         for c in r.get("artist-credit", [])) or credit
    media = (rel.get("media") or [{}])[0]
    trk = (media.get("track") or [{}])[0]
    orig = song_first_date(same_song or [r], [rel.get("date")])
    return {"original_date": orig, "release_kind": release_kind(rel),
            "mbid": r["id"], "artist": credit, "title": r["title"],
            "disc": media.get("position"), "track": trk.get("position") or _int(trk.get("number")),
            "album": rel.get("title"), "release_mbid": rel.get("id"),
            "release_group_mbid": rel.get("release-group", {}).get("id"),
            "year": sane_year(rel.get("date")) or sane_year(r.get("first-release-date")),
            "alt_release_groups": alt_release_groups(pool, rel)}


def song_first_date(recs: list, extra: list = ()) -> str | None:
    """Earliest plausible release date of a song over all its recordings by that artist
    (reissues and compilations usually get their own recording on MusicBrainz)."""
    dates = [d for d in [*(x.get("first-release-date") for x in recs), *extra]
             if d and sane_year(d)]
    dates += [x.get("date") for rec in recs for x in rec.get("releases") or []
              if x.get("date") and sane_year(x.get("date"))
              and x.get("status") not in ("Bootleg", "Pseudo-Release")]
    return min(dates) if dates else None


def release_kind(rel: dict) -> str | None:
    """'compilation', 'live', 'soundtrack'... else 'album' / 'single' / 'ep' (lower case)."""
    rg = rel.get("release-group") or {}
    sec = rg.get("secondary-types") or []
    k = sec[0] if sec else rg.get("primary-type")
    return k.lower() if k else None


def song_original(m: dict) -> dict:
    """For a track matched before original dates were stored: the same search mb_match does,
    keeping only recordings of this song by this artist (1 MusicBrainz call)."""
    src = m.get("parsed") or m
    title = re.sub(r"\s*[\(\[][^\)\]]*(remaster|version|mono|stereo|mix|edit|live|"
                   r"single|demo|19\d\d|20\d\d)[^\)\]]*[\)\]]", "", src["title"], flags=re.I).strip()
    title = re.sub(r"\s+(feat\.?|ft\.?|featuring)\s.*$", "", title, flags=re.I) or src["title"]
    artist = re.split(r",|&| x | feat\.? | ft\.? ", src.get("artist") or "", flags=re.I)[0].strip()
    res = {}
    if m.get("isrc"):        # Spotify gives the exact recording's ISRC
        res = _mb("recording", query=f"isrc:{_lucene(m['isrc'])}", limit=25) or {}
    if not res.get("recordings"):
        res = _mb("recording", query=f'recording:"{_lucene(title)}" AND artist:"{_lucene(artist)}"',
                  limit=25) or {}
    dur, recs, kind = m.get("duration"), [], None
    for r in res.get("recordings", []):
        for x in r.get("releases") or []:
            if x.get("id") == m.get("release_mbid"):
                kind = release_kind(x)
        credit = "".join(c.get("name", "") + c.get("joinphrase", "")
                         for c in r.get("artist-credit", []))
        if r.get("id") != m.get("mbid"):
            if _similar(title, r.get("title", "")) < 0.85 or _similar(artist, credit) < 0.75 \
                    or r.get("video"):
                continue
            if dur and r.get("length") and abs(r["length"] / 1000 - dur) > 15:
                continue
        recs.append(r)
    return {"original_date": song_first_date(recs), "release_kind": kind}


def backfill_original(cfg: dict):
    """Store the song's earliest release date for every MusicBrainz-matched track."""
    todo = [mf for mf in sorted(META.glob("*.json"))
            if (m := read_json(mf, {})).get("mbid") and "original_checked" not in m]
    log(f"[tag] original release dates: {len(todo)} tracks")
    older = 0
    for i, mf in enumerate(todo):
        progress("tag", i, len(todo), current=f"original dates: {mf.stem}")
        m = read_json(mf, {})
        try:
            o = song_original(m)
        except Exception as ex:
            log(f"[tag] {mf.stem}: {ex}")
            continue
        m = read_json(mf, {})          # re-read: another process may have written meanwhile
        m.update({k: v for k, v in o.items() if v})
        m["original_checked"] = datetime.now(timezone.utc).isoformat()
        write_json(mf, m)
        oy, y = sane_year(o.get("original_date")), sane_year(m.get("year"))
        older += bool(oy and y and int(oy) < int(y))
    progress("tag", len(todo), len(todo), finished=True)
    log(f"[tag] original dates done: {older} of {len(todo)} tracks first came out before this copy")


BAD_SECONDARY = {"Soundtrack", "Compilation", "Live", "Remix", "DJ-mix", "Mixtape/Street",
                 "Audiobook", "Audio drama", "Spokenword", "Interview", "Demo", "Field recording"}


def _rel_rank(rel: dict) -> tuple | None:
    """Sort key for 'original release' (lower is better); None = never use."""
    rg = rel.get("release-group") or {}
    sec = set(rg.get("secondary-types") or [])
    if "Soundtrack" in sec or rel.get("status") in ("Bootleg", "Pseudo-Release"):
        return None
    ptype = rg.get("primary-type")
    if not sec and ptype == "Album":
        tier = 0                                   # original studio album
    elif not sec and ptype in ("EP", "Single"):
        tier = 1
    elif not (sec & BAD_SECONDARY) and ptype in ("Album", "EP", "Single"):
        tier = 2
    else:
        tier = 3                                   # compilation/live etc.: last resort
    return (tier, rel.get("status") != "Official", rel.get("date") or "9999")


_RG_FIRST: dict = {}


def _rg_first_date(rg: str) -> str:
    """A release group's real first-release-date (search results only show some releases)."""
    if rg not in _RG_FIRST:
        try:
            _RG_FIRST[rg] = (_mb(f"release-group/{rg}") or {}).get("first-release-date") or "9999"
        except Exception:
            _RG_FIRST[rg] = "9999"
    return _RG_FIRST[rg]


def pick_original_release(pool: list) -> tuple | None:
    """Earliest original studio album; an album released >2 years after the song first came out
    counts as a reissue/collection, and the original single/EP wins over it."""
    ranked = [(k, rel, rec) for rel, rec in pool if (k := _rel_rank(rel)) is not None]
    if not ranked:
        return None
    gid = lambda rel: (rel.get("release-group") or {}).get("id")
    # candidate groups, best few by the quick ranking, get their true first date
    first: dict = {}
    for k, rel, _ in sorted(ranked, key=lambda x: x[0]):
        g = gid(rel)
        first[g] = min(first.get(g, "9999"), rel.get("date") or "9999")
    for g in sorted(first, key=lambda g: first[g])[:6]:
        if g:
            first[g] = min(first[g], _rg_first_date(g))
    song_first = min([d for d in first.values() if d != "9999"] or ["9999"])
    sy = int(song_first[:4]) if song_first[:4].isdigit() else 9999

    def key(x):
        (tier, unofficial, _), rel, _ = x
        d = first.get(gid(rel), "9999")
        late = d[:4].isdigit() and int(d[:4]) - sy > 2
        if tier == 0 and late:
            tier = 1.5                    # reissue/collection album: after original singles/EPs
        return (tier, d, unofficial, rel.get("date") or "9999")
    ranked.sort(key=key)
    _, rel, rec = ranked[0]
    rel = dict(rel, date=first.get(gid(rel)) or rel.get("date"))   # year = original year
    return rel, rec


def alt_release_groups(pool: list, chosen: dict) -> list:
    """Fallback cover sources: other acceptable groups in the same preference order."""
    seen, out = {(chosen.get("release-group") or {}).get("id")}, []
    for rel, _ in sorted(((rel, rec) for rel, rec in pool if _rel_rank(rel)),
                         key=lambda x: _rel_rank(x[0])):
        g = (rel.get("release-group") or {}).get("id")
        if g and g not in seen and _rel_rank(rel)[0] < 3:
            seen.add(g)
            out.append(g)
    return out[:3]


def sane_year(y) -> str | None:
    """A 4-digit year that can be real (phonograph onwards), else None. Guards against the
    '9999' no-date sentinel and junk YouTube release_year values like 9651."""
    y = str(y or "")[:4]
    return y if y.isdigit() and 1877 <= int(y) <= datetime.now().year + 1 else None


def _int(x) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _square_jpeg(data: bytes, size: int = 600) -> bytes | None:
    """Center-crop an image to a square JPEG (YouTube thumbnails are 16:9)."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-vf",
         f"crop='min(iw,ih)':'min(iw,ih)',scale={size}:{size}", "-frames:v", "1",
         "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
        input=data, capture_output=True)
    return p.stdout if p.returncode == 0 and p.stdout else None


def _embedded_picture(path: Path) -> bytes | None:
    import base64
    import mutagen
    from mutagen.flac import Picture
    from mutagen.mp4 import MP4
    f = mutagen.File(path)
    if f is None:
        return None
    if isinstance(f, MP4):
        c = f.tags.get("covr") if f.tags else None
        return bytes(c[0]) if c else None
    if hasattr(f, "pictures") and f.pictures:
        return f.pictures[0].data
    b64 = (f.tags or {}).get("metadata_block_picture")
    return Picture(base64.b64decode(b64[0])).data if b64 else None


def embed_cover(path: Path, jpg: bytes):
    import base64
    import mutagen
    from mutagen.flac import FLAC, Picture
    from mutagen.mp4 import MP4, MP4Cover
    f = mutagen.File(path)
    if isinstance(f, MP4):
        f["covr"] = [MP4Cover(jpg, imageformat=MP4Cover.FORMAT_JPEG)]
    else:
        pic = Picture()
        pic.type, pic.mime, pic.desc, pic.data = 3, "image/jpeg", "Front cover", jpg
        pic.width = pic.height = 600
        pic.depth = 24
        if isinstance(f, FLAC):
            f.clear_pictures()
            f.add_picture(pic)
        else:
            f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode()]
    f.save()


def fetch_cover(m: dict, audio: Path) -> tuple[bytes | None, str]:
    urls = []
    if m.get("release_mbid"):                     # the original release's own sleeve first
        urls.append(f"https://coverartarchive.org/release/{m['release_mbid']}/front-500")
    for rg in [m.get("release_group_mbid"), *m.get("alt_release_groups", [])]:
        if rg:
            urls.append(f"https://coverartarchive.org/release-group/{rg}/front-500")
    for u in urls:
        img = _http(u, binary=True)
        if img and (sq := _square_jpeg(img)):
            return sq, "coverartarchive"
    thumb = _embedded_picture(audio)   # the YouTube thumbnail yt-dlp embedded
    if thumb and (sq := _square_jpeg(thumb)):
        return sq, "youtube"
    return None, "none"


def load_overrides() -> dict:
    """overrides.toml: [<videoid>] artist=..., title=..., album=..., year=..., cover=path|url"""
    if not OVERRIDES.exists():
        return {}
    with open(OVERRIDES, "rb") as f:
        return tomllib.load(f)


def apply_tags(vid: str, cfg: dict, force_cover: bool = False) -> str:
    """Tag + cover one track (cache file and any FLAC upgrade). Returns tag source."""
    m = read_json(META / f"{vid}.json", None)
    files = [f for f in (download.cached_file(vid), upgrade.upgraded_file(vid)) if f]
    if not m or not files:
        return "skip"
    prev_release = m.get("release_mbid")
    if not m.get("mb_checked"):
        try:
            hit = mb_match(m)
        except Exception as ex:
            log(f"[tag] {vid}: MusicBrainz error {ex}")
            return "error"
        m["mb_checked"] = datetime.now(timezone.utc).isoformat()
        if hit:
            m["parsed"] = {k: m[k] for k in ("artist", "title", "album", "year")}
            for k in ("artist", "title", "album", "year"):
                if hit.get(k):
                    m[k] = hit[k]
            m.update({k: hit[k] for k in ("mbid", "release_mbid", "release_group_mbid",
                                          "alt_release_groups", "disc", "track")})
            m.update({k: hit[k] for k in ("original_date", "release_kind") if hit.get(k)})
            m["original_checked"] = m["mb_checked"]
            m["tags_source"] = "musicbrainz"
        else:
            m["tags_source"] = "youtube-title"
    ov = load_overrides().get(vid, {})
    for k in ("artist", "title", "album", "year"):
        if k in ov:
            m[k] = str(ov[k])
    if ov:
        m["tags_source"] = "override"
    cover = COVERS / f"{vid}.jpg"
    # build() may have made a placeholder from the YouTube thumbnail: replace it on first tag
    if m.get("release_mbid") != prev_release:
        force_cover = True
    if force_cover or not cover.exists() or not m.get("cover_source") or "cover" in ov:
        img, src = None, "none"
        if "cover" in ov:
            raw = (_http(ov["cover"], binary=True) if str(ov["cover"]).startswith("http")
                   else (ROOT / ov["cover"]).read_bytes())
            img, src = _square_jpeg(raw), "override"
        else:
            img, src = fetch_cover(m, files[0])
        if img:
            COVERS.mkdir(parents=True, exist_ok=True)
            cover.write_bytes(img)
        m["cover_source"] = src
    for f in files:
        write_tags(f, m)
        if cover.exists():
            embed_cover(f, cover.read_bytes())
    if m.get("release_mbid"):
        try:
            with _rel_lock:
                release_info(m["release_mbid"])
        except Exception as ex:
            log(f"[tag] {vid}: label lookup failed: {ex}")
    m["tagged"] = datetime.now(timezone.utc).isoformat()
    write_json(META / f"{vid}.json", m)
    return m["tags_source"]


MB_RELEASES = DATA / "mb_releases.json"   # release mbid -> label, catalogue no., date, country


def release_info(rel: str, cache: dict | None = None) -> dict | None:
    """Label / catalogue number / date / country / format of one MusicBrainz release (cached)."""
    own = cache is None
    cache = read_json(MB_RELEASES, {}) if own else cache
    if rel in cache:
        return cache[rel]
    r = _mb(f"release/{rel}", inc="labels+media")
    if r is None:
        info = {"missing": True}
    else:
        li = [x for x in r.get("label-info") or [] if x.get("label") or x.get("catalog-number")]
        info = {"title": r.get("title"), "date": r.get("date"), "country": r.get("country"),
                "status": r.get("status"),
                "labels": [{"name": (x.get("label") or {}).get("name"),
                            "id": (x.get("label") or {}).get("id"),
                            "catno": x.get("catalog-number")} for x in li],
                "format": " + ".join(sorted({m.get("format") or "?" for m in r.get("media") or []})),
                "barcode": r.get("barcode") or None,
                "fetched": datetime.now(timezone.utc).isoformat()}
    cache[rel] = info
    if own:
        write_json(MB_RELEASES, cache)
    return info


def backfill_labels(cfg: dict):
    """Fetch label + catalogue number for every matched release (1 MusicBrainz call each)."""
    cache = read_json(MB_RELEASES, {})
    rels = sorted({m["release_mbid"] for mf in META.glob("*.json")
                   if (m := read_json(mf, {})).get("release_mbid")} - set(cache))
    log(f"[tag] label lookup: {len(rels)} releases")
    for i, rel in enumerate(rels):
        progress("tag", i, len(rels), current=f"labels: release {rel}")
        try:
            release_info(rel, cache)
        except Exception as ex:
            log(f"[tag] release {rel}: {ex}")
        if i % 20 == 19:
            write_json(MB_RELEASES, cache)
    write_json(MB_RELEASES, cache)
    progress("tag", len(rels), len(rels), finished=True)
    log(f"[tag] labels: {sum(1 for v in cache.values() if v.get('labels'))} of {len(cache)} "
        f"releases have a label")


def backfill_track_numbers(cfg: dict):
    """Add disc/track numbers to tracks matched before they were recorded (1 MB call/release)."""
    todo: dict[str, list[str]] = {}
    for mf in META.glob("*.json"):
        m = read_json(mf, {})
        if m.get("release_mbid") and m.get("mbid") and not m.get("track"):
            todo.setdefault(m["release_mbid"], []).append(mf.stem)
    log(f"[tag] backfilling track numbers: {sum(map(len, todo.values()))} tracks, "
        f"{len(todo)} releases")
    n = 0
    for i, (rel, vids) in enumerate(todo.items()):
        progress("tag", i, len(todo), current=f"track numbers: release {rel}")
        try:
            r = _mb(f"release/{rel}", inc="recordings") or {}
        except Exception as ex:
            log(f"[tag] release {rel}: {ex}")
            continue
        pos = {}
        for med in r.get("media", []):
            for t in med.get("tracks", []):
                rid = (t.get("recording") or {}).get("id")
                if rid:
                    pos[rid] = (med.get("position"), t.get("position"))
        for vid in vids:
            m = read_json(META / f"{vid}.json", {})
            if m.get("mbid") in pos:
                m["disc"], m["track"] = pos[m["mbid"]]
                write_json(META / f"{vid}.json", m)
                for f in (download.cached_file(vid), upgrade.upgraded_file(vid)):
                    if f:
                        write_tags(f, m)
                n += 1
    progress("tag", len(todo), len(todo), finished=True)
    log(f"[tag] track numbers added to {n} tracks")


def cmd_tag(cfg: dict, retag: bool = False, ids: list[str] | None = None, limit: int | None = None):
    """Match downloaded tracks against MusicBrainz, fix tags, add square covers."""
    todo = []
    for mf in sorted(META.glob("*.json")):
        vid = mf.stem
        if ids and vid not in ids:
            continue
        m = read_json(mf, {})
        if retag or ids:   # re-match from the originally parsed artist/title
            m.pop("mb_checked", None)
            m.update(m.pop("parsed", {}))
            for k in ("mbid", "release_mbid", "release_group_mbid", "alt_release_groups"):
                m.pop(k, None)
            write_json(mf, m)
        if retag or ids or not m.get("tagged") or \
                (upgrade.upgraded_file(vid) and m.get("tagged", "") < m.get("upgraded", "")):
            todo.append(vid)
    if limit and len(todo) > limit:
        log(f"[tag] {len(todo)} to tag; doing {limit} now, the rest next cycle")
        todo = todo[:limit]
    log(f"[tag] {len(todo)} tracks to tag")
    stats = {"matched": 0, "unmatched": 0, "failed": 0}
    lock = threading.Lock()
    done = [0]

    def one(vid: str):
        m = read_json(META / f"{vid}.json", {})
        try:   # MusicBrainz calls are serialised by _mb (1/s); cover downloads run in parallel
            src = apply_tags(vid, cfg, force_cover=bool(ids) or retag)
        except Exception as ex:
            src = "error"
            log(f"[tag] {vid}: failed: {ex}")
        with lock:
            done[0] += 1
            if src in ("musicbrainz", "override"):
                stats["matched"] += 1
            elif src == "youtube-title":
                stats["unmatched"] += 1
            elif src == "error":
                stats["failed"] += 1
            progress("tag", done[0], len(todo), **stats,
                     current=f"{m.get('artist')} - {m.get('title')}")
        if src not in ("skip", "error"):
            m = read_json(META / f"{vid}.json", {})
            log(f"[tag] {src:<13} {vid} {m.get('artist')} - {m.get('title')}"
                f" | {m.get('album') or '-'} | cover:{m.get('cover_source')}")

    progress("tag", 0, len(todo), **stats)
    with cf.ThreadPoolExecutor(max_workers=cfg.get("tag", {}).get("workers", 4)) as ex:
        list(ex.map(one, todo))
    progress("tag", len(todo), len(todo), **stats, finished=True)
    log(f"[tag] done: {stats}")
