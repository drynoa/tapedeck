"""tapedeck: build."""
from __future__ import annotations


import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path


from .core import (CACHE, DATA, FAILED, LIBRARY, LOGFILE, MANIFEST, META, log, progress, read_json, write_json)
from . import download
from . import quality
from . import tagging
from . import upgrade

# ------------------------------------------------------------ liner notes + inks
INKS_CACHE = DATA / "inks.json"      # <id> -> {"key": cover mtime:size, "clusters": [[L,a,b,share]]}
_DL_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[download\] ok\s+(\S{11}) ")


def download_dates() -> dict[str, str]:
    """When each track was fetched from YouTube (first 'ok' line in the logs)."""
    out: dict[str, str] = {}
    for f in (DATA / "download.out", LOGFILE):
        if not f.exists():
            continue
        with open(f, errors="replace") as fh:
            for line in fh:
                if "[download] ok" in line and (mt := _DL_LINE.match(line)):
                    out.setdefault(mt.group(2), mt.group(1).replace(" ", "T") + "+00:00")
    return out


def is_sleeve(m: dict) -> bool:
    """Real sleeve art: Cover Art Archive, an override, or a YouTube Music '- Topic' thumbnail
    (those are the official album covers). Other YouTube thumbnails are video stills."""
    src = m.get("cover_source")
    return src in ("coverartarchive", "override") or \
        (src == "youtube" and (m.get("channel") or "").endswith("- Topic"))


def _iso(ts) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def liner_notes(vid: str, m: dict, src: Path, home_pid: str | None, in_pls: list[str],
                pls: dict, rel: dict | None, upg: dict, arch: dict, fetched: str | None) -> dict:
    """Everything we know about where one track came from, for the player's Liner Notes."""
    hist = []
    if fetched:
        hist.append({"date": fetched, "what": "Downloaded from YouTube",
                     "detail": f"{m.get('youtube_title') or vid} · {m.get('channel') or ''}".strip(" ·")})
    if m.get("mb_checked"):
        hist.append({"date": m["mb_checked"],
                     "what": "Matched on MusicBrainz" if m.get("mbid") else "No MusicBrainz match",
                     "detail": "" if m.get("mbid") else "tags parsed from the YouTube title"})
    a = (arch or {}).get("archive") or {}
    if a.get("checked"):
        if a.get("status") == "upgraded":
            hist.append({"date": _iso(a["checked"]), "what": "FLAC from the Internet Archive",
                         "detail": f"{a.get('identifier')} / {a.get('file')}",
                         "url": f"https://archive.org/details/{a.get('identifier')}"})
        else:
            hist.append({"date": _iso(a["checked"]), "what": "Searched the Internet Archive",
                         "detail": {"not_found": "no matching FLAC"}.get(a.get("status"),
                                                                        a.get("status") or "")})
    if upg and upg.get("source") != "archive.org":
        via = "the inbox" if upg.get("source") == "inbox" else "Soulseek"
        st = upg.get("status")
        what = {"upgraded": f"FLAC from {via}", "not_found": f"Searched {via}",
                "rejected": f"FLAC from {via} rejected",
                "download_failed": f"{via}: download failed"}.get(st, f"{via}: {st}")
        detail = ""
        if st == "upgraded":
            detail = (f"{upg.get('bits')}-bit / {upg.get('rate', 0) / 1000:g} kHz, "
                      f"high-band energy {upg.get('hf_db')} dB"
                      + (" (suspect: may be a lossy transcode)" if upg.get("suspect") else ""))
        elif st == "not_found":
            detail = "no FLAC matched the length/title"
        elif st == "rejected":
            detail = upg.get("reason") or ""
        hist.append({"date": _iso(upg.get("checked")), "what": what, "detail": detail})
    hist.sort(key=lambda e: e["date"] or "")
    release = None
    if m.get("release_mbid"):
        r = rel or {}
        release = {"title": r.get("title") or m.get("album"), "date": r.get("date") or m.get("year"),
                   "country": r.get("country"), "format": r.get("format"), "status": r.get("status"),
                   "labels": r.get("labels") or [], "barcode": r.get("barcode"),
                   "mbid": m["release_mbid"], "group": m.get("release_group_mbid"),
                   "recording": m.get("mbid"), "disc": m.get("disc"), "track": m.get("track")}
    order = ([home_pid] if home_pid else []) + [p for p in in_pls if p != home_pid]
    return {
        "youtube": {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}",
                    "title": m.get("youtube_title"), "channel": m.get("channel")},
        "file": {"format": src.suffix.lstrip("."),
                 "origin": ("Internet Archive" if (upg or {}).get("source") == "archive.org"
                            else "Soulseek" if src.suffix == ".flac" else "YouTube")},
        "tags": {"source": m.get("tags_source"), "cover": m.get("cover_source")},
        "release": release,
        "playlists": [{"id": p, "title": pls[p]["title"], "home": p == home_pid,
                       "url": pls[p].get("url") or f"https://www.youtube.com/playlist?list={p}"}
                      for p in order if p in pls],
        "history": hist,
    }


def compute_inks(tracks: dict, home_pid: dict, playlists_of: dict, pls: dict,
                 rels: dict) -> dict[str, dict]:
    """Silkscreen palette per track: sleeve -> label livery -> playlist station colours."""
    from . import inks
    cache = read_json(INKS_CACHE, {})
    clusters: dict[str, list] = {}
    for vid, m in tracks.items():
        cover = tagging.COVERS / f"{vid}.jpg"
        if not (is_sleeve(m) and cover.exists()):
            continue
        st = cover.stat()
        key = f"{inks.VERSION}:{int(st.st_mtime)}:{st.st_size}"
        c = cache.get(vid)
        if not c or c.get("key") != key:
            try:
                c = {"key": key, "clusters": inks.cover_clusters(cover)}
            except Exception as ex:
                log(f"[build] {vid}: inks failed ({ex})")
                continue
            cache[vid] = c
        clusters[vid] = c["clusters"]
    write_json(INKS_CACHE, {k: v for k, v in cache.items() if k in tracks})

    station: dict[str, dict | None] = {}

    def station_of(pid: str):
        if pid not in station:
            sets = [clusters[t["id"]] for t in pls[pid]["tracks"] if t["id"] in clusters]
            station[pid] = inks.station(sets) if len(sets) >= 3 else None
        return station[pid]

    out = {}
    for vid, m in tracks.items():
        pal = inks.choose(clusters[vid]) if vid in clusters else None
        if pal:
            out[vid] = {**pal, "src": "sleeve", "via": m.get("album") or "sleeve"}
            continue
        names = [l.get("name") for l in ((rels.get(m.get("release_mbid")) or {}).get("labels") or [])]
        hit = next((h for n in names if (h := inks.livery(n))), None)
        if hit:
            out[vid] = {**hit[0], "src": "label", "via": hit[1]}
            continue
        order = ([home_pid[vid]] if home_pid.get(vid) else []) + playlists_of.get(vid, [])
        for pid in order:
            if pls.get(pid, {}).get("kind") != "video" and (pal := station_of(pid)):
                out[vid] = {**pal, "src": "station", "via": pls[pid]["title"]}
                break
    return out


def repair_missing_meta(manifest: dict) -> int:
    """Downloads interrupted between saving the audio and writing meta: rebuild meta from the index."""
    idx = {t["id"]: t for p in manifest["playlists"].values() for t in p["tracks"]}
    n = 0
    for f in CACHE.iterdir() if CACHE.exists() else []:
        vid = f.stem
        if f.suffix in (".opus", ".m4a", ".mp3", ".flac") and not (META / f"{vid}.json").exists() \
                and vid in idx:
            t = idx[vid]
            m = tagging.parse_tags({"id": vid, "title": t.get("title"), "channel": t.get("channel"),
                            "uploader": t.get("channel"), "duration": t.get("duration")})
            tagging.write_tags(f, m)
            write_json(META / f"{vid}.json", m)
            log(f"[build] rebuilt missing metadata for {vid}: {m.get('artist')} - {m.get('title')}")
            n += 1
    return n


def original_of(m: dict) -> dict | None:
    """The song's first release year, when it's earlier than this copy's year.
    MusicBrainz (earliest release over all recordings of the song by that artist) first; for
    unmatched tracks, the earliest year written in the YouTube title ('I'm So Glad (1931)')."""
    y = tagging.sane_year(m.get("year"))
    if m.get("original_date") and (oy := tagging.sane_year(m["original_date"])):
        if not y or int(oy) < int(y):
            return {"year": oy, "src": "musicbrainz", "kind": m.get("release_kind")}
        return None
    if m.get("mbid") or m.get("tags_source") == "override":
        return None
    ys = [int(x) for x in re.findall(r"(?<!\d)(1[89]\d\d|20[0-2]\d)(?!\d)",
                                     m.get("youtube_title") or "") if tagging.sane_year(x)]
    if ys and y and min(ys) < int(y):
        return {"year": str(min(ys)), "src": "title"}
    return None


