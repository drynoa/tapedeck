"""tapedeck: dashboard."""
from __future__ import annotations


import json
import os
import sys
import time


from .core import (AUDIO_EXTS, CACHE, DATA, FAILED, LIBRARY, LOGFILE, MANIFEST, PROGRESS_DIR, read_json)
from . import upgrade

# ----------------------------------------------------------------- dashboard
def _bar(done: int, total: int, width: int = 40) -> str:
    frac = done / total if total else 0
    n = int(frac * width)
    return f"[{'#' * n}{'.' * (width - n)}] {done}/{total} {frac * 100:5.1f}%"


def _dur(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m" if sec >= 3600 else f"{sec // 60}m{sec % 60:02d}s"


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def dashboard_data() -> dict:
    """Structured version of the dashboard (for the web Status page)."""
    order = ["index", "download", "video", "tag", "upgrade", "archive", "ingest", "build",
             "upload"]
    now = time.time()
    phases = []
    for f in PROGRESS_DIR.glob("*.json"):
        st = read_json(f, {})
        if not st.get("phase"):
            continue
        running = _alive(st.get("pid")) and not st.get("finished")
        el = now - st.get("phase_started", now)
        rate = st["done"] / el * 60 if running and st.get("done") and el > 0 else None
        phases.append({
            "phase": st["phase"],
            "state": "running" if running else ("done" if st.get("finished") else "stopped"),
            "done": st.get("done", 0), "total": st.get("total", 0),
            "updated": st.get("updated"), "elapsed": el if running else None,
            "per_min": rate,
            "eta": (st["total"] - st["done"]) / rate * 60 if rate else None,
            "current": st.get("current") if running else None,
            "stats": {k: st[k] for k in ("ok", "failed", "matched", "unmatched", "found",
                                         "not_found", "suspect") if k in st}})
    phases.sort(key=lambda x: order.index(x["phase"]) if x["phase"] in order else 99)
    out = {"time": now, "phases": phases}
    m = read_json(MANIFEST, None)
    if m:
        pls = m["playlists"]
        have = {q.stem for q in CACHE.glob("*") if q.suffix in AUDIO_EXTS}
        allids = {t["id"] for q in pls.values() for t in q["tracks"]}
        themed = {t["id"] for q in pls.values() if q["kind"] == "themed" for t in q["tracks"]}
        failed = read_json(FAILED, {})
        out["library"] = {
            "playlists": len(pls), "themed_playlists": sum(q["kind"] == "themed" for q in pls.values()),
            "tracks": len(allids), "downloaded": len(allids & have),
            "themed_tracks": len(themed), "themed_downloaded": len(themed & have),
            "cached_bytes": sum(q.stat().st_size for q in CACHE.glob("*")),
            "flac": len(list(upgrade.UPGRADES.glob("*.flac"))) if upgrade.UPGRADES.exists() else 0,
            "failed": len(failed),
            "failed_permanent": sum(1 for f in failed.values() if f.get("permanent"))}
    cat = read_json(LIBRARY / "_catalog.json", None)
    if cat:
        out["site"] = {"tracks": len(cat.get("tracks", {})), "built": cat.get("generated")}
    tail = []
    if LOGFILE.exists():
        with open(LOGFILE, "rb") as f:
            f.seek(max(0, f.seek(0, 2) - 8000))
            tail = f.read().decode(errors="replace").splitlines()[-12:]
    out["log"] = tail
    cron = DATA / "cron.log"
    if cron.exists():
        runs = [ln[4:] for ln in cron.read_text(errors="replace").splitlines() if ln.startswith("=== ")]
        out["cron_last"] = runs[-1] if runs else None
    return out


def cmd_dashboard(cfg: dict, interval: float = 2.0, once: bool = False, as_json: bool = False):
    import shutil
    if as_json:
        print(json.dumps(dashboard_data(), ensure_ascii=False))
        return
    if not sys.stdout.isatty():
        once = True
    if not once:  # alternate screen + hidden cursor, like top/htop
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            cols, rows = shutil.get_terminal_size((100, 30))
            out = [f"tapedeck  {time.strftime('%H:%M:%S')}   (Ctrl-C to quit)", ""]
            order = ["index", "download", "video", "tag", "upgrade", "archive", "ingest", "build",
                     "upload"]
            states = [read_json(f, {}) for f in PROGRESS_DIR.glob("*.json")]
            legacy = read_json(DATA / "progress.json", {})   # from pre-split versions
            if legacy and _alive(legacy.get("pid")) and not legacy.get("finished") \
                    and not any(st.get("phase") == legacy["phase"] for st in states):
                states.append(legacy)
            states.sort(key=lambda st: order.index(st["phase"]) if st.get("phase") in order else 99)
            for p in states:
                if not p.get("phase"):
                    continue
                running = _alive(p.get("pid")) and not p.get("finished")
                state = "running" if running else ("done" if p.get("finished") else "stopped")
                ago = _dur(time.time() - p.get("updated", time.time()))
                out.append(f"{p['phase']:<9}[{state}]" + ("" if running else f" {ago} ago"))
                if p.get("total"):
                    out.append("  " + _bar(p["done"], p["total"]))
                    el = time.time() - p.get("phase_started", time.time())
                    if p["done"] and running and el > 0:
                        eta = el / p["done"] * (p["total"] - p["done"])
                        out.append(f"  elapsed {_dur(el)}, {p['done'] / el * 60:.1f}/min, "
                                   f"ETA {_dur(eta)}")
                extra = {k: p[k] for k in ("ok", "failed", "matched", "unmatched", "found",
                                           "not_found", "suspect") if k in p}
                if extra:
                    out.append("  this run: " + ", ".join(f"{v} {k.replace('_', ' ')}"
                                                         for k, v in extra.items()))
                if p.get("current") and running:
                    out.append(f"  now: {str(p['current'])[:cols - 8]}")
            m = read_json(MANIFEST, None)
            if m:
                pls = m["playlists"]
                ids = {t["id"] for q in pls.values() for t in q["tracks"]}
                have = {q.stem for q in CACHE.glob("*") if q.suffix in AUDIO_EXTS}
                failed = read_json(FAILED, {})
                perm = sum(1 for f in failed.values() if f.get("permanent"))
                th = sum(1 for q in pls.values() if q["kind"] == "themed")
                size = sum(q.stat().st_size for q in CACHE.glob("*")) / 2**30
                out += ["", f"library: {len(pls)} playlists ({th} themed), "
                        f"{len(ids)} unique tracks, {size:.2f} GiB cached",
                        "  overall " + _bar(len(ids & have), len(ids)),
                        f"  failed {len(failed)} ({perm} permanent: private/removed/blocked)"]
            out += ["", "recent log:"]
            if LOGFILE.exists():
                with open(LOGFILE, "rb") as f:
                    f.seek(max(0, f.seek(0, 2) - 20000))
                    tail = f.read().decode(errors="replace").splitlines()
                room = max(3, rows - len(out) - 1)
                out += ["  " + ln[:cols - 3] for ln in tail[-room:]]
            if once:
                sys.stdout.write("\n".join(out) + "\n")
                return
            out = [ln[:cols - 1] for ln in out][:rows - 1]  # never wrap or scroll
            sys.stdout.write("\x1b[H" + "\x1b[K\n".join(out) + "\x1b[K\x1b[J")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        if not once:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


# -------------------------------------------------------------------- status
def cmd_status(cfg: dict):
    m = read_json(MANIFEST, None)
    if not m:
        print("not indexed yet")
        return
    pls = m["playlists"]
    ids = {t["id"] for p in pls.values() for t in p["tracks"]}
    have = {p.stem for p in CACHE.glob("*") if p.suffix in AUDIO_EXTS}
    failed = read_json(FAILED, {})
    perm = sum(1 for f in failed.values() if f.get("permanent"))
    th = sum(1 for p in pls.values() if p["kind"] == "themed")
    print(f"indexed {m['updated']}: {len(pls)} playlists ({th} themed), {len(ids)} unique tracks")
    print(f"downloaded {len(ids & have)}, failed {len(failed)} ({perm} permanent), "
          f"pending {len(ids - have - set(failed))}")
    print("unthemed:", ", ".join(p["title"] for p in pls.values() if p["kind"] != "themed"))
