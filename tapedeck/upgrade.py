"""tapedeck: upgrade."""
from __future__ import annotations


import concurrent.futures as cf
import json
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


from .core import (DATA, MANIFEST, META, alert, clear_alert, load_env, log, progress, read_json, write_json)
from . import quality
from . import tagging

# --------------------------------------------------------------- FLAC upgrade
UPGRADES = DATA / "upgrades"      # <id>.flac verified lossless replacements
UPG_WORK = DATA / "upgrade"       # slskd downloads (incoming/, incomplete/)
UPG_STATE = DATA / "upgrades.json"     # Soulseek attempts
ARCH_STATE = DATA / "archive.json"     # Internet Archive attempts


def upgraded_file(vid: str) -> Path | None:
    p = UPGRADES / f"{vid}.flac"
    return p if p.exists() else None


def hf_ratio_db(path: Path) -> float | None:
    """Energy above 16.5 kHz relative to the whole signal (first 90s), in dB.
    Lossy sources (MP3/AAC ≤256k, YouTube) are cut off around 16–20 kHz; a 'FLAC' with
    almost nothing up there is likely a transcode (old recordings can also trip this)."""
    def rms(af: str | None) -> float | None:
        cmd = ["ffmpeg", "-v", "info", "-t", "90", "-i", str(path)]
        cmd += ["-af", (af + "," if af else "") + "astats=measure_perchannel=none"]
        cmd += ["-f", "null", "-"]
        out = subprocess.run(cmd, capture_output=True, text=True).stderr
        m = re.findall(r"RMS level dB:\s*(-?[\d.]+|-inf)", out)
        if not m:
            return None
        return -200.0 if m[-1] == "-inf" else float(m[-1])
    full, hi = rms(None), rms("highpass=f=16500:poles=2,highpass=f=16500:poles=2")
    if full is None or hi is None:
        return None
    return hi - full


def _upgrade_rows(cfg: dict, state: dict, themed: list[str]) -> list[dict]:
    """Themed tracks that are downloaded + tagged and still lack a FLAC."""
    u = cfg.get("upgrade", {})
    retry_days = u.get("retry_not_found_days", 30)
    now = time.time()
    rows = []
    for vid in dict.fromkeys(themed):
        if upgraded_file(vid):
            continue
        st = state.get(vid, {})
        if st.get("status") == "upgraded":
            continue
        if st.get("status") in ("not_found", "rejected") and \
                now - st.get("checked", 0) < retry_days * 86400:
            continue
        m = read_json(META / f"{vid}.json", None)
        if not m or not m.get("tagged"):
            continue                      # wait for download + tagging (better search terms)
        if (m.get("duration") or 0) > u.get("max_duration_minutes", 20) * 60:
            continue
        rows.append({"id": vid, "artist": m["artist"], "title": m["title"],
                     "album": m.get("album") or "", "length": int(m.get("duration") or 0)})
    # clipped rips go to the top, worst first, so they get replaced first (stable sort keeps
    # playlist order for the rest)
    lv = read_json(quality.LEVELS, {})
    clip = lambda r: lv.get(r["id"], {}).get("clip_pm", 0)
    rows.sort(key=lambda r: -clip(r) if clip(r) >= quality.CLIP_PM else 0)
    return rows


def cmd_upgrade(cfg: dict, limit: int | None = None):
    """Search Soulseek (through the slskd container) for FLAC versions of folder tracks."""

    env = load_env()
    if not env.get("SLSKD_URL"):
        log("[upgrade] Soulseek isn't set up (start the slskd profile); skipping")
        return
    state = read_json(UPG_STATE, {})
    manifest = read_json(MANIFEST, {"playlists": {}})
    themed = [t["id"] for p in manifest["playlists"].values() if p["kind"] == "themed"
              for t in p["tracks"]]
    rows = _upgrade_rows(cfg, state, themed)
    if limit:
        rows = rows[:limit]
    log(f"[upgrade] {len(rows)} tracks to search on Soulseek")
    if not rows:
        progress("upgrade", 0, 0, finished=True)
        return
    return _upgrade_slskd(cfg, rows, state)


