"""Spotify as an index source (metadata only; audio is matched on YouTube).

Three ways in:
  1. Web API: your playlists (spotify:me), Liked Songs (spotify:liked) and playlist URLs. Needs a
     free Spotify developer app (Personal tier: owner needs Premium, up to 5 users). One-time
     login: `docker compose run --rm worker tapedeck spotify-login`.
  2. Your Spotify account data export (zip from spotify.com/account/privacy), dropped in ./import.
     Works for any account, no developer app.
  3. CSV files (Exportify, TuneMyMusic, ...) dropped in ./import.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from ..core import DATA, load_env, log, read_json, write_json

TOKEN = DATA / "spotify_token.json"
API = "https://api.spotify.com/v1"
SCOPES = "playlist-read-private playlist-read-collaborative user-library-read"
PLAYLIST_URL = re.compile(r"open\.spotify\.com/(?:[\w-]+/)?playlist/([A-Za-z0-9]+)|spotify:playlist:([A-Za-z0-9]+)")


def is_spotify(url: str) -> bool:
    return url in ("spotify:me", "spotify:liked") or bool(PLAYLIST_URL.search(url))


class SpotifyAuthError(Exception):
    pass


# ---------------------------------------------------------------- login (Authorization Code + PKCE)
def _redirect() -> str:
    return load_env().get("SPOTIFY_REDIRECT_URI") or "http://127.0.0.1:8888/callback"


PENDING = DATA / "spotify_pending.json"


def begin_login() -> str:
    """Start a login: returns the Spotify consent URL (PKCE; no client secret needed)."""
    cid = load_env().get("SPOTIFY_CLIENT_ID")
    if not cid:
        raise SpotifyAuthError("set SPOTIFY_CLIENT_ID in .env first (see README: Spotify)")
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    write_json(PENDING, {"verifier": verifier, "state": state, "t": time.time()})
    PENDING.chmod(0o600)
    return "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": cid, "response_type": "code", "redirect_uri": _redirect(), "scope": SCOPES,
        "code_challenge_method": "S256", "code_challenge": challenge, "state": state})


def finish_login(redirected_to: str) -> str:
    """Finish with the address Spotify redirected to (pasted, or our own callback). Returns the name."""
    p = read_json(PENDING, None)
    if not p or time.time() - p["t"] > 1800:
        raise SpotifyAuthError("no login in progress (or it expired): start again")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(redirected_to.strip()).query)
    if q.get("state", [""])[0] != p["state"]:
        raise SpotifyAuthError("that address doesn't belong to this login attempt; start again")
    if "error" in q:
        raise SpotifyAuthError(f"Spotify said: {q['error'][0]}")
    if "code" not in q:
        raise SpotifyAuthError("no code in that address; copy the whole address bar")
    tok = _token_request({"grant_type": "authorization_code", "code": q["code"][0],
                          "redirect_uri": _redirect(), "client_id": load_env().get("SPOTIFY_CLIENT_ID"),
                          "code_verifier": p["verifier"]})
    _save(tok)
    PENDING.unlink(missing_ok=True)
    me = _get("/me")
    return me.get("display_name") or me.get("id") or "?"


def status() -> dict:
    tok = read_json(TOKEN, None)
    return {"configured": bool(load_env().get("SPOTIFY_CLIENT_ID")), "connected": bool(tok),
            "redirect_uri": _redirect()}


def logout() -> None:
    TOKEN.unlink(missing_ok=True)


def login() -> None:
    """Command-line login: print the consent URL, read back the address the browser ended up at."""
    try:
        url = begin_login()
    except SpotifyAuthError as ex:
        raise SystemExit(str(ex))
    print("\n1. Open this link in a browser and allow access:\n\n   " + url)
    print("\n2. The browser then goes to a 127.0.0.1 address that doesn't load. That's expected.")
    back = input("   Copy that whole address from the address bar and paste it here: ")
    try:
        print(f"\nConnected as {finish_login(back)}. The worker picks it up on its next sync.")
    except SpotifyAuthError as ex:
        raise SystemExit(str(ex))


def _token_request(form: dict) -> dict:
    req = urllib.request.Request("https://accounts.spotify.com/api/token",
                                 data=urllib.parse.urlencode(form).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as ex:
        body = ex.read().decode(errors="replace")[:300]
        raise SpotifyAuthError(f"token request failed ({ex.code}): {body}") from None


def _save(tok: dict) -> None:
    old = read_json(TOKEN, {})
    tok["refresh_token"] = tok.get("refresh_token") or old.get("refresh_token")
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
    write_json(TOKEN, tok)
    TOKEN.chmod(0o600)


def _access() -> str:
    tok = read_json(TOKEN, None)
    if not tok:
        raise SpotifyAuthError("not logged in: run `tapedeck spotify-login` once")
    if time.time() < tok.get("expires_at", 0):
        return tok["access_token"]
    cid = load_env().get("SPOTIFY_CLIENT_ID")
    try:
        new = _token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                              "client_id": cid})
    except SpotifyAuthError as ex:      # refresh tokens expire: the status page asks for a new login
        raise SpotifyAuthError(f"login expired, run `tapedeck spotify-login` again ({ex})") from None
    _save(new)
    return new["access_token"]


def _get(path: str, **params) -> dict:
    url = path if path.startswith("http") else API + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for attempt in range(6):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {_access()}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as ex:
            if ex.code == 401 and attempt == 0:
                tok = read_json(TOKEN, {})
                tok["expires_at"] = 0
                write_json(TOKEN, tok)
                continue
            if ex.code == 429:
                body = ex.read().decode(errors="replace")
                if "QUOTA_EXCEEDED" in body:
                    raise SpotifyAuthError("Spotify API quota exceeded for this developer account") from None
                time.sleep(min(int(ex.headers.get("Retry-After", "5")), 120))
                continue
            if ex.code in (500, 502, 503) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            if ex.code == 403:
                raise SpotifyAuthError("access denied (403): is this account on the app's user list, "
                                       "and does the app owner have Premium?") from None
            raise
    return {}


def _paged(path: str, **params):
    d = _get(path, limit=50, **params)
    while True:
        yield from d.get("items") or []
        if not d.get("next"):
            return
        d = _get(d["next"])


def _track(t: dict | None) -> dict | None:
    if not t or t.get("type", "track") != "track" or t.get("is_local"):
        return None
    return {"artist": ", ".join(a["name"] for a in t.get("artists") or []),
            "title": t.get("name"), "album": (t.get("album") or {}).get("name"),
            "duration": round((t.get("duration_ms") or 0) / 1000) or None,
            "isrc": (t.get("external_ids") or {}).get("isrc"), "spotify": t.get("id"),
            "year": ((t.get("album") or {}).get("release_date") or "")[:4] or None}


def _playlist_tracks(pid: str) -> list[dict]:
    out = []
    for it in _paged(f"/playlists/{pid}/items"):
        t = _track(it.get("item") or it.get("track"))   # field renamed in 2026
        if t:
            out.append(t)
    return out


def api_playlists(source: str) -> list[tuple[str, str, list[dict]]]:
    """[(id, title, tracks)] for spotify:me, spotify:liked or a playlist URL."""
    if source == "spotify:liked":
        return [("sp-liked", "Liked Songs", [t for it in _paged("/me/tracks") if (t := _track(it.get("track")))])]
    if source == "spotify:me":
        out = []
        for p in _paged("/me/playlists"):
            out.append((f"sp-{p['id']}", p.get("name") or p["id"], _playlist_tracks(p["id"])))
            log(f"[index] Spotify {p.get('name')!r}: {len(out[-1][2])} tracks")
        return out
    m = PLAYLIST_URL.search(source)
    pid = m.group(1) or m.group(2)
    meta = _get(f"/playlists/{pid}", fields="name")
    return [(f"sp-{pid}", meta.get("name") or pid, _playlist_tracks(pid))]


# ---------------------------------------------------------------- account data export (zip)
def read_export(path: Path) -> list[tuple[str, str, list[dict]]]:
    """Playlists + Liked Songs from Spotify's 'Download your data' zip (or its JSON files)."""
    files: dict[str, bytes] = {}
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.endswith(".json") and ("Playlist" in n or "YourLibrary" in n):
                    files[n] = z.read(n)
    else:
        files[path.name] = path.read_bytes()
    out = []
    for name, raw in sorted(files.items()):
        try:
            d = json.loads(raw.decode("utf-8-sig"))
        except Exception:
            continue
        for p in d.get("playlists") or []:
            tracks = []
            for it in p.get("items") or []:
                t = it.get("track") or {}
                if t.get("trackName"):
                    tracks.append({"artist": t.get("artistName"), "title": t["trackName"],
                                   "album": t.get("albumName"),
                                   "spotify": (t.get("trackUri") or "").rsplit(":", 1)[-1] or None})
            key = hashlib.sha1(p.get("name", "").encode()).hexdigest()[:10]
            out.append((f"spx-{key}", p.get("name") or "Untitled", tracks))
        if "YourLibrary" in name and d.get("tracks"):
            out.append(("spx-liked", "Liked Songs", [
                {"artist": t.get("artist"), "title": t.get("track"), "album": t.get("album"),
                 "spotify": (t.get("uri") or "").rsplit(":", 1)[-1] or None}
                for t in d["tracks"] if t.get("track")]))
    return out