def _levels_q(lv: dict | None, src: Path) -> dict:
    """Levels of the YouTube rip, for the quality line. A FLAC replaced it, so say nothing."""
    if not lv or src.suffix == ".flac":
        return {}
    out = {"peak": lv.get("peak_db"), "clip": lv.get("clip_pm")}
    if (lv.get("clip_pm") or 0) >= quality.CLIP_PM:
        out["clipped"] = True
    return out


def cmd_build(cfg: dict):
    s = cfg.get("source", {})
    manifest = read_json(MANIFEST, None)
    if not manifest:
        log("[build] nothing indexed yet")
        return
    repair_missing_meta(manifest)
    try:
        levels = quality.cmd_levels(cfg, quiet=True)     # only new downloads; a few seconds each
    except Exception as ex:
        log(f"[build] levels skipped: {ex}")
        levels = read_json(quality.LEVELS, {})
    pls = manifest["playlists"]
    unthemed_folder = s.get("unthemed_folder", "_Other")
    playlist_dir = s.get("playlist_folder", "_playlists")

    # unique folder names per themed playlist
    folder_of: dict[str, str] = {}
    used: set[str] = {unthemed_folder.lower(), playlist_dir.lower()}
    for pid, p in sorted(pls.items(), key=lambda kv: kv[1]["title"].lower()):
        if p["kind"] != "themed":
            continue
        name = quality.safe_name(p["title"])
        if name.lower() in used:
            name = f"{name} ({pid[-6:]})"
        used.add(name.lower())
        folder_of[pid] = name

    prefer_flac = cfg.get("build", {}).get("prefer_flac", True)

    def source(vid: str) -> Path | None:
        return (prefer_flac and upgrade.upgraded_file(vid)) or download.cached_file(vid)

    def fname(vid: str, src: Path) -> str:
        m = read_json(META / f"{vid}.json", None) or {"artist": "", "title": vid}
        base = f"{m['artist']} - {m['title']}" if m.get("artist") else m["title"]
        return f"{quality.safe_name(base, 150)} [{vid}]{src.suffix}"

    desired: dict[Path, Path] = {}      # library path -> cache file
    home: dict[str, Path] = {}          # canonical location of each track
    themed_ids: set[str] = set()
    for pid, folder in folder_of.items():
        for t in pls[pid]["tracks"]:
            src = source(t["id"])
            if not src:
                continue
            rel = Path(folder) / fname(t["id"], src)
            desired[rel] = src
            home.setdefault(t["id"], rel)
            themed_ids.add(t["id"])
    for pid, p in pls.items():
        if p["kind"] in ("themed", "video"):
            continue
        for t in p["tracks"]:
            src = source(t["id"])
            if src and t["id"] not in themed_ids:
                rel = Path(unthemed_folder) / fname(t["id"], src)
                desired[rel] = src
                home.setdefault(t["id"], rel)

    # playlists (.m3u8, relative paths) for every playlist incl. unthemed ones
    m3u: dict[Path, str] = {}
    pl_names: set[str] = set()
    for pid, p in sorted(pls.items(), key=lambda kv: kv[1]["title"].lower()):
        if p["kind"] == "video":
            continue
        name = quality.safe_name(p["title"])
        if name.lower() in pl_names:
            name = f"{name} ({pid[-6:]})"
        pl_names.add(name.lower())
        lines = ["#EXTM3U", f"#PLAYLIST:{p['title']}",
                 f"#EXTURL:{p.get('url') or f'https://www.youtube.com/playlist?list={pid}'}"]
        for t in p["tracks"]:
            vid = t["id"]
            if vid not in home:
                continue
            m = read_json(META / f"{vid}.json", {})
            # prefer this playlist's own folder copy
            rel = (Path(folder_of[pid]) / home[vid].name) if pid in folder_of else home[vid]
            lines.append(f"#EXTINF:{int(m.get('duration') or -1)},"
                         f"{m.get('artist', '')} - {m.get('title', vid)}")
            lines.append(Path("..", rel).as_posix())
        m3u[Path(playlist_dir) / f"{name}.m3u8"] = "\n".join(lines) + "\n"

    # covers (square jpg per track) + catalogue for the web player / storage overview
    playlists_of: dict[str, list[str]] = {}
    for pid, p in pls.items():
        for t in p["tracks"]:
            playlists_of.setdefault(t["id"], []).append(pid)
    folder_pid = {f: pid for pid, f in folder_of.items()}
    home_pid = {vid: folder_pid.get(rel.parts[0]) or next(
                    (p for p in playlists_of.get(vid, []) if pls[p]["kind"] == "unthemed"), None)
                for vid, rel in home.items()}
    metas = {vid: read_json(META / f"{vid}.json", {}) for vid in home}
    rels = read_json(tagging.MB_RELEASES, {})
    upg_state, arch_state, fetched = read_json(upgrade.UPG_STATE, {}), read_json(upgrade.ARCH_STATE, {}), \
        download_dates()
    catalog_tracks = {}
    for vid, rel in home.items():
        m = read_json(META / f"{vid}.json", {})
        src = desired[rel]
        cover = tagging.COVERS / f"{vid}.jpg"
        if not cover.exists():   # placeholder until `tag` finds real album art
            try:
                thumb = tagging._embedded_picture(download.cached_file(vid) or src)
                sq = tagging._square_jpeg(thumb) if thumb else None
                if sq:
                    tagging.COVERS.mkdir(parents=True, exist_ok=True)
                    cover.write_bytes(sq)
            except Exception as ex:
                log(f"[build] {vid}: no placeholder cover ({ex})")
        if cover.exists():
            desired[Path("_covers") / f"{vid}.jpg"] = cover
        catalog_tracks[vid] = {
            "artist": m.get("artist"), "title": m.get("title"), "album": m.get("album"),
            "year": m.get("year"), "duration": m.get("duration"),
            "path": rel.as_posix(), "format": src.suffix.lstrip("."),
            "size": src.stat().st_size, "cover": cover.exists(),
            "quality": {**quality.audio_quality(src), **_levels_q(levels.get(vid), src)},
            "original": original_of(m), "release_kind": m.get("release_kind"),
            "year_src": "musicbrainz" if m.get("mbid") else
                        "override" if m.get("tags_source") == "override" else "youtube",
            "tags_source": m.get("tags_source"), "youtube_title": m.get("youtube_title"),
            "tn": (tagging._int(m.get("disc")) or 1) * 1000 + tagging._int(m.get("track")) if tagging._int(m.get("track"))
                  else 0,
            "playlists": playlists_of.get(vid, []),
            "notes": liner_notes(vid, m, src, home_pid.get(vid), playlists_of.get(vid, []), pls,
                                 rels.get(m.get("release_mbid")), upg_state.get(vid),
                                 arch_state.get(vid), fetched.get(vid))}
    try:
        for vid, ink in compute_inks(metas, home_pid, playlists_of, pls, rels).items():
            catalog_tracks[vid]["ink"] = ink
    except Exception as ex:   # palettes are decoration: never block a build
        log(f"[build] inks failed: {ex}")
    failed = read_json(FAILED, {})
    catalog = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "folders": {pid: name for pid, name in folder_of.items()},
        "unthemed_folder": unthemed_folder,
        "playlists": {pid: {"title": p["title"], "kind": p["kind"],
                            "folder": folder_of.get(pid),
                            "tracks": [t["id"] for t in p["tracks"]],
                            "unavailable": p.get("unavailable", 0)}
                      for pid, p in pls.items() if p["kind"] != "video"},
        "tracks": catalog_tracks,
        "missing": {vid: {"title": f.get("title"), "error": f.get("error", "")[:200],
                          "permanent": f.get("permanent")} for vid, f in failed.items()},
    }
    catalog_text = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))

    LIBRARY.mkdir(parents=True, exist_ok=True)
    added = removed = 0
    for rel, src in desired.items():
        dst = LIBRARY / rel
        if dst.exists() and os.path.samefile(dst, src):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.unlink(missing_ok=True)
        os.link(src, dst)
        added += 1
    for rel, text in m3u.items():
        dst = LIBRARY / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_text() != text:
            dst.write_text(text)
    cat_path = LIBRARY / "_catalog.json"
    if not cat_path.exists() or json.loads(cat_path.read_text()).get("tracks") != catalog_tracks \
            or json.loads(cat_path.read_text()).get("playlists") != catalog["playlists"]:
        cat_path.write_text(catalog_text)
    keep = set(desired) | set(m3u) | {Path("_catalog.json")}
    for p in sorted(LIBRARY.rglob("*"), reverse=True):
        rel = p.relative_to(LIBRARY)
        if p.is_file() and rel not in keep:
            p.unlink()
            removed += 1
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    progress("build", 1, 1, finished=True)
    log(f"[build] {len(desired)} files in {len(folder_of)} themed folders + "
        f"'{unthemed_folder}', {len(m3u)} playlists; +{added} / -{removed}")