# ------------------------------------------------------------ slskd backend
def _slskd(method: str, path: str, body=None, timeout: int = 30):
    import urllib.request
    env = load_env()
    headers = {"Content-Type": "application/json"}
    if env.get("SLSKD_API_KEY"):
        headers["X-API-Key"] = env["SLSKD_API_KEY"]
    req = urllib.request.Request(
        env.get("SLSKD_URL", "http://slskd:5030").rstrip("/") + f"/api/v0{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return json.loads(data) if data else None


def _upgrade_slskd(cfg: dict, rows: list[dict], state: dict):
    """One search + download at a time per worker through the running slskd daemon."""
    import shutil
    import urllib.parse
    u = cfg.get("upgrade", {})
    tol = u.get("length_tolerance", 5)
    max_wait = u.get("max_wait_minutes", 15) * 60
    downloads = UPG_WORK / "incoming"
    try:
        _slskd("GET", "/searches")
    except Exception as ex:
        alert("slskd", f"Soulseek (slskd) isn't reachable: {ex}")
        log(f"[upgrade] slskd isn't reachable ({ex}); skipping")
        return
    clear_alert("slskd")
    stats = {"found": 0, "not_found": 0, "suspect": 0, "failed": 0}
    lock = threading.Lock()
    done = [0]

    def search(r: dict) -> list[tuple]:
        text = re.sub(r"[^\w\s']", " ", f"{r['artist'].split(',')[0]} {r['title']}")
        text = re.sub(r"\s+", " ", text).strip()
        sr = _slskd("POST", "/searches", {"searchText": text, "searchTimeout": 15000,
                                          "filterResponses": True,
                                          "minimumResponseFileCount": 1})
        sid = sr["id"]
        for _ in range(12):
            time.sleep(2)
            st = _slskd("GET", f"/searches/{sid}")
            if "Completed" in str(st.get("state")):
                break
        resp = _slskd("GET", f"/searches/{sid}/responses") or []
        try:
            _slskd("DELETE", f"/searches/{sid}")
        except Exception:
            pass
        cands = []
        for resp_user in resp:
            for f in resp_user.get("files", []):
                name = f["filename"].replace("\\", "/").rsplit("/", 1)[-1]
                if not name.lower().endswith(".flac"):
                    continue
                if r["length"] and f.get("length") and abs(f["length"] - r["length"]) > tol:
                    continue
                if tagging._similar(r["title"], re.sub(r"^[\d\s.\-_]+", "", name[:-5])) < 0.6 \
                        and tagging._norm(r["title"]) not in tagging._norm(name):
                    continue
                cands.append(((not resp_user.get("hasFreeUploadSlot"),
                               resp_user.get("queueLength", 0),
                               -(resp_user.get("uploadSpeed") or 0)),
                              resp_user["username"], f))
        cands.sort(key=lambda c: c[0])
        return cands

    def fetch(user: str, f: dict) -> Path | None:
        qu = urllib.parse.quote(user, safe="")
        _slskd("POST", f"/transfers/downloads/{qu}", [{"filename": f["filename"],
                                                        "size": f["size"]}])
        t0 = time.time()
        while time.time() - t0 < max_wait:
            time.sleep(5)
            d = _slskd("GET", f"/transfers/downloads/{qu}") or {}
            states = [x for dr in d.get("directories", []) for x in dr.get("files", [])
                      if x["filename"] == f["filename"]]
            if not states:
                continue
            stt = states[-1]["state"]
            if "Succeeded" in stt:
                base = f["filename"].replace("\\", "/").rsplit("/", 1)[-1]
                hits = sorted(downloads.rglob(base), key=lambda x: x.stat().st_mtime)
                return hits[-1] if hits else None
            if "Completed" in stt:      # Errored / Rejected / TimedOut / Cancelled
                return None
        try:   # give up on this source
            for x in states:
                _slskd("DELETE", f"/transfers/downloads/{qu}/{x['id']}")
        except Exception:
            pass
        return None

    def one(r: dict):
        vid = r["id"]
        res = {"checked": time.time(), "status": "not_found"}
        try:
            cands = search(r)
            res["candidates"] = len(cands)
            for _, user, f in cands[:u.get("max_sources", 3)]:
                path = fetch(user, f)
                if not path:
                    res["status"] = "download_failed"
                    continue
                ok, info = _accept_flac(path, r, u)
                res.update(info)
                if ok:
                    UPGRADES.mkdir(parents=True, exist_ok=True)
                    shutil.move(path, UPGRADES / f"{vid}.flac")
                    res.update(status="upgraded", source=f"soulseek:{user}")
                    m = read_json(META / f"{vid}.json", {})
                    m["upgraded"] = datetime.now(timezone.utc).isoformat()
                    m["upgrade_source"] = "soulseek"
                    write_json(META / f"{vid}.json", m)
                    tagging.apply_tags(vid, cfg)
                    log(f"[upgrade] OK {vid} {r['artist']} - {r['title']} ({info.get('bits')}bit/"
                        f"{info.get('rate')}Hz, hf {info.get('hf_db')} dB"
                        f"{', SUSPECT' if info.get('suspect') else ''})")
                    break
                path.unlink(missing_ok=True)
                res["status"] = "rejected"
                log(f"[upgrade] rejected {vid} from {user}: {info.get('reason')}")
        except Exception as ex:
            res.update(status="error", error=str(ex)[:200])
            log(f"[upgrade] {vid}: error {ex}")
        with lock:
            state[vid] = res
            done[0] += 1
            key = {"upgraded": "found", "error": "failed"}.get(res["status"], "not_found")
            stats[key] += 1
            stats["suspect"] += bool(res.get("suspect") and res["status"] == "upgraded")
            write_json(UPG_STATE, state)
            if res["status"] != "upgraded":
                log(f"[upgrade] {res['status']}: {r['artist']} - {r['title']} "
                    f"({res.get('candidates', 0)} flac candidates)")
            progress("upgrade", done[0], len(rows), **stats,
                     current=f"{r['artist']} - {r['title']}")

    progress("upgrade", 0, len(rows), **stats)
    with cf.ThreadPoolExecutor(max_workers=u.get("workers", 3)) as ex:
        list(ex.map(one, rows))
    progress("upgrade", len(rows), len(rows), **stats, finished=True)
    log(f"[upgrade] done: {stats}")


# ------------------------------------------------------- Internet Archive FLAC
IA_UA = "tapedeck/1.0 (self-hosted music library tool)"
_ia_last = [0.0]
_ia_lock = threading.Lock()


def _ia_get(url: str, binary: bool = False, timeout: int = 60):
    import urllib.request
    with _ia_lock:  # be polite: at most ~2 API requests/second overall
        wait = 0.5 - (time.time() - _ia_last[0])
        if wait > 0:
            time.sleep(wait)
        _ia_last[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": IA_UA})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
                return data if binary else json.loads(data)
        except Exception:
            if attempt == 4:
                raise
            time.sleep(3 * (attempt + 1))


def _ia_candidates(artist: str, title: str) -> list[str]:
    import urllib.parse
    t = tagging._lucene(re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip() or title)
    a = tagging._lucene(re.split(r",|&| feat\.? | ft\.? ", artist or "", flags=re.I)[0].strip())
    queries = [f'title:("{t}") AND creator:("{a}") AND mediatype:audio'] if a else []
    queries.append(f'title:("{t}") AND mediatype:audio AND '
                   f'collection:(78rpm OR georgeblood OR audio_music OR etree)')
    ids: list[str] = []
    for q in queries:
        url = ("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            {"q": q, "fl[]": ["identifier"], "rows": 8, "output": "json"}, doseq=True))
        for d in (_ia_get(url) or {}).get("response", {}).get("docs", []):
            if d["identifier"] not in ids:
                ids.append(d["identifier"])
        if ids:
            break
    return ids[:6]


def _ia_str(v) -> str:
    """archive.org metadata fields are a string or a list of strings."""
    if isinstance(v, list):
        return "; ".join(str(x) for x in v)
    return str(v) if v is not None else ""


def _ia_best_file(ident: str, m: dict, tol: float) -> dict | None:
    meta = _ia_get(f"https://archive.org/metadata/{ident}") or {}
    md = meta.get("metadata", {})
    if md.get("access-restricted-item") in (True, "true"):
        return None
    item_creator = md.get("creator")
    item_creator = "; ".join(item_creator) if isinstance(item_creator, list) else (item_creator or "")
    best, best_score = None, 0.0
    for f in meta.get("files", []):
        if "flac" not in (f.get("format") or "").lower():
            continue
        ftitle = _ia_str(f.get("title") or md.get("title") or f["name"])
        fcreator = _ia_str(f.get("creator") or f.get("artist") or item_creator)
        ts = tagging._similar(m["title"], ftitle)
        if ts < 0.85:          # multi-track 78 items: title contains several songs
            ts = 0.9 if tagging._norm(m["title"]) and tagging._norm(m["title"]) in tagging._norm(ftitle) else ts
        as_ = max([tagging._similar(m["artist"], c) for c in re.split(r";|,| & ", fcreator) if c.strip()]
                  or [0.0])
        if ts < 0.85 or as_ < 0.7:
            continue
        try:
            length = float(f.get("length") or 0)
        except ValueError:
            length = 0
        dur = m.get("duration") or 0
        if dur and length and abs(length - dur) > tol:
            continue
        score = ts + as_ + (1 - min(abs(length - dur), tol) / tol if dur and length else 0)
        score -= 0.05 * len(f["name"]) / 100      # prefer the plain transfer over variants
        if score > best_score:
            best, best_score = {**f, "identifier": ident, "item_title": md.get("title"),
                                "license": md.get("licenseurl")}, score
    return best


def cmd_archive(cfg: dict, limit: int | None = None):
    """Look for lossless copies of themed tracks on the Internet Archive (78s etc.)."""
    import shutil
    import urllib.parse
    a = cfg.get("archive", {})
    tol = a.get("length_tolerance", 10)
    state = read_json(ARCH_STATE, {})
    manifest = read_json(MANIFEST, {"playlists": {}})
    themed = dict.fromkeys(t["id"] for p in manifest["playlists"].values()
                           if p["kind"] == "themed" for t in p["tracks"])
    retry_days = a.get("retry_days", 60)
    now = time.time()
    todo = []
    for vid in themed:
        if upgraded_file(vid):
            continue
        st = state.get(vid, {}).get("archive", {})
        if st and now - st.get("checked", 0) < retry_days * 86400:
            continue
        m = read_json(META / f"{vid}.json", None)
        if not m or not m.get("tagged") or (m.get("duration") or 0) > 20 * 60:
            continue
        todo.append((m.get("year") or "9999", vid))
    todo = [vid for _, vid in sorted(todo)]          # oldest recordings first
    if limit:
        todo = todo[:limit]
    log(f"[archive] {len(todo)} tracks to look up on archive.org")
    stats = {"found": 0, "not_found": 0, "failed": 0}
    lock = threading.Lock()
    done = [0]
    UPG_WORK.mkdir(parents=True, exist_ok=True)

    def one(vid: str):
        m = read_json(META / f"{vid}.json", {})
        res: dict = {"checked": time.time()}
        try:
            hit = None
            for ident in _ia_candidates(m["artist"], m["title"]):
                hit = _ia_best_file(ident, m, tol)
                if hit:
                    break
            if hit:
                url = (f"https://archive.org/download/{urllib.parse.quote(hit['identifier'])}/"
                       f"{urllib.parse.quote(hit['name'])}")
                tmp = UPG_WORK / "incoming" / f"{vid}.ia.flac"
                tmp.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(_ia_get(url, binary=True, timeout=300))
                ok, info = _accept_flac(tmp, {"length": int(m.get("duration") or 0)},
                                        {"length_tolerance": tol, "reject_suspect": False})
                res.update(info, identifier=hit["identifier"], file=hit["name"],
                           license=hit.get("license"))
                if ok:
                    UPGRADES.mkdir(parents=True, exist_ok=True)
                    shutil.move(tmp, UPGRADES / f"{vid}.flac")
                    res["status"] = "upgraded"
                    m["upgraded"] = datetime.now(timezone.utc).isoformat()
                    m["upgrade_source"] = f"archive.org/{hit['identifier']}"
                    write_json(META / f"{vid}.json", m)
                    tagging.apply_tags(vid, cfg)
                    log(f"[archive] OK {vid} {m['artist']} - {m['title']} <- {hit['identifier']} "
                        f"({info.get('bits')}bit/{info.get('rate')}Hz)")
                else:
                    tmp.unlink(missing_ok=True)
                    res["status"] = "rejected"
                    log(f"[archive] rejected {vid}: {info.get('reason')}")
            else:
                res["status"] = "not_found"
        except Exception as ex:
            res["status"] = "error"
            res["error"] = str(ex)[:200]
            log(f"[archive] {vid}: error {ex}")
        with lock:
            state.setdefault(vid, {})["archive"] = res
            if res["status"] == "upgraded":
                state[vid].update(status="upgraded", source="archive.org", checked=res["checked"])
                stats["found"] += 1
            elif res["status"] == "error":
                stats["failed"] += 1
            else:
                stats["not_found"] += 1
            done[0] += 1
            if done[0] % 10 == 0:
                write_json(ARCH_STATE, state)
            progress("archive", done[0], len(todo), **stats,
                     current=f"{m.get('artist')} - {m.get('title')}")

    progress("archive", 0, len(todo), **stats)
    try:
        with cf.ThreadPoolExecutor(max_workers=a.get("workers", 2)) as ex:
            list(ex.map(one, todo))
    finally:
        write_json(ARCH_STATE, state)
    progress("archive", len(todo), len(todo), **stats, finished=True)
    log(f"[archive] done: {stats}")


def _accept_flac(path: Path, want: dict, u: dict) -> tuple[bool, dict]:
    from mutagen.flac import FLAC
    try:
        f = FLAC(path)
    except Exception as ex:
        return False, {"reason": f"not a valid FLAC: {ex}"}
    info = {"bits": f.info.bits_per_sample, "rate": f.info.sample_rate,
            "length": round(f.info.length, 1), "size": path.stat().st_size}
    if want["length"] and abs(f.info.length - want["length"]) > u.get("length_tolerance", 5) + 2:
        return False, info | {"reason": f"length {f.info.length:.0f}s vs {want['length']}s"}
    hf = hf_ratio_db(path)
    info["hf_db"] = None if hf is None else round(hf, 1)
    info["suspect"] = hf is not None and hf < u.get("suspect_hf_db", -55)
    if info["suspect"] and u.get("reject_suspect", False):
        return False, info | {"reason": f"looks transcoded (hf {hf:.0f} dB)"}
    return True, info
