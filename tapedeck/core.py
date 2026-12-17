"""tapedeck: core."""
from __future__ import annotations


import json
import os
import re
import sys
import threading
import time
import tomllib
from pathlib import Path



# Everything lives under DATA (a Docker volume); settings come from the environment (.env)
# and an optional TOML file. Nothing here assumes a particular account or channel.
DATA = Path(os.environ.get("TAPEDECK_DATA", "/data"))
CONFIG = Path(os.environ.get("TAPEDECK_CONFIG", "/config/config.toml"))
DROP_DIR = Path(os.environ.get("TAPEDECK_IMPORT", "/import"))     # optional drop folder for zips/CSVs
ROOT = CONFIG.parent
CACHE = DATA / "cache"          # <id>.<ext> audio files (source of truth)
META = DATA / "meta"            # <id>.json  parsed tags per track
LIBRARY = DATA / "library"      # hardlinked tree that gets uploaded
MANIFEST = DATA / "manifest.json"
FAILED = DATA / "failed.json"
IMPORTS = DATA / "imports"      # uploaded Spotify export zips / CSVs (kept, synced to S3)
SOURCES = DATA / "sources.json" # sources added in the app
ALERTS = DATA / "alerts.json"   # problems shown on the Status page
AUDIO_EXTS = {".opus", ".m4a", ".ogg", ".webm", ".mp3", ".flac"}
UNAVAILABLE_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}
PERMANENT_ERRORS = re.compile(
    r"private video|video unavailable|has been removed|account associated .* terminated|"
    r"copyright|not available in your country|members-only|join this channel|"
    r"confirm your age", re.I)   # age-restricted needs cookies (download.cookies_file)
MAX_ATTEMPTS = 3
BOT_ERRORS = re.compile(r"not a bot|HTTP Error 429|too many requests|rate.?limit", re.I)


_print_lock = threading.Lock()


LOGFILE = DATA / "sync.log"
PROGRESS_DIR = DATA / "progress"      # one <phase>.json per phase, phases can run in parallel


def log(*a):
    line = " ".join([time.strftime("%Y-%m-%d %H:%M:%S"), *map(str, a)])
    with _print_lock:
        print(line, flush=True)
        DATA.mkdir(parents=True, exist_ok=True)
        try:
            if LOGFILE.stat().st_size > 20 * 2 ** 20:      # keep one old copy
                LOGFILE.replace(LOGFILE.with_name("sync.log.1"))
        except FileNotFoundError:
            pass
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")


_progress_lock = threading.Lock()


def progress(phase: str, done: int = 0, total: int = 0, **extra):
    """Snapshot for `dashboard`; never lets a dashboard write break the real work."""
    try:
        with _progress_lock:
            _progress(phase, done, total, **extra)
    except Exception as ex:
        print("progress write failed:", ex, file=sys.stderr)


def _progress(phase: str, done: int = 0, total: int = 0, **extra):
    state = {"phase": phase, "done": done, "total": total, "pid": os.getpid(),
             "updated": time.time(), **extra}
    f = PROGRESS_DIR / f"{phase}.json"
    prev = read_json(f, {})
    if prev.get("pid") != os.getpid() or prev.get("finished"):
        state["phase_started"] = time.time()
    else:
        state["phase_started"] = prev.get("phase_started", time.time())
    write_json(f, state)


DEFAULTS: dict = {
    "source": {
        "urls": [],                    # YouTube channel/playlist URLs, spotify:me, spotify:liked, Spotify playlist URLs
        "skip_playlists": [],          # titles or IDs to ignore
        "index_only_patterns": [],     # regexes: playlists that are indexed but not downloaded
        "force_folder": [], "force_index_only": [],
        "unthemed_folder": "_Other", "playlist_folder": "_playlists",
    },
    "download": {"workers": 2, "sleep_requests": 1, "index_sleep_requests": 0,
                 "sleep_interval": 2, "max_sleep_interval": 6, "cooldown_minutes": 30,
                 "download_unthemed": False, "format": "bestaudio/best", "cookies_file": "",
                 "max_duration_minutes": 20},
    "tag": {"workers": 4, "max_per_cycle": 600},
    "resolve": {"duration_tolerance": 5, "search_results": 5, "retry_days": 14,
                "max_per_run": 400},
    "upload": {"prefix": "music", "delete_mode": "trash", "trash_prefix": "_trash", "transfers": 8},
    "build": {"prefer_flac": True},
    "upgrade": {"enabled": False, "workers": 1, "max_sources": 3, "max_wait_minutes": 15,
                "formats": ["flac"], "length_tolerance": 5, "max_duration_minutes": 20,
                "retry_not_found_days": 30, "suspect_hf_db": -55, "reject_suspect": False,
                "max_per_cycle": 100},
    "archive": {"enabled": True, "workers": 2, "length_tolerance": 10, "retry_days": 60,
                "max_per_cycle": 200},
    "suggest": {"enabled": True, "min_tracks": 50, "skip": [], "max_calls": 1500},
    "worker": {"sync_interval_minutes": 60, "nightly_hour": 3},
}

