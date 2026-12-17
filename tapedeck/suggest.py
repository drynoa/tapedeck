"""tapedeck: suggest."""
from __future__ import annotations


import collections
import re
from datetime import datetime, timezone


from .core import (DATA, MANIFEST, META, log, progress, read_json, write_json)
from . import tagging

# ------------------------------------------------------------------ suggest
# New music for the big themed playlists . Every suggestion is music logged
# nowhere in the program: not in any folder playlist and not in an index-only one (which the owner has
# already listened to). Sources, all from MusicBrainz and all seeded by single theme tracks:
#   flip     the other side of singles / the rest of EPs already in the theme
#   version  other recordings of a song already in the theme (work IDs, never title matches),
#            the earliest marked as the original
#   members  bands that share members with a theme artist
# Artists heard repeatedly in index-only playlists and never kept in a theme are down-weighted.
SUGGEST = DATA / "suggest.json"
SUGGEST_CACHE = DATA / "suggest_cache.json"
SUGGEST_FEEDBACK = DATA / "suggest_feedback.json"
SUGGEST_MIN = 50          # suggest.min_tracks
SUGGEST_SKIP: set = set() # suggest.skip: catch-all playlists whose "theme" is everything


def _nk(artist: str, title: str = "") -> str:
    a = re.split(r",|&| feat\.? | ft\.? | x ", (artist or "").lower())[0].strip()
    return tagging._norm(a.removesuffix(" - topic")) + ("|" + tagging._norm(title) if title else "")


def _is_known(at: set, artist: str, title: str) -> bool:
    return _nk(artist, title) in at or (_nk(artist) + "|" + _base_title(title)) in at


def _base_title(t: str) -> str:
    """Song title without (remix)/[edit]/- version parts, for spotting variants of one song."""
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", "", t or "")
    return tagging._norm(re.split(r" - | – | / ", t)[0])


def _known_sets(manifest: dict) -> tuple[set, set, set, collections.Counter, collections.Counter]:
    """What is logged anywhere: recording MBIDs, artist|title keys, artist keys; plus how often
    each artist was heard in index-only playlists and how often kept in a theme."""
    recs, at, arts = set(), set(), set()
    heard, kept = collections.Counter(), collections.Counter()
    for p in manifest["playlists"].values():
        for t in p["tracks"]:
            m = read_json(META / f"{t['id']}.json", None) or {}
            if m.get("mbid"):
                recs.add(m["mbid"])
            yt = t.get("title") or ""
            pairs = [(m.get("artist"), m.get("title"))] if m.get("artist") else []
            if " - " in yt:
                pairs.append(tuple(yt.split(" - ", 1)))
            elif t.get("channel"):
                pairs.append((t["channel"], yt))
            for a, ti in pairs:
                if a:
                    arts.add(_nk(a)); at.add(_nk(a, ti or ""))
                    at.add(_nk(a) + "|" + _base_title(ti or ""))
            a0 = _nk(pairs[0][0]) if pairs else ""
            if a0:
                (kept if p["kind"] == "themed" else heard)[a0] += 1
    return recs, at, arts, heard, kept


class _Budget(Exception):
    pass