# ---------------------------------------------------------------- CSV (Exportify, TuneMyMusic, ...)
_COLS = {"title": ["track name", "title", "track", "name", "song"],
         "artist": ["artist name(s)", "artist name", "artist", "artists"],
         "album": ["album name", "album"],
         "duration": ["duration (ms)", "duration_ms", "duration"],
         "isrc": ["isrc"], "playlist": ["playlist name", "playlist"],
         "spotify": ["track uri", "spotify uri", "uri", "spotify - id", "track id"]}


def read_csv(path: Path) -> list[tuple[str, str, list[dict]]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return []
    heads = {h.lower().strip(): h for h in rows[0].keys() if h}
    col = {k: next((heads[c] for c in cands if c in heads), None) for k, cands in _COLS.items()}
    if not col["title"]:
        log(f"[index] {path.name}: no track/title column, skipped")
        return []
    groups: dict[str, list] = {}
    for r in rows:
        title = (r.get(col["title"]) or "").strip()
        if not title:
            continue
        dur = r.get(col["duration"]) if col["duration"] else None
        try:
            dur = round(float(dur) / (1000 if float(dur) > 10000 else 1)) if dur else None
        except ValueError:
            dur = None
        pl = (r.get(col["playlist"]) if col["playlist"] else None) or path.stem
        groups.setdefault(pl, []).append({
            "artist": (r.get(col["artist"]) or "").replace(";", ", ") if col["artist"] else "",
            "title": title, "album": r.get(col["album"]) if col["album"] else None,
            "duration": dur, "isrc": (r.get(col["isrc"]) or None) if col["isrc"] else None,
            "spotify": ((r.get(col["spotify"]) or "").rsplit(":", 1)[-1] or None) if col["spotify"] else None})
    return [(f"csv-{hashlib.sha1((path.name + pl).encode()).hexdigest()[:10]}", pl, t) for pl, t in groups.items()]