# .env / environment overrides for the common settings
# (SOURCES: space- or comma-separated; patterns and titles: comma-separated)
ENV_MAP = {
    "SOURCES": ("source", "urls", "list"),
    "INDEX_ONLY_PATTERNS": ("source", "index_only_patterns", "clist"),
    "SKIP_PLAYLISTS": ("source", "skip_playlists", "clist"),
    "S3_PREFIX": ("upload", "prefix", "str"),
    "S3_TRASH_PREFIX": ("upload", "trash_prefix", "str"),
    "DOWNLOAD_WORKERS": ("download", "workers", "int"),
    "SYNC_INTERVAL_MINUTES": ("worker", "sync_interval_minutes", "int"),
    "NIGHTLY_HOUR": ("worker", "nightly_hour", "int"),
    "FLAC_UPGRADES": ("upgrade", "enabled", "bool"),
    "ARCHIVE_LOOKUPS": ("archive", "enabled", "bool"),
    "SUGGESTIONS": ("suggest", "enabled", "bool"),
}


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return out


def load_config() -> dict:
    cfg = DEFAULTS
    if CONFIG.exists():
        with open(CONFIG, "rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    env = load_env()
    for var, (sec, key, typ) in ENV_MAP.items():
        v = env.get(var)
        if v is None or v == "":
            continue
        if typ == "list":
            v = [x for x in re.split(r"[\s,]+", v) if x]
        elif typ == "clist":
            v = [x.strip() for x in v.split(",") if x.strip()]
        elif typ == "int":
            v = int(v)
        elif typ == "bool":
            v = v.strip().lower() in ("1", "true", "yes", "on")
        cfg = _merge(cfg, {sec: {key: v}})
    return cfg


def read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default


def write_json(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(p)


def ydl_base_opts(cfg: dict) -> dict:
    d = cfg.get("download", {})
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ignoreerrors": False,
        "retries": 10,
        "fragment_retries": 10,
        "sleep_interval_requests": d.get("sleep_requests", 1),
        "js_runtimes": {"deno": {}, "node": {}},     # deno in the image; node where installed
    }
    pot = load_env().get("POT_PROVIDER_URL")       # bgutil PO-token provider (compose service)
    if pot:
        opts["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [pot]}}
    if d.get("cookies_file"):
        opts["cookiefile"] = str((ROOT / d["cookies_file"]).resolve())
    return opts


# ------------------------------------------------------------- environment
def load_env() -> dict:
    """Process environment (Docker passes .env in), plus a local .env when run outside Docker."""
    env = {}
    f = Path(os.environ.get("TAPEDECK_ENV_FILE", ".env"))
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("\'\"")
    return env | {k: v for k, v in os.environ.items()}


def rclone_env() -> tuple[dict, str]:
    e = load_env()
    need = ["S3_ENDPOINT", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_BUCKET"]
    missing = [k for k in need if not e.get(k)]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)} (see .env.example)")
    return os.environ | {
        "RCLONE_CONFIG_TAPEDECK_TYPE": "s3",
        "RCLONE_CONFIG_TAPEDECK_PROVIDER": e.get("S3_PROVIDER", "Other"),
        "RCLONE_CONFIG_TAPEDECK_ENDPOINT": e["S3_ENDPOINT"],
        "RCLONE_CONFIG_TAPEDECK_REGION": e.get("S3_REGION", ""),
        "RCLONE_CONFIG_TAPEDECK_ACCESS_KEY_ID": e["S3_ACCESS_KEY_ID"],
        "RCLONE_CONFIG_TAPEDECK_SECRET_ACCESS_KEY": e["S3_SECRET_ACCESS_KEY"],
        "RCLONE_CONFIG_TAPEDECK_NO_CHECK_BUCKET": "true",
    }, e["S3_BUCKET"]


# ------------------------------------------------------------- alerts (Status page)
_alert_lock = threading.Lock()


def alert(key: str, text: str, level: str = "warn") -> None:
    with _alert_lock:
        a = read_json(ALERTS, {})
        if a.get(key, {}).get("text") != text:
            a[key] = {"text": text, "level": level, "since": time.time()}
            write_json(ALERTS, a)


def clear_alert(key: str) -> None:
    with _alert_lock:
        a = read_json(ALERTS, {})
        if key in a:
            del a[key]
            write_json(ALERTS, a)


# ------------------------------------------------------------- sources (managed in the app)
def load_sources(cfg: dict | None = None) -> dict:
    """{'sources': [{id, url, mode}], 'playlists': {pid: folder|index_only|skip}}.
    The first time, SOURCES from .env seeds the list; after that the app owns it."""
    d = read_json(SOURCES, None)
    if d is None:
        cfg = cfg or load_config()
        d = {"sources": [{"id": f"s{i}", "url": u, "mode": "auto", "added": time.time()}
                         for i, u in enumerate(cfg.get("source", {}).get("urls", []), 1)],
             "playlists": {}}
        if d["sources"]:
            write_json(SOURCES, d)
    d.setdefault("sources", [])
    d.setdefault("playlists", {})
    return d


def save_sources(d: dict) -> None:
    write_json(SOURCES, d)


# ------------------------------------------------------------- locks
class group_lock:
    """Exclusive per-group file locks, so a manual command and the worker never collide.
    Raises BlockingIOError if a group is already held (the kernel frees locks of dead processes)."""

    def __init__(self, *groups: str):
        self.groups, self.files = groups, []

    def __enter__(self):
        import fcntl
        DATA.mkdir(parents=True, exist_ok=True)
        for g in self.groups:
            f = open(DATA / f".lock-{g}", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                f.close()
                self.__exit__()
                raise
            self.files.append(f)
        return self

    def __exit__(self, *exc):
        for f in self.files:
            f.close()
        self.files = []