def cmd_suggest(cfg: dict, max_calls: int | None = None):
    """Fill the MusicBrainz cache for every seed track (resumable), then rank suggestions."""
    manifest = read_json(MANIFEST, {"playlists": {}})
    cache = read_json(SUGGEST_CACHE, {"rec": {}, "rel": {}, "work": {}, "artist": {}})
    calls = [0]

    def mb(kind: str, key: str, fn):
        if key in cache[kind]:
            return cache[kind][key]
        if max_calls is not None and calls[0] >= max_calls:
            raise _Budget
        calls[0] += 1
        try:
            v = fn()
        except Exception as ex:
            log(f"[suggest] {kind} {key}: {ex}")
            return None
        cache[kind][key] = v
        if calls[0] % 25 == 0:
            write_json(SUGGEST_CACHE, cache)
        return v

    def rec_info(rid):
        def f():
            r = tagging._mb(f"recording/{rid}", inc="artists+work-rels") or {}
            return {"artists": [[c["artist"]["id"], c["artist"]["name"], c["artist"].get("type")]
                                for c in r.get("artist-credit", []) if c.get("artist")],
                    "works": [x["work"]["id"] for x in r.get("relations", []) if x.get("work")]}
        return mb("rec", rid, f)

    def rel_tracks(rel):
        def f():
            r = tagging._mb(f"release/{rel}", inc="recordings+artist-credits") or {}
            out = []
            for med in r.get("media", []):
                for t in med.get("tracks", []):
                    rc = t.get("recording") or {}
                    out.append({"id": rc.get("id"), "title": rc.get("title") or t.get("title"),
                                "artist": "".join(c.get("name", "") + c.get("joinphrase", "")
                                                  for c in rc.get("artist-credit") or t.get("artist-credit") or []),
                                "length": rc.get("length"), "date": r.get("date"),
                                "release": r.get("title")})
            return out
        return mb("rel", rel, f)

    def work_recs(wid):
        def f():
            r = tagging._mb("recording", work=wid, inc="artist-credits", limit=100) or {}
            return [{"id": x["id"], "title": x.get("title"), "video": x.get("video"),
                     "artist": "".join(c.get("name", "") + c.get("joinphrase", "")
                                       for c in x.get("artist-credit", [])),
                     "artist_id": (x.get("artist-credit") or [{}])[0].get("artist", {}).get("id"),
                     "date": x.get("first-release-date"), "length": x.get("length")}
                    for x in r.get("recordings", [])]
        return mb("work", wid, f)

    def artist_rels(aid):
        def f():
            r = tagging._mb(f"artist/{aid}", inc="artist-rels") or {}
            return {"type": r.get("type"), "name": r.get("name"),
                    "rels": [[x["type"], x["direction"], x["artist"]["id"], x["artist"]["name"],
                              x["artist"].get("type")]
                             for x in r.get("relations", []) if x.get("artist")
                             and x["type"] in ("member of band", "is person")]}
        return mb("artist", aid, f)

    themes = [(pid, p) for pid, p in manifest["playlists"].items()
              if p["kind"] == "themed"
              and len(p["tracks"]) > cfg.get("suggest", {}).get("min_tracks", SUGGEST_MIN)
              and p["title"] not in set(cfg.get("suggest", {}).get("skip", [])) | SUGGEST_SKIP]
    seeds = {pid: [m for t in p["tracks"] if (m := read_json(META / f"{t['id']}.json", None))
                   and m.get("mbid")] for pid, p in themes}
    n_seeds = sum(map(len, seeds.values()))
    log(f"[suggest] {len(themes)} themes, {n_seeds} seed tracks; filling MusicBrainz cache")
    done = 0
    try:
        # cheapest, most certain first: flip sides, then song versions, then members
        for stage in ("flip", "version", "members"):
            for pid, p in themes:
                for m in seeds[pid]:
                    if stage == "flip" and m.get("release_kind") in ("single", "ep") \
                            and m.get("release_mbid"):
                        rel_tracks(m["release_mbid"])
                    elif stage == "version":
                        for w in (rec_info(m["mbid"]) or {}).get("works", [])[:1]:
                            work_recs(w)
                    elif stage == "members":
                        for aid, _, _ in (rec_info(m["mbid"]) or {}).get("artists", [])[:1]:
                            a = artist_rels(aid) or {}
                            if a.get("type") == "Group":   # members -> their other bands
                                for typ, d, mid, _, _ in [x for x in a["rels"] if x[0] == "member of band"
                                                          and x[1] == "backward"][:5]:
                                    artist_rels(mid)
                    done += 1
                    if done % 50 == 0:
                        progress("suggest", done, n_seeds * 3, current=f"{stage}: {p['title']}")
                    if done % 200 == 0:                 # publish what we have so far
                        write_json(SUGGEST_CACHE, cache)
                        _rank_suggestions(manifest, themes, seeds, cache)
            write_json(SUGGEST_CACHE, cache)
            _rank_suggestions(manifest, themes, seeds, cache)
            log(f"[suggest] stage {stage} done")
    except _Budget:
        log(f"[suggest] call budget of {max_calls} used; continuing next run")
    write_json(SUGGEST_CACHE, cache)
    _rank_suggestions(manifest, themes, seeds, cache)
    progress("suggest", 1, 1, finished=True)
    log(f"[suggest] {calls[0]} MusicBrainz calls this run")


