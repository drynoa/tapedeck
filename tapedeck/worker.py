"""The worker container: restore from the bucket, then sync forever.

Every SYNC_INTERVAL_MINUTES (or right away when the app asks): index → download → tag → lossless
lookups → build → upload → push state. Once a day at NIGHTLY_HOUR: suggestions, levels, the FLAC
wish list and slower backfills. Every step is idempotent and isolated: one failing step is
recorded on the Status page and retried next cycle, the rest carry on.
"""
from __future__ import annotations

import os
import signal
import time
import traceback
from datetime import datetime

from . import build, download, publish, quality, state, suggest, tagging, upgrade
from . import sources as src
from .core import DATA, alert, clear_alert, group_lock, load_config, load_env, log, read_json, write_json

STATUS = DATA / "worker.json"
_stop = False


def _on_term(*_):
    global _stop
    _stop = True
    log("[worker] stopping after the current step")


def _record(step: str, ok: bool, err: str = "", secs: float = 0) -> None:
    st = read_json(STATUS, {})
    s = st.setdefault("steps", {}).setdefault(step, {"fails": 0})
    s["last_run"], s["secs"] = time.time(), round(secs)
    if ok:
        s.update(last_ok=time.time(), fails=0, error="")
        clear_alert(f"step:{step}")
    else:
        s["fails"] = s.get("fails", 0) + 1
        s["error"] = err[-500:]
        if s["fails"] >= 2:     # once is noise (network blip); twice in a row is worth showing
            alert(f"step:{step}", f"'{step}' failed {s['fails']} times in a row: {err.strip().splitlines()[-1][:200]}")
    write_json(STATUS, st)


def run_step(step: str, fn, *args, groups: tuple[str, ...] = (), **kw) -> bool:
    if _stop:
        return False
    t0 = time.time()
    try:
        with group_lock(*(groups or (step,))):
            fn(*args, **kw)
        _record(step, True, secs=time.time() - t0)
        return True
    except BlockingIOError:
        log(f"[worker] {step}: a manual run holds the lock; skipping this cycle")
        return False
    except SystemExit as ex:     # older code paths exit with a message
        _record(step, False, str(ex), time.time() - t0)
    except Exception:
        err = traceback.format_exc()
        log(f"[worker] {step} failed:\n{err}")
        _record(step, False, err, time.time() - t0)
    return False


def startup() -> bool:
    """Self-repair, then bring this volume in line with the bucket."""
    DATA.mkdir(parents=True, exist_ok=True)
    for p in DATA.rglob("*.tmp"):            # half-written files from a crash
        p.unlink(missing_ok=True)
    for p in (DATA / "cache").glob("*.part") if (DATA / "cache").exists() else []:
        p.unlink(missing_ok=True)
    missing = state.env_ok()
    if missing:
        alert("config", f"Missing in .env: {', '.join(missing)}", "error")
        return False
    clear_alert("config")
    try:
        state.pull()
        n = state.restore_media()
        if n:
            log(f"[worker] {n} tracks restored from the bucket")
        clear_alert("bucket")
        return True
    except Exception as ex:
        alert("bucket", f"Can't reach the S3 bucket: {str(ex)[:200]}", "error")
        log(f"[worker] bucket unreachable: {ex}")
        return False


def cycle(cfg: dict) -> None:
    run_step("index", src.cmd_index, cfg, groups=("fetch",))
    run_step("download", download.cmd_download, cfg, groups=("fetch",))
    run_step("tag", tagging.cmd_tag, cfg, limit=cfg.get("tag", {}).get("max_per_cycle", 600))
    if cfg.get("archive", {}).get("enabled"):
        run_step("archive", upgrade.cmd_archive, cfg, limit=cfg["archive"].get("max_per_cycle", 200))
    if cfg.get("upgrade", {}).get("enabled") and load_env().get("SLSKD_URL"):
        run_step("upgrade", upgrade.cmd_upgrade, cfg, limit=cfg["upgrade"].get("max_per_cycle", 100))
    run_step("ingest", publish.cmd_ingest, cfg, groups=("upgrade",))
    run_step("build", build.cmd_build, cfg, groups=("publish",))
    run_step("upload", publish.cmd_upload, cfg, groups=("publish",))
    run_step("push-state", state.push, groups=("state",))


def update_ytdlp() -> None:
    """YouTube changes often; pick up a new yt-dlp, then restart (Docker brings the worker back)."""
    global _stop
    import subprocess
    import sys
    if os.environ.get("YTDLP_AUTO_UPDATE", "1") != "1":
        return
    import yt_dlp.version
    before = yt_dlp.version.__version__
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "-U",
                    "yt-dlp[default]", "bgutil-ytdlp-pot-provider"], check=True, capture_output=True)
    after = subprocess.run([sys.executable, "-c", "import yt_dlp.version as v; print(v.__version__)"],
                           capture_output=True, text=True).stdout.strip()
    if after and after != before:
        log(f"[worker] yt-dlp {before} -> {after}; restarting to load it")
        _stop = True


def _heartbeat() -> None:
    import threading

    def beat():
        while True:
            (DATA / ".heartbeat").touch()
            time.sleep(30)
    threading.Thread(target=beat, daemon=True).start()


def nightly(cfg: dict) -> None:
    run_step("levels", quality.cmd_levels, cfg, groups=("publish",))
    run_step("original-years", tagging.backfill_original, cfg, groups=("tag",))
    if cfg.get("suggest", {}).get("enabled"):
        run_step("suggest", suggest.cmd_suggest, cfg, max_calls=cfg["suggest"].get("max_calls", 1500))
    if cfg.get("upgrade", {}).get("enabled") or cfg.get("archive", {}).get("enabled"):
        run_step("export-wanted", publish.cmd_export_wanted, cfg, groups=("upgrade",))
    run_step("push-state", state.push, groups=("state",))
    run_step("update-yt-dlp", update_ytdlp, groups=("fetch",))


def main() -> None:
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    log("[worker] starting")
    DATA.mkdir(parents=True, exist_ok=True)
    _heartbeat()
    wake = DATA / ".wake"
    ready = False
    while not _stop:
        cfg = load_config()
        w = cfg.get("worker", {})
        if not ready:
            ready = startup()
        leased = False
        if ready:
            try:
                leased = state.take_lease(stale_minutes=max(3 * w.get("sync_interval_minutes", 60), 30))
            except Exception as ex:
                alert("bucket", f"Can't reach the S3 bucket: {str(ex)[:200]}", "error")
        if leased:
            st = read_json(STATUS, {})
            st["cycle_started"] = time.time()
            write_json(STATUS, st)
            cycle(cfg)
            today = datetime.now().strftime("%Y-%m-%d")
            if datetime.now().hour >= w.get("nightly_hour", 3) and st.get("nightly") != today:
                nightly(cfg)
                st = read_json(STATUS, {})
                st["nightly"] = today
                write_json(STATUS, st)
            st = read_json(STATUS, {})
            st["cycle_finished"] = time.time()
            write_json(STATUS, st)
        interval = w.get("sync_interval_minutes", 60) * 60 if leased else 300
        st = read_json(STATUS, {})
        st["next_cycle"] = time.time() + interval
        write_json(STATUS, st)
        t_end = time.time() + interval
        while not _stop and time.time() < t_end:
            if wake.exists():
                wake.unlink(missing_ok=True)
                log("[worker] sync requested from the app")
                break
            time.sleep(5)
    if ready:
        run_step("push-state", state.push, groups=("state",))
        state.release_lease()
    log("[worker] stopped")


if __name__ == "__main__":
    main()
