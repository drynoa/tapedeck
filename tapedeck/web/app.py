"""tapedeck web app: the player, plus Sources and Status for the worker.

Reads <prefix>/_catalog.json (written by the worker) from the bucket and hands the browser
short-lived presigned S3 URLs for audio + covers. User-made playlists live in
<prefix>/.tapedeck/playlists.json. Sources, Spotify login and suggestion feedback are written to
the shared data volume; the worker mirrors them to the bucket.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from pathlib import Path

import boto3
from botocore.config import Config
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import state as remote
from ..core import (ALERTS, DATA, IMPORTS, MANIFEST, load_config, load_env, load_sources, read_json,
                    save_sources)
from ..sources import spotify, youtube

STATIC = Path(__file__).resolve().parent / "static"


ENV = load_env()
CFG = load_config()
PREFIX = CFG.get("upload", {}).get("prefix", "music").strip("/")
BUCKET = ENV.get("S3_BUCKET", "")
USER_KEY = f"{PREFIX}/.tapedeck/playlists.json" if PREFIX else ".tapedeck/playlists.json"
URL_TTL = 6 * 3600
SESSION_TTL = 30 * 86400
COOKIE = "tapedeck_session"

if not ENV.get("WEB_USERNAME") or not ENV.get("WEB_PASSWORD"):
    raise SystemExit("Set WEB_USERNAME and WEB_PASSWORD in .env")


def _secret() -> bytes:
    if ENV.get("WEB_SECRET"):
        return ENV["WEB_SECRET"].encode()
    f = DATA / "web_secret"
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip().encode()


SECRET = _secret()

s3 = boto3.client(
    "s3",
    endpoint_url=ENV.get("S3_ENDPOINT"),
    aws_access_key_id=ENV.get("S3_ACCESS_KEY_ID"),
    aws_secret_access_key=ENV.get("S3_SECRET_ACCESS_KEY"),
    region_name=ENV.get("S3_REGION") or "us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                  retries={"max_attempts": 4}),
)


# ------------------------------------------------------------------ sessions
def _sign(payload: str) -> str:
    return hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()


def make_session() -> str:
    exp = str(int(time.time()) + SESSION_TTL)
    return f"{exp}.{_sign(exp)}"


def check_session(request: Request):
    tok = request.cookies.get(COOKIE, "")
    exp, _, sig = tok.partition(".")
    if not exp.isdigit() or int(exp) < time.time() or not hmac.compare_digest(sig, _sign(exp)):
        raise HTTPException(401, "login required")


_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()


def _too_many(ip: str) -> bool:
    with _fails_lock:
        recent = [t for t in _fails.get(ip, []) if time.time() - t < 600]
        _fails[ip] = recent
        return len(recent) >= 8


# ------------------------------------------------------------------- catalog
def _orig(t: dict):
    """[original year or "", source, this copy's release kind, where this copy's year came from]."""
    o = t.get("original") or {}
    return [o.get("year") or "", o.get("src") or "", t.get("release_kind") or "", t.get("year_src") or ""]


def _ink(i: dict | None) -> list | None:
    """Silkscreen palette, compact: [paper, ink, ink2, spot|null, source, via]."""
    if not i:
        return None
    return [i["paper"], i["ink"], i["ink2"], i.get("spot"), i["src"], i.get("via") or ""]


class Catalog:
    """music/_catalog.json from the bucket, re-checked (by ETag) every 30 s."""

    def __init__(self):
        self.data: dict = {"tracks": {}, "playlists": {}, "missing": {}}
        self.etag = None
        self.checked = 0.0
        self.lock = threading.Lock()
        self.client_json = b"{}"

    def get(self) -> dict:
        if time.time() - self.checked > 30:
            with self.lock:
                if time.time() - self.checked > 30:
                    self._refresh()
        return self.data

    def _refresh(self):
        self.checked = time.time()
        key = f"{PREFIX}/_catalog.json"
        try:
            head = s3.head_object(Bucket=BUCKET, Key=key)
            if head["ETag"] == self.etag:
                return
            body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        except Exception as ex:  # keep serving the last good copy
            local = DATA / "library" / "_catalog.json"
            if self.etag is None and local.exists():
                body, head = local.read_bytes(), {"ETag": "local"}
            else:
                print("catalog refresh failed:", ex)
                return
        self.data = json.loads(body)
        self.etag = head["ETag"]
        # slim version for the browser (search + lists happen client-side)
        d = self.data
        tracks = {vid: [t.get("artist") or "", t.get("title") or vid, t.get("album") or "",
                        t.get("year") or "", t.get("duration") or 0, t.get("format"),
                        1 if t.get("cover") else 0, t.get("tn") or 0, t.get("quality") or {},
                        _ink(t.get("ink")), _orig(t)]
                  for vid, t in d["tracks"].items()}
        playlists = [{"id": pid, "title": p["title"], "kind": p["kind"],
                      "tracks": [v for v in p["tracks"] if v in tracks],
                      "total": len(p["tracks"]) + p.get("unavailable", 0)}
                     for pid, p in d["playlists"].items()]
        # keep the source's playlist order (manifest order); folder playlists first
        playlists.sort(key=lambda p: p["kind"] != "themed")
        self.client_json = json.dumps(
            {"generated": d.get("generated"), "tracks": tracks, "playlists": playlists,
             "videos": {},
             "fields": ["artist", "title", "album", "year", "duration", "format", "cover", "tn", "quality",
                        "ink", "original"]},
            ensure_ascii=False, separators=(",", ":")).encode()


catalog = Catalog()


# ------------------------------------------------------------ user playlists
class UserStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache: dict | None = None

    def load(self) -> dict:
        if self.cache is None:
            try:
                self.cache = json.loads(s3.get_object(Bucket=BUCKET, Key=USER_KEY)["Body"].read())
            except s3.exceptions.NoSuchKey:
                self.cache = {"playlists": {}}
            except Exception as ex:
                if "NoSuchKey" in str(ex) or "404" in str(ex):
                    self.cache = {"playlists": {}}
                else:
                    raise
        return self.cache

    def save(self, data: dict):
        s3.put_object(Bucket=BUCKET, Key=USER_KEY, ContentType="application/json",
                      Body=json.dumps(data, ensure_ascii=False, indent=1).encode())
        self.cache = data


store = UserStore()


# ------------------------------------------------------------------- storage
_stats_cache: dict = {"t": 0, "data": None}


def storage_stats() -> dict:
    if _stats_cache["data"] and time.time() - _stats_cache["t"] < 600:
        return _stats_cache["data"]
    groups: dict[str, dict] = {}
    total = {"objects": 0, "bytes": 0}
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET):
        for o in page.get("Contents", []):
            key, size = o["Key"], o["Size"]
            total["objects"] += 1
            total["bytes"] += size
            if key.startswith(PREFIX + "/"):
                rest = key[len(PREFIX) + 1:]
                top = rest.split("/", 1)[0] if "/" in rest else "(root files)"
                if top == "_covers":
                    g = "covers"
                elif top == "_playlists":
                    g = "playlist files"
                elif top == "(root files)":
                    g = "catalogue"
                else:
                    ext = rest.rsplit(".", 1)[-1].lower()
                    g = {"opus": "audio (opus)", "flac": "audio (flac)",
                         "m4a": "audio (m4a)"}.get(ext, "other")
            else:
                g = key.split("/", 1)[0] + "/ (outside library)"
            if key.startswith(f"{PREFIX}/.tapedeck/"):
                g = "tapedeck state"
            gg = groups.setdefault(g, {"objects": 0, "bytes": 0})
            gg["objects"] += 1
            gg["bytes"] += size
    d = catalog.get()
    per_folder: dict[str, dict] = {}
    for pid, p in d["playlists"].items():
        have = [v for v in p["tracks"] if v in d["tracks"]]
        size = sum(d["tracks"][v]["size"] for v in have)
        per_folder[pid] = {"title": p["title"], "kind": p["kind"], "tracks": len(p["tracks"]),
                           "available": len(have), "bytes": size,
                           "flac": sum(1 for v in have if d["tracks"][v]["format"] == "flac")}
    fmt: dict[str, dict] = {}
    for t in d["tracks"].values():
        f = fmt.setdefault(t["format"], {"tracks": 0, "bytes": 0})
        f["tracks"] += 1
        f["bytes"] += t["size"]
    tags: dict[str, int] = {}
    for t in d["tracks"].values():
        k = t.get("tags_source") or "untagged"
        tags[k] = tags.get(k, 0) + 1
    missing = d.get("missing", {})
    data = {
        "bucket": {"total": total, "groups": groups},
        "library": {"unique_tracks": len(d["tracks"]), "formats": fmt, "tags": tags,
                    "covers": sum(1 for t in d["tracks"].values() if t.get("cover"))},
        "playlists": sorted(per_folder.values(), key=lambda x: -x["bytes"]),
        "missing": {"total": len(missing),
                    "permanent": sum(1 for m in missing.values() if m.get("permanent")),
                    "examples": [{"id": k, **v} for k, v in list(missing.items())[:200]]},
        "catalog_generated": d.get("generated"),
        "computed": time.time(),
    }
    _stats_cache.update(t=time.time(), data=data)
    return data


# ------------------------------------------------------------------------ app
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
CT = {"opus": "audio/ogg", "ogg": "audio/ogg", "flac": "audio/flac", "m4a": "audio/mp4",
      "mp3": "audio/mpeg", "webm": "audio/webm"}


class Login(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    ip = request.client.host if request.client else "?"
    if _too_many(ip):
        raise HTTPException(429, "too many attempts, wait a few minutes")
    ok_u = hmac.compare_digest(body.username.encode(), ENV["WEB_USERNAME"].encode())
    ok_p = hmac.compare_digest(body.password.encode(), ENV["WEB_PASSWORD"].encode())
    if not (ok_u and ok_p):
        with _fails_lock:
            _fails.setdefault(ip, []).append(time.time())
        time.sleep(1)
        raise HTTPException(401, "wrong username or password")
    response.set_cookie(COOKIE, make_session(), max_age=SESSION_TTL, httponly=True,
                        samesite="strict",
                        secure=ENV.get("WEB_COOKIE_SECURE", "false").lower() == "true")
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/catalog", dependencies=[Depends(check_session)])
def get_catalog():
    catalog.get()
    return Response(catalog.client_json, media_type="application/json",
                    headers={"Cache-Control": "no-cache"})


def _presign(key: str, content_type: str | None = None) -> str:
    params = {"Bucket": BUCKET, "Key": key}
    if content_type:
        params["ResponseContentType"] = content_type
    return s3.generate_presigned_url("get_object", Params=params, ExpiresIn=URL_TTL)


@app.get("/api/stream/{vid}", dependencies=[Depends(check_session)])
def stream(vid: str):
    t = catalog.get()["tracks"].get(vid)
    if not t:
        raise HTTPException(404)
    return {"url": _presign(f"{PREFIX}/{t['path']}", CT.get(t["format"])), "ttl": URL_TTL}


@app.get("/api/notes/{vid}", dependencies=[Depends(check_session)])
def notes(vid: str):
    t = catalog.get()["tracks"].get(vid)
    if not t:
        raise HTTPException(404)
    return {"notes": t.get("notes") or {}, "quality": t.get("quality") or {},
            "format": t.get("format"), "size": t.get("size"), "ink": t.get("ink")}


@app.get("/api/cover/{vid}", dependencies=[Depends(check_session)])
def cover(vid: str):
    t = catalog.get()["tracks"].get(vid)
    if not t or not t.get("cover"):
        raise HTTPException(404)
    return Response(status_code=302, headers={
        "Location": _presign(f"{PREFIX}/_covers/{vid}.jpg", "image/jpeg"),
        "Cache-Control": f"private, max-age={URL_TTL - 600}"})


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/dashboard", dependencies=[Depends(check_session)])
def dashboard():
    """Worker progress (shared volume) + alerts + per-step health."""
    from ..dashboard import dashboard_data
    try:
        d = dashboard_data()
    except Exception as ex:
        d = {"error": f"status unavailable: {ex}"}
    d["alerts"] = sorted(read_json(ALERTS, {}).values(), key=lambda a: a.get("level") != "error")
    d["worker"] = read_json(DATA / "worker.json", {})
    return Response(json.dumps(d, ensure_ascii=False, default=str), media_type="application/json",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/sync", dependencies=[Depends(check_session)])
def sync_now():
    remote.wake()
    return {"ok": True}


# ----------------------------------------------------------------- sources
class NewSource(BaseModel):
    url: str = Field(min_length=3, max_length=500)
    mode: str = Field(default="auto", pattern="^(auto|folder|index_only)$")


class SourceMode(BaseModel):
    mode: str = Field(pattern="^(auto|folder|index_only|skip)$")


def _norm_source(url: str) -> str:
    url = url.strip()
    low = url.lower()
    if low in ("spotify:me", "spotify:liked"):
        return low
    if spotify.PLAYLIST_URL.search(url) or youtube.is_youtube(url):
        return url
    if re.fullmatch(r"@[\w.-]+", url):              # bare YouTube handle
        return f"https://www.youtube.com/{url}"
    raise HTTPException(400, "Paste a YouTube channel or playlist link, a Spotify playlist link, "
                             "or pick Spotify: my playlists / Liked Songs.")


@app.get("/api/sources", dependencies=[Depends(check_session)])
def sources_list():
    d = load_sources(CFG)
    man = read_json(MANIFEST, {"playlists": {}})
    by_src: dict[str, list] = {}
    for pid, p in man.get("playlists", {}).items():
        by_src.setdefault(p.get("source", ""), []).append({
            "id": pid, "title": p["title"], "kind": p["kind"], "tracks": len(p["tracks"]),
            "unmatched": len(man.get("unresolved", {}).get(pid, [])),
            "override": d["playlists"].get(pid, "auto")})
    skipped = {pid for pid, m in d["playlists"].items() if m == "skip"}
    alerts = read_json(ALERTS, {})
    return {"sources": [{**s, "playlists": by_src.get(s["id"], []),
                         "error": (alerts.get(f"source:{s['id']}") or {}).get("text")}
                        for s in d["sources"]],
            "skipped": sorted(skipped), "spotify": spotify.status(),
            "patterns": CFG.get("source", {}).get("index_only_patterns", [])}


@app.post("/api/sources", dependencies=[Depends(check_session)])
def sources_add(body: NewSource):
    url = _norm_source(body.url)
    d = load_sources(CFG)
    if any(s["url"] == url for s in d["sources"]):
        raise HTTPException(409, "that source is already added")
    d["sources"].append({"id": f"s{int(time.time() * 1000)}", "url": url, "mode": body.mode,
                         "added": time.time()})
    save_sources(d)
    remote.wake()
    return {"ok": True}


@app.patch("/api/sources/{sid}", dependencies=[Depends(check_session)])
def sources_mode(sid: str, body: SourceMode):
    if body.mode == "skip":
        raise HTTPException(400, "remove the source instead")
    d = load_sources(CFG)
    for s in d["sources"]:
        if s["id"] == sid:
            s["mode"] = body.mode
            save_sources(d)
            return {"ok": True}
    raise HTTPException(404)


@app.delete("/api/sources/{sid}", dependencies=[Depends(check_session)])
def sources_remove(sid: str):
    d = load_sources(CFG)
    gone = [s for s in d["sources"] if s["id"] == sid]
    if not gone:
        raise HTTPException(404)
    d["sources"] = [s for s in d["sources"] if s["id"] != sid]
    save_sources(d)
    if gone[0]["url"].startswith("upload:"):
        (IMPORTS / gone[0]["url"][7:]).unlink(missing_ok=True)
    return {"ok": True}


@app.put("/api/playlist-mode/{pid}", dependencies=[Depends(check_session)])
def playlist_mode(pid: str, body: SourceMode):
    d = load_sources(CFG)
    if body.mode == "auto":
        d["playlists"].pop(pid, None)
    else:
        d["playlists"][pid] = body.mode
    save_sources(d)
    return {"ok": True}


@app.post("/api/sources/upload", dependencies=[Depends(check_session)])
async def sources_upload(request: Request, name: str):
    """A Spotify data-export zip, or a CSV (Exportify etc.), sent as the raw request body."""
    base = re.sub(r"[^\w.() -]+", "_", Path(name).name)[:120]
    if not base.lower().endswith((".zip", ".csv", ".json")):
        raise HTTPException(400, "upload a .zip (Spotify data export) or .csv file")
    IMPORTS.mkdir(parents=True, exist_ok=True)
    dst, n = IMPORTS / base, 0
    with open(dst.with_suffix(dst.suffix + ".part"), "wb") as f:
        async for chunk in request.stream():
            n += len(chunk)
            if n > 300 * 2 ** 20:
                f.close()
                dst.with_suffix(dst.suffix + ".part").unlink()
                raise HTTPException(413, "file too large (300 MB max)")
            f.write(chunk)
    dst.with_suffix(dst.suffix + ".part").replace(dst)
    try:
        found = spotify.read_csv(dst) if base.lower().endswith(".csv") else spotify.read_export(dst)
    except Exception as ex:
        dst.unlink()
        raise HTTPException(400, f"couldn't read that file: {str(ex)[:150]}")
    if not found:
        dst.unlink()
        raise HTTPException(400, "no playlists or tracks found in that file")
    d = load_sources(CFG)
    url = f"upload:{base}"
    if not any(s["url"] == url for s in d["sources"]):
        d["sources"].append({"id": f"s{int(time.time() * 1000)}", "url": url, "mode": "auto",
                             "added": time.time()})
        save_sources(d)
    remote.wake()
    return {"playlists": len(found), "tracks": sum(len(t) for _, _, t in found)}


# ----------------------------------------------------------------- Spotify login
@app.post("/api/spotify/login", dependencies=[Depends(check_session)])
def spotify_begin():
    try:
        return {"url": spotify.begin_login(), "redirect_uri": spotify.status()["redirect_uri"]}
    except spotify.SpotifyAuthError as ex:
        raise HTTPException(400, str(ex))


class Pasted(BaseModel):
    url: str = Field(min_length=10, max_length=4000)


@app.post("/api/spotify/finish", dependencies=[Depends(check_session)])
def spotify_finish(body: Pasted):
    try:
        name = spotify.finish_login(body.url)
    except spotify.SpotifyAuthError as ex:
        raise HTTPException(400, str(ex))
    remote.wake()
    return {"name": name}


@app.get("/api/spotify/callback", dependencies=[Depends(check_session)])
def spotify_callback(request: Request):
    """Used when SPOTIFY_REDIRECT_URI points at this app over HTTPS (no copy-paste needed)."""
    try:
        spotify.finish_login(str(request.url))
    except spotify.SpotifyAuthError as ex:
        return RedirectResponse(f"/#sources?spotify_error={ex}")
    remote.wake()
    return RedirectResponse("/#sources")


@app.delete("/api/spotify", dependencies=[Depends(check_session)])
def spotify_disconnect():
    spotify.logout()
    return {"ok": True}


# ------------------------------------------------------------- suggestions
# New music for the big playlists (the worker writes suggest.json nightly). Keep / "not this"
# are stored in suggest_feedback.json; nothing is downloaded until a track is added to a source playlist.
SUG = DATA / "suggest.json"
SUG_FB = DATA / "suggest_feedback.json"
SUG_YT = DATA / "suggest_yt.json"
_sug_lock = threading.Lock()
_yt_lock = threading.Lock()
_yt_last = [0.0]


def _jload(f: Path, default):
    try:
        return json.loads(f.read_text())
    except Exception:
        return default


def _jsave(f: Path, d) -> None:
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(f)


@app.get("/api/suggest", dependencies=[Depends(check_session)])
def suggest_index():
    d, fb = _jload(SUG, {"themes": {}}), _jload(SUG_FB, {})
    return {pid: {"title": t["title"],
                  "n": sum(1 for i in t["items"] if (fb.get(pid, {}).get(i["key"]) or {}).get("v") != "no"),
                  "kept": sum(1 for v in fb.get(pid, {}).values() if v.get("v") == "keep")}
            for pid, t in d.get("themes", {}).items()}


@app.get("/api/suggest/{pid}", dependencies=[Depends(check_session)])
def suggest_list(pid: str):
    d, fb = _jload(SUG, {"themes": {}}), _jload(SUG_FB, {})
    t = d.get("themes", {}).get(pid)
    if not t:
        raise HTTPException(404, "no suggestions for this playlist")
    mine = fb.get(pid, {})
    items = [{**i, "verdict": (mine.get(i["key"]) or {}).get("v")} for i in t["items"]
             if (mine.get(i["key"]) or {}).get("v") != "no"]
    stats: dict = {}
    for v in mine.values():
        for k in v.get("kinds", []):
            stats.setdefault(k, {"keep": 0, "no": 0})[v["v"]] += 1
    kept = [v for v in mine.values() if v.get("v") == "keep"]
    return {"title": t["title"], "seeds": t["seeds"], "generated": d.get("generated"),
            "items": items, "kept": sorted(kept, key=lambda v: -v.get("t", 0)), "stats": stats}


class Verdict(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    verdict: str = Field(pattern="^(keep|no|clear)$")


@app.post("/api/suggest/{pid}/feedback", dependencies=[Depends(check_session)])
def suggest_feedback(pid: str, body: Verdict):
    t = _jload(SUG, {"themes": {}}).get("themes", {}).get(pid)
    item = next((i for i in (t or {}).get("items", []) if i["key"] == body.key), None)
    with _sug_lock:
        fb = _jload(SUG_FB, {})
        mine = fb.setdefault(pid, {})
        if body.verdict == "clear":
            mine.pop(body.key, None)
        else:
            old = mine.get(body.key) or {}
            src = item or old
            if not src:
                raise HTTPException(404, "unknown suggestion")
            mine[body.key] = {"v": body.verdict, "t": time.time(), "artist": src.get("artist"),
                              "title": src.get("title"), "kinds": src.get("kinds", []),
                              "reasons": src.get("reasons", []), "yt": old.get("yt") or _jload(SUG_YT, {}).get(
                                  f"{src.get('artist')} {src.get('title') or ''}".strip())}
        _jsave(SUG_FB, fb)
    return {"ok": True}


@app.get("/api/suggest-yt", dependencies=[Depends(check_session)])
def suggest_youtube(q: str):
    """Find a suggestion on YouTube (one search request, cached), for the embedded player."""
    q = q.strip()[:200]
    if not q:
        raise HTTPException(400, "empty query")
    cache = _jload(SUG_YT, {})
    if q in cache:
        return {"id": cache[q]}
    with _yt_lock:                      # one search at a time, at most one every 2 s
        wait = 2 - (time.time() - _yt_last[0])
        if wait > 0:
            time.sleep(wait)
        _yt_last[0] = time.time()
        try:
            import yt_dlp
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True,
                                   "skip_download": True}) as ydl:
                res = ydl.extract_info(f"ytsearch5:{q}", download=False) or {}
        except Exception as ex:
            raise HTTPException(502, f"YouTube search failed: {str(ex)[:120]}")
    vid = next((e.get("id") for e in list(res.get("entries") or [])
                if e.get("id") and (e.get("duration") or 0) < 20 * 60), None)
    if not vid:                         # don't remember a miss: YouTube may just have hiccupped
        return {"id": None}
    with _sug_lock:
        cache = _jload(SUG_YT, {})
        cache[q] = vid
        _jsave(SUG_YT, cache)
    return {"id": vid}


@app.get("/api/storage", dependencies=[Depends(check_session)])
def storage():
    return storage_stats()


# user playlists ------------------------------------------------------------
class NewPlaylist(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class TrackIds(BaseModel):
    ids: list[str] = Field(max_length=5000)


@app.get("/api/user-playlists", dependencies=[Depends(check_session)])
def list_user_playlists():
    return store.load()["playlists"]


@app.post("/api/user-playlists", dependencies=[Depends(check_session)])
def create_user_playlist(body: NewPlaylist):
    with store.lock:
        d = store.load()
        pid = "u-" + uuid.uuid4().hex[:10]
        d["playlists"][pid] = {"name": body.name.strip(), "tracks": [],
                               "created": time.time(), "updated": time.time()}
        store.save(d)
    return {"id": pid, **d["playlists"][pid]}


@app.patch("/api/user-playlists/{pid}", dependencies=[Depends(check_session)])
def rename_user_playlist(pid: str, body: NewPlaylist):
    with store.lock:
        d = store.load()
        if pid not in d["playlists"]:
            raise HTTPException(404)
        d["playlists"][pid].update(name=body.name.strip(), updated=time.time())
        store.save(d)
    return d["playlists"][pid]


@app.delete("/api/user-playlists/{pid}", dependencies=[Depends(check_session)])
def delete_user_playlist(pid: str):
    with store.lock:
        d = store.load()
        d["playlists"].pop(pid, None)
        store.save(d)
    return {"ok": True}


@app.post("/api/user-playlists/{pid}/tracks", dependencies=[Depends(check_session)])
def add_tracks(pid: str, body: TrackIds):
    known = catalog.get()["tracks"]
    with store.lock:
        d = store.load()
        p = d["playlists"].get(pid)
        if not p:
            raise HTTPException(404)
        have = set(p["tracks"])
        added = [v for v in body.ids if v in known and v not in have]
        p["tracks"] += added
        p["updated"] = time.time()
        store.save(d)
    return {"added": len(added), "tracks": p["tracks"]}


@app.put("/api/user-playlists/{pid}/tracks", dependencies=[Depends(check_session)])
def set_tracks(pid: str, body: TrackIds):
    """Replace the track list (used for remove + reorder)."""
    known = catalog.get()["tracks"]
    with store.lock:
        d = store.load()
        p = d["playlists"].get(pid)
        if not p:
            raise HTTPException(404)
        p["tracks"] = list(dict.fromkeys(v for v in body.ids if v in known))
        p["updated"] = time.time()
        store.save(d)
    return {"tracks": p["tracks"]}


# static --------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp
