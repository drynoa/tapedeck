"""The S3 bucket is the source of truth; the local volume is a cache.

Layout in the bucket (prefix = S3_PREFIX, default "music"):
  <prefix>/...                  the library: folders, playlists (.m3u8), _covers/, _catalog.json
  <prefix>/.tapedeck/state/     index, tags, sources, Spotify login, caches, feedback (this module)
  <prefix>/.tapedeck/lease.json which deployment is currently writing
  <prefix>/.tapedeck/inbox/     drop <video id>.flac here to supply a lossless copy yourself

A fresh deployment pulls the state, then copies the audio it lacks back from the library instead
of downloading it again, so moving hosts only needs the .env and the bucket.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import uuid

from .core import (AUDIO_EXTS, CACHE, DATA, LIBRARY, alert, clear_alert, load_config, load_env, log,
                   rclone_env, read_json)

# kept out of the bucket: audio (lives in the library), host-specific or transient files
EXCLUDE = ["cache/**", "library/**", "upgrades/**", "upgrade/**", "covers/**", "progress/**",
           "restore/**", "slskd/**", "*.tmp", ".lock-*", ".wake", "sync.log*", "cooldown.json",
           "alerts.json", "worker.json", "manifest.partial.json", "host_id", "*.out", ".heartbeat",
           "spotify_pending.json", "lease.json.tmp", "imports/*.part"]
HOST_ID = DATA / "host_id"


def _remote() -> tuple[dict, str, str]:
    env, bucket = rclone_env()
    prefix = load_config().get("upload", {}).get("prefix", "music").strip("/")
    lib = f"tapedeck:{bucket}/{prefix}" if prefix else f"tapedeck:{bucket}"
    return env, lib, f"{lib}/.tapedeck"


def _rclone(args: list[str], env: dict, capture: bool = False, check: bool = True):
    r = subprocess.run(["rclone", *args], env=env, text=True,
                       stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                       stderr=subprocess.PIPE)
    if check and r.returncode != 0:
        raise RuntimeError(f"rclone {args[0]} failed: {r.stderr.strip()[-300:]}")
    return r


def _filters() -> list[str]:
    out = []
    for e in EXCLUDE:
        out += ["--exclude", e]
    return out


def host_id() -> str:
    if not HOST_ID.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        HOST_ID.write_text(f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}")
    return HOST_ID.read_text().strip()


# ---------------------------------------------------------------- lease (one writer per bucket)
def take_lease(stale_minutes: int) -> bool:
    """True if this deployment may write. Another one counts as alive while its lease is fresh."""
    env, _, base = _remote()
    r = _rclone(["cat", f"{base}/lease.json"], env, capture=True, check=False)
    me = host_id()
    try:
        cur = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    except ValueError:
        cur = {}
    if cur.get("host") and cur["host"] != me and time.time() - cur.get("beat", 0) < stale_minutes * 60 \
            and os.environ.get("TAPEDECK_TAKE_OVER") != "1":
        alert("lease", f"Another deployment ({cur['host']}) is writing to this bucket; this one is "
              f"paused until its lease goes stale ({stale_minutes} min without a heartbeat).", "error")
        return False
    tmp = DATA / "lease.json.tmp"
    tmp.write_text(json.dumps({"host": me, "beat": time.time()}))
    _rclone(["copyto", str(tmp), f"{base}/lease.json"], env)
    tmp.unlink(missing_ok=True)
    clear_alert("lease")
    return True


def release_lease() -> None:
    """On a clean shutdown, so a new deployment can take over straight away."""
    try:
        env, _, base = _remote()
        r = _rclone(["cat", f"{base}/lease.json"], env, capture=True, check=False)
        if r.returncode == 0 and json.loads(r.stdout or "{}").get("host") == host_id():
            _rclone(["deletefile", f"{base}/lease.json"], env, check=False)
    except Exception:
        pass


# ---------------------------------------------------------------- state
def pull() -> None:
    """Bring down state that is newer in the bucket (all of it on a fresh volume)."""
    env, _, base = _remote()
    t0 = time.time()
    _rclone(["copy", f"{base}/state", str(DATA), "--update", "--fast-list", "--transfers", "16",
             *_filters()], env)
    log(f"[state] pulled from the bucket in {time.time() - t0:.0f}s")


def push() -> None:
    env, _, base = _remote()
    _rclone(["sync", str(DATA), f"{base}/state", "--fast-list", "--transfers", "16", *_filters()], env)


# ---------------------------------------------------------------- audio
def remote_catalog() -> dict:
    env, lib, _ = _remote()
    r = _rclone(["cat", f"{lib}/_catalog.json"], env, capture=True, check=False)
    try:
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    except ValueError:
        return {}


def local_audio_ids() -> set[str]:
    ids = set()
    for d in (CACHE, DATA / "upgrades"):
        if d.exists():
            ids |= {p.stem for p in d.iterdir() if p.suffix in AUDIO_EXTS}
    return ids


def restore_media(cat: dict | None = None) -> int:
    """Copy tracks the bucket has but this volume doesn't (new host, lost volume) back into the
    cache, so nothing is downloaded from YouTube twice. Returns the number restored."""
    cat = cat if cat is not None else remote_catalog()
    tracks = cat.get("tracks") or {}
    have = local_audio_ids()
    want = {vid: t for vid, t in tracks.items() if vid not in have and t.get("path")}
    if not want:
        return 0
    env, lib, _ = _remote()
    stage = DATA / "restore"
    stage.mkdir(parents=True, exist_ok=True)
    files = stage / "files.txt"
    names = [t["path"] for t in want.values()]
    names += [f"_covers/{vid}.jpg" for vid, t in want.items() if t.get("cover")]
    files.write_text("\n".join(names) + "\n")
    log(f"[state] restoring {len(want)} tracks from the bucket")
    _rclone(["copy", lib, str(stage / "files"), "--files-from", str(files), "--transfers", "8",
             "--fast-list"], env, check=False)
    n = 0
    for vid, t in want.items():
        src = stage / "files" / t["path"]
        if not src.exists():
            continue
        dst = (DATA / "upgrades" / f"{vid}.flac") if src.suffix == ".flac" else CACHE / f"{vid}{src.suffix}"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(src, dst)
        cov = stage / "files" / "_covers" / f"{vid}.jpg"
        if cov.exists():
            (DATA / "covers").mkdir(parents=True, exist_ok=True)
            shutil.move(cov, DATA / "covers" / f"{vid}.jpg")
        n += 1
    shutil.rmtree(stage, ignore_errors=True)
    log(f"[state] restored {n} tracks")
    return n


def safe_to_upload() -> bool:
    """Never let a half-empty volume mirror its emptiness onto the bucket."""
    cat = remote_catalog()
    remote = len(cat.get("tracks") or {})
    local = read_json(LIBRARY / "_catalog.json", {}).get("tracks") or {}
    if remote >= 20 and len(local) < 0.8 * remote and not os.environ.get("TAPEDECK_ALLOW_SHRINK"):
        alert("shrink", f"Upload held back: the bucket lists {remote} tracks but this volume only "
              f"{len(local)}. Restoring should fix this; if the library really shrank, set "
              "TAPEDECK_ALLOW_SHRINK=1 once.", "error")
        return False
    clear_alert("shrink")
    return True


def wake() -> None:
    """Ask the worker for a sync now (used by the web app)."""
    (DATA / ".wake").touch()


def env_ok() -> list[str]:
    e = load_env()
    return [k for k in ("S3_ENDPOINT", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_BUCKET")
            if not e.get(k)]
