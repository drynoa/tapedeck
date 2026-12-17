"""tapedeck: publish."""
from __future__ import annotations


import subprocess
import time
from datetime import datetime, timezone


from .core import (LIBRARY, LOGFILE, MANIFEST, META, load_env, log, progress, rclone_env, read_json, write_json)
from . import tagging
from . import upgrade
from . import state as remote

def cmd_export_wanted(cfg: dict, limit: int | None = None):
    """Publish the FLAC wish list (.tapedeck/wanted.csv) for helpers that fill .tapedeck/inbox/."""
    import csv
    state = read_json(upgrade.UPG_STATE, {})
    manifest = read_json(MANIFEST, {"playlists": {}})
    themed = [t["id"] for p in manifest["playlists"].values() if p["kind"] == "themed"
              for t in p["tracks"]]
    rows = upgrade._upgrade_rows(cfg, state, themed)
    if limit:
        rows = rows[:limit]
    upgrade.UPG_WORK.mkdir(parents=True, exist_ok=True)
    out = upgrade.UPG_WORK / "wanted.csv"
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "artist", "title", "album", "length"])
        w.writeheader()
        w.writerows(rows)
    env, _, base = remote._remote()
    subprocess.run(["rclone", "copyto", str(out), f"{base}/wanted.csv"],
                   env=env, check=True, stderr=subprocess.DEVNULL)
    log(f"[export-wanted] {len(rows)} tracks -> {base.split(':', 1)[1]}/wanted.csv")


def cmd_ingest(cfg: dict):
    """Adopt <video id>.flac files dropped in .tapedeck/inbox/ after verifying them."""
    import shutil
    u = cfg.get("upgrade", {})
    env, _, base = remote._remote()
    inbox = upgrade.UPG_WORK / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    subprocess.run(["rclone", "move", f"{base}/inbox", str(inbox),
                    "--include", "*.flac"], env=env, check=True, stderr=subprocess.DEVNULL)
    state = read_json(upgrade.UPG_STATE, {})
    files = sorted(inbox.glob("*.flac"))
    stats = {"found": 0, "not_found": 0, "suspect": 0, "failed": 0}
    if files:
        log(f"[ingest] {len(files)} FLACs in inbox")
    for i, f in enumerate(files):
        vid = f.stem
        m = read_json(META / f"{vid}.json", None)
        progress("ingest", i, len(files), **stats, current=f.name)
        if not m:
            log(f"[ingest] {f.name}: unknown video id, kept in {inbox}")
            stats["failed"] += 1
            continue
        ok, info = upgrade._accept_flac(f, {"length": int(m.get("duration") or 0)}, u)
        if ok:
            upgrade.UPGRADES.mkdir(parents=True, exist_ok=True)
            shutil.move(f, upgrade.UPGRADES / f"{vid}.flac")
            m["upgraded"] = datetime.now(timezone.utc).isoformat()
            m["upgrade_source"] = "inbox"
            write_json(META / f"{vid}.json", m)
            tagging.apply_tags(vid, cfg)
            state[vid] = {"status": "upgraded", "source": "inbox",
                          "checked": time.time(), **info}
            stats["found"] += 1
            stats["suspect"] += bool(info.get("suspect"))
            log(f"[ingest] OK {vid} {m.get('artist')} - {m.get('title')} ({info.get('bits')}bit/"
                f"{info.get('rate')}Hz, hf {info.get('hf_db')} dB"
                f"{', SUSPECT' if info.get('suspect') else ''})")
        else:
            f.unlink()
            state[vid] = {"status": "rejected", "checked": time.time(), **info}
            stats["not_found"] += 1
            log(f"[ingest] rejected {vid}: {info.get('reason')}")
        write_json(upgrade.UPG_STATE, state)
    progress("ingest", len(files), len(files), **stats, finished=True)
    log(f"[ingest] done: {stats}")


def cmd_upload(cfg: dict, dry_run: bool = False):
    u = cfg.get("upload", {})
    e = load_env()
    env, _ = rclone_env()
    bucket, prefix = e["S3_BUCKET"], u.get("prefix", "music").strip("/")
    dest = f"tapedeck:{bucket}/{prefix}" if prefix else f"tapedeck:{bucket}"
    mode = u.get("delete_mode", "trash")
    if not dry_run and not remote.safe_to_upload():
        log("[upload] held back (see Status page)")
        return
    cmd = ["rclone", "sync" if mode != "keep" else "copy", str(LIBRARY), dest,
           "--exclude", "/.tapedeck/**", "--exclude", "/_trash/**", "--fast-list", "--transfers", str(u.get("transfers", 8)),
           "--stats", "30s", "--stats-one-line", "-v"]
    if mode == "trash":
        trash = u.get("trash_prefix", "_trash").strip("/")
        cmd += ["--backup-dir", f"tapedeck:{bucket}/{trash}/{time.strftime('%Y%m%d-%H%M%S')}"]
    if dry_run:
        cmd.append("--dry-run")
    log(f"[upload] {' '.join(cmd[:4])} ({mode})")
    progress("upload", 0, 0, current=dest)
    with open(LOGFILE, "a") as lf:  # rclone's -v stats go to the log for the dashboard
        subprocess.run(cmd, env=env, check=True, stderr=lf)
    progress("upload", 1, 1, finished=True)
