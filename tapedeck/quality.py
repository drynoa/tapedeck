"""tapedeck: quality."""
from __future__ import annotations


import os
import re
import subprocess
import unicodedata
from pathlib import Path


from .core import (CACHE, DATA, log, read_json, write_json)

# --------------------------------------------------------------------- build
BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def safe_name(s: str, maxlen: int = 120) -> str:
    # NFKC folds full-width lookalikes (＊？：…) that rclone's filename encoding would
    # decode; ‛ is rclone's own escape character, so it must never appear in names.
    s = unicodedata.normalize("NFKC", s).replace("\u201b", "'")
    s = BAD_CHARS.sub("_", s).strip().rstrip(". ")
    if len(s.encode()) > maxlen:
        s = s.encode()[:maxlen].decode(errors="ignore").rstrip(". ")
    return s or "_"


_QCACHE: dict = {}


def audio_quality(f: Path) -> dict:
    """{'codec','rate','bits','kbps','channels'} read from the file header (cached by size+mtime)."""
    st = f.stat()
    key = (str(f), st.st_size, st.st_mtime)
    if key in _QCACHE:
        return _QCACHE[key]
    q: dict = {"codec": f.suffix.lstrip(".")}
    try:
        import mutagen
        mf = mutagen.File(f)
        i = mf.info
        q["channels"] = getattr(i, "channels", None)
        q["rate"] = getattr(i, "sample_rate", None)
        q["bits"] = getattr(i, "bits_per_sample", None) or None
        if f.suffix == ".opus":
            q["rate"] = 48000                  # Opus always decodes at 48 kHz
        if getattr(i, "length", 0):
            q["kbps"] = round(st.st_size * 8 / i.length / 1000)
        if f.suffix == ".m4a":
            q["codec"] = "aac"
    except Exception:
        pass
    _QCACHE[key] = q
    return q


# -------------------------------------------------------------------- levels
# Clipped / over-boosted rips. A YouTube rip pushed until it flattens at full scale sounds
# worse than any clean lossy file. Decoding Opus/AAC of a clipped source leaves many samples
# at or over full scale, so we count the share of samples with |x| >= 0.99 (both channels).
# On a sample of 60 rips clean files sat at 0-0.2 per mille and clipped ones (eggpunk tape
# rips, Gee Tee, Prison Affair) at 0.5-6 per mille, hence CLIP_PM.
LEVELS = DATA / "levels.json"     # vid -> {peak_db, rms_db, clip_pm, size, mtime}
CLIP_PM = 0.5                     # per mille of samples at full scale -> "clipped rip"


def measure_levels(f: Path) -> dict | None:
    af = ("aformat=channel_layouts=stereo,"
          "astats=measure_perchannel=none:measure_overall=Peak_level+RMS_level,"
          "aeval=exprs='gte(abs(val(0))\\,0.99)|gte(abs(val(1))\\,0.99)',"
          "astats=measure_perchannel=none:measure_overall=RMS_level")
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(f), "-vn", "-af", af,
                        "-f", "null", "-"], capture_output=True, text=True, timeout=900)

    def get(n: int, k: str) -> float | None:   # astats instances report in any order
        m = re.search(rf"Parsed_astats_{n} [^\]]*\] {k}: (\S+)", r.stderr)
        try:
            return float(m.group(1)) if m else None
        except ValueError:
            return None
    peak, rms, crms = get(1, "Peak level dB"), get(1, "RMS level dB"), get(3, "RMS level dB")
    if peak is None:
        return None
    frac = 10 ** (crms / 10) if crms is not None and crms > -300 else 0.0   # mean of 0/1 squared
    st = f.stat()
    return {"peak_db": round(peak, 1) if peak > -300 else None,
            "rms_db": round(rms, 1) if rms is not None and rms > -300 else None,
            "clip_pm": round(frac * 1000, 2), "size": st.st_size, "mtime": int(st.st_mtime)}


def cmd_levels(cfg: dict, limit: int | None = None, quiet: bool = False) -> dict:
    """Measure peak/loudness/clipping of every downloaded (YouTube) file not measured yet."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    lv = read_json(LEVELS, {})
    todo = []
    for f in sorted(CACHE.iterdir()) if CACHE.exists() else []:
        if f.suffix not in (".opus", ".m4a", ".webm", ".mp3"):
            continue
        st, old = f.stat(), lv.get(f.stem)
        if not old or old.get("size") != st.st_size:
            todo.append(f)
    if limit:
        todo = todo[:limit]
    if not todo:
        return lv
    if not quiet:
        log(f"[levels] measuring {len(todo)} files")
    done = 0
    workers = max(1, min(6, (os.cpu_count() or 2) - 2))
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(measure_levels, f): f for f in todo}
        for fu in as_completed(futs):
            f = futs[fu]
            try:
                res = fu.result()
            except Exception as e:
                log(f"[levels] {f.stem}: {e}")
                continue
            if res:
                lv[f.stem] = res
            done += 1
            if done % 100 == 0:
                write_json(LEVELS, lv)
                if not quiet:
                    log(f"[levels] {done}/{len(todo)}")
    write_json(LEVELS, lv)
    n = sum(1 for v in lv.values() if v.get("clip_pm", 0) >= CLIP_PM)
    log(f"[levels] measured {done}; {n} of {len(lv)} rips look clipped (>= {CLIP_PM} per mille)")
    return lv