def _rank_suggestions(manifest, themes, seeds, cache):
    recs, at, arts, heard, kept = _known_sets(manifest)
    out = {"generated": datetime.now(timezone.utc).isoformat(), "themes": {}}
    for pid, p in themes:
        cands: dict = {}

        def add(key, score, item, reason):
            c = cands.setdefault(key, {**item, "key": key, "score": 0.0, "reasons": [], "kinds": []})
            c["score"] += score
            if reason not in c["reasons"] and len(c["reasons"]) < 3:
                c["reasons"].append(reason)
            if item["kind"] not in c["kinds"]:
                c["kinds"].append(item["kind"])

        theme_years = sorted(int(y) for m in seeds[pid] if (y := tagging.sane_year(m.get("original_date") or m.get("year"))))
        for m in seeds[pid]:
            seed = f"‘{m['title']}’ by {m['artist']}"
            # flip sides / rest of the EP
            tracks = cache["rel"].get(m.get("release_mbid") or "") or []
            if m.get("release_kind") in ("single", "ep") and 1 < len(tracks) <= 8:
                base = _base_title(m["title"])
                n_added = 0
                for t in tracks:
                    if not t.get("id") or t["id"] in recs or _is_known(at, t["artist"], t["title"]):
                        continue
                    if _base_title(t["title"]) == base or n_added >= 4:   # remixes/edits of the seed
                        continue
                    n_added += 1
                    what = "other side of the single" if m["release_kind"] == "single" else f"also on the {t.get('release')} EP"
                    add("r:" + t["id"], 3.0, {"kind": "flip", "artist": t["artist"], "title": t["title"],
                                              "year": tagging.sane_year(t.get("date")), "mbid": t["id"]},
                        f"{what} with {seed}")
            info = cache["rec"].get(m["mbid"]) or {}
            # other versions of the song
            for w in info.get("works", [])[:1]:
                vs = [v for v in cache["work"].get(w) or [] if not v.get("video") and v.get("artist")]
                if not vs:
                    continue
                dated = sorted((v for v in vs if tagging.sane_year(v.get("date"))), key=lambda v: v["date"])
                orig = dated[0] if dated else None
                me = _nk(m["artist"])
                seen_art = set()
                picks = []
                if orig and _nk(orig["artist"]) != me:
                    picks.append((orig, 1.5))
                mid = theme_years[len(theme_years) // 2] if theme_years else None
                rest = sorted((v for v in dated if v is not orig),
                              key=lambda v: abs(int(v["date"][:4]) - mid) if mid else 0)
                picks += [(v, 0.0) for v in rest[:6]]
                for v, bonus in picks:
                    a = _nk(v["artist"])
                    if a == me or a in seen_art or v["id"] in recs or _is_known(at, v["artist"], v["title"]):
                        continue
                    seen_art.add(a)
                    if len(seen_art) > 3:
                        break
                    why = (f"the original ({v['date'][:4]}) of {seed}" if bonus
                           else f"another version of {seed}")
                    add("r:" + v["id"], 2.5 + bonus, {"kind": "version", "artist": v["artist"],
                                                      "title": v["title"], "year": tagging.sane_year(v.get("date")),
                                                      "mbid": v["id"]}, why)
            # bands sharing members
            for aid, aname, atype in info.get("artists", [])[:1]:
                a = cache["artist"].get(aid) or {}
                others = []
                if a.get("type") == "Group":
                    for typ, d, mid_, mname, _ in [x for x in a.get("rels", []) if x[0] == "member of band"
                                                   and x[1] == "backward"][:5]:
                        for t2, d2, bid, bname, _ in (cache["artist"].get(mid_) or {}).get("rels", []):
                            if t2 == "member of band" and d2 == "forward" and bid != aid:
                                others.append((bid, bname, f"shares {mname} with {aname}"))
                elif a.get("type") == "Person":
                    for t2, d2, bid, bname, _ in a.get("rels", []):
                        if t2 == "member of band" and d2 == "forward":
                            others.append((bid, bname, f"{aname}'s band"))
                for bid, bname, why in others:
                    if _nk(bname) in arts:
                        continue
                    add("a:" + bid, 2.0, {"kind": "members", "artist": bname, "title": None,
                                          "year": None, "mbid": bid}, why)
        items = []
        for c in cands.values():
            a = _nk(c["artist"])
            if heard[a] >= 3 and not kept[a]:
                c["score"] *= 0.3
                c["passed_over"] = heard[a]
            c["score"] = round(c["score"], 2)
            items.append(c)
        items.sort(key=lambda c: -c["score"])
        out["themes"][pid] = {"title": p["title"], "seeds": len(seeds[pid]), "items": items[:40]}
    write_json(SUGGEST, out)
    log(f"[suggest] wrote {sum(len(t['items']) for t in out['themes'].values())} suggestions "
        f"for {len(out['themes'])} themes")
