"""tapedeck: a self-hosted music library built from YouTube and Spotify playlists.

  tapedeck worker            restore from the bucket, then sync forever (the worker container)
  tapedeck sync              one full cycle now
  tapedeck index|download|tag|archive|upgrade|ingest|build|upload|levels|suggest|export-wanted
  tapedeck spotify-login     connect a Spotify account (once)
  tapedeck sources [add URL [--mode folder|index_only] | remove ID]
  tapedeck restore           pull state + copy missing audio back from the bucket
  tapedeck status            what is indexed / downloaded / failing
"""
from __future__ import annotations

import argparse
import sys
import time

from . import build, dashboard, download, publish, quality, state, suggest, tagging, upgrade, worker
from . import sources as src
from .core import ALERTS, group_lock, load_config, load_sources, read_json, save_sources
from .sources import spotify

GROUPS = {"index": ("fetch",), "download": ("fetch",), "tag": ("tag",), "upgrade": ("upgrade",),
          "archive": ("archive",), "export-wanted": ("upgrade",), "ingest": ("upgrade",),
          "levels": ("publish",), "suggest": ("suggest",), "build": ("publish",),
          "upload": ("publish",), "restore": ("state",),
          "sync": ("fetch", "tag", "publish", "state")}


def main():
    ap = argparse.ArgumentParser(prog="tapedeck", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=sorted([*GROUPS, "worker", "spotify-login", "sources",
                                               "status", "dashboard"]))
    ap.add_argument("args", nargs="*", help="tag: video ids; sources: add URL | remove ID")
    ap.add_argument("--retag", action="store_true", help="tag: re-match everything")
    ap.add_argument("--labels", action="store_true", help="tag: fetch label + catalogue numbers")
    ap.add_argument("--original", action="store_true", help="tag: backfill first-release years")
    ap.add_argument("--limit", type=int, help="cap the number of items/calls this run")
    ap.add_argument("--mode", choices=src.MODES, default="auto", help="sources add: folder rule")
    ap.add_argument("--dry-run", action="store_true", help="upload: show what would change")
    ap.add_argument("--json", action="store_true", help="dashboard: print state as JSON")
    a = ap.parse_args()
    if a.command == "worker":
        return worker.main()
    if a.command == "spotify-login":
        return spotify.login()
    cfg = load_config()
    if a.command == "sources":
        d = load_sources(cfg)
        if a.args[:1] == ["add"] and len(a.args) == 2:
            d["sources"].append({"id": f"s{int(time.time() * 1000)}", "url": a.args[1],
                                 "mode": a.mode, "added": time.time()})
            save_sources(d)
        elif a.args[:1] == ["remove"] and len(a.args) == 2:
            d["sources"] = [s for s in d["sources"] if s["id"] != a.args[1]]
            save_sources(d)
        for s in d["sources"]:
            print(f"{s['id']:<16} {s.get('mode', 'auto'):<11} {s['url']}")
        return
    if a.command == "status":
        dashboard.cmd_status(cfg)
        for k, v in read_json(ALERTS, {}).items():
            print(f"! {v['text']}")
        return
    if a.command == "dashboard":
        return dashboard.cmd_dashboard(cfg, once=True, as_json=a.json)
    try:
        with group_lock(*GROUPS[a.command]):
            run(a, cfg)
    except BlockingIOError:
        sys.exit("The worker is busy with that right now; try again in a bit "
                 "(or ask for a sync from the app).")


def run(a, cfg):
    c = a.command
    if c == "index":
        src.cmd_index(cfg)
    elif c == "download":
        download.cmd_download(cfg)
    elif c == "tag":
        if a.labels:
            tagging.backfill_labels(cfg)
        if a.original:
            tagging.backfill_original(cfg)
        else:
            tagging.cmd_tag(cfg, retag=a.retag, ids=a.args or None, limit=a.limit)
    elif c == "upgrade":
        upgrade.cmd_upgrade(cfg, limit=a.limit)
    elif c == "archive":
        upgrade.cmd_archive(cfg, limit=a.limit)
    elif c == "levels":
        quality.cmd_levels(cfg, limit=a.limit)
    elif c == "suggest":
        suggest.cmd_suggest(cfg, max_calls=a.limit)
    elif c == "export-wanted":
        publish.cmd_export_wanted(cfg, limit=a.limit)
    elif c == "ingest":
        publish.cmd_ingest(cfg)
    elif c == "build":
        build.cmd_build(cfg)
    elif c == "upload":
        publish.cmd_upload(cfg, a.dry_run)
    elif c == "restore":
        state.pull()
        state.restore_media()
    elif c == "sync":
        src.cmd_index(cfg)
        download.cmd_download(cfg)
        tagging.cmd_tag(cfg)
        build.cmd_build(cfg)
        publish.cmd_upload(cfg, a.dry_run)
        state.push()


if __name__ == "__main__":
    main()
