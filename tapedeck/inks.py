"""Silkscreen palettes: two inks + paper (+ an optional spot ink) per track.

Sources, in order:
  sleeve  - computed from the track's own cover (MusicBrainz/Cover Art Archive art, an override,
            or a YouTube Music "- Topic" thumbnail, which is the official sleeve)
  label   - a small hand-made livery table, for tracks whose release label we know
  station - the colours of the track's playlist, pooled from that playlist's sleeves

Colours are clustered in CIELAB (no hashing, no random seeds: the same cover always gives the
same inks). Text ink is pushed until it reaches WCAG 4.5:1 against the paper.
"""
from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

VERSION = 2      # bump when the clustering changes: build recomputes cached sleeves

# ------------------------------------------------------------------ colour maths (sRGB D65)


def _lin(c: float) -> float:
    c /= 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _unlin(c: float) -> float:
    c = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
    return c * 255


def rgb_to_lab(rgb) -> tuple[float, float, float]:
    r, g, b = (_lin(x) for x in rgb)
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def lab_to_rgb(lab) -> tuple[tuple[int, int, int], bool]:
    """Returns (rgb, in_gamut)."""
    L, a, b = lab[:3]
    fy = (L + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200
    inv = lambda t: t ** 3 if t ** 3 > 0.008856 else (t - 16 / 116) / 7.787
    x, y, z = inv(fx) * 0.95047, inv(fy), inv(fz) * 1.08883
    r = 3.2406 * x - 1.5372 * y - 0.4986 * z
    g = -0.9689 * x + 1.8758 * y + 0.0415 * z
    bl = 0.0557 * x - 0.2040 * y + 1.0570 * z
    out = [_unlin(max(0.0, min(1.0, c))) for c in (r, g, bl)]
    ok = all(-0.002 <= c <= 1.002 for c in (r, g, bl))
    return tuple(int(round(c)) for c in out), ok


def lch(lab):
    L, a, b = lab[:3]
    return L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360


def from_lch(L, C, h):
    return L, C * math.cos(math.radians(h)), C * math.sin(math.radians(h))


def de(p, q) -> float:
    return math.dist(p[:3], q[:3])


def luminance(rgb) -> float:
    r, g, b = (_lin(x) for x in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(c1, c2) -> float:
    a, b = sorted((luminance(c1), luminance(c2)))
    return (b + 0.05) / (a + 0.05)


def hexc(rgb) -> str:
    return "#%02x%02x%02x" % tuple(rgb)


def unhex(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def to_rgb(lab) -> tuple[int, int, int]:
    """Lab -> sRGB, pulling chroma in until the colour is printable on screen."""
    L, C, h = lch(lab)
    for _ in range(40):
        rgb, ok = lab_to_rgb(from_lch(L, C, h))
        if ok:
            return rgb
        C *= 0.9
    return lab_to_rgb(from_lch(L, 0, h))[0]


# ------------------------------------------------------------------ clustering

def cover_pixels(path: Path, size: int = 48) -> list[tuple[float, float, float]]:
    # nearest-neighbour, not averaging: a halftone or line drawing must stay ink + paper,
    # not blur into mid-grey
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                        f"scale={size}:{size}:flags=neighbor", "-frames:v", "1",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                       capture_output=True, timeout=30)
    raw = p.stdout
    if p.returncode or len(raw) < size * size * 3:
        return []
    return [rgb_to_lab(raw[i:i + 3]) for i in range(0, size * size * 3, 3)]


def kmeans(points: list, weights: list | None = None, k: int = 7, iters: int = 10) -> list:
    """Weighted k-means in Lab. Seeds = most populous 10-unit Lab cells, at least 15 apart
    (deterministic). Returns [[L, a, b, share], ...] sorted by share, shares summing to 1."""
    if not points:
        return []
    weights = weights or [1.0] * len(points)
    cells: dict = {}
    for p, w in zip(points, weights):
        key = tuple(round(v / 10) for v in p)
        cells[key] = cells.get(key, 0) + w
    seeds = []
    for key, _ in sorted(cells.items(), key=lambda kv: (-kv[1], kv[0])):
        c = tuple(v * 10 for v in key)
        if all(de(c, s) >= 15 for s in seeds):
            seeds.append(c)
        if len(seeds) == k:
            break
    centres = [list(s) for s in seeds]
    for _ in range(iters):
        acc = [[0.0, 0.0, 0.0, 0.0] for _ in centres]
        for p, w in zip(points, weights):
            j = min(range(len(centres)), key=lambda j: de(p, centres[j]))
            a = acc[j]
            a[0] += p[0] * w; a[1] += p[1] * w; a[2] += p[2] * w; a[3] += w
        centres = [[a[0] / a[3], a[1] / a[3], a[2] / a[3]] if a[3] else c
                   for a, c in zip(acc, centres)]
    total = sum(weights)
    out = [[round(c[0], 1), round(c[1], 1), round(c[2], 1), round(a[3] / total, 4)]
           for c, a in zip(centres, acc) if a[3]]
    return sorted(out, key=lambda c: -c[3])


def cover_clusters(path: Path, size: int = 48) -> list:
    """Clusters of one cover; the outer ring counts half (scan borders, sleeve edges, shadows)."""
    px = cover_pixels(path, size)
    ring = max(2, size // 10)
    w = [0.5 if min(i % size, i // size, size - 1 - i % size, size - 1 - i // size) < ring else 1.0
         for i in range(len(px))]
    return kmeans(px, w)


# ------------------------------------------------------------------ palette choice

def _push_contrast(lab, paper_rgb, target: float):
    """Move an ink's lightness away from the paper until it reaches the contrast target."""
    L, C, h = lch(lab)
    step = -2 if luminance(paper_rgb) > 0.18 else 2
    for _ in range(60):
        rgb = to_rgb(from_lch(L, C, h))
        if contrast(rgb, paper_rgb) >= target or not 0 <= L <= 100:
            return rgb
        L += step
    return to_rgb(from_lch(max(0, min(100, L)), C, h))


def _vivid(c, k: float = 1.15):
    """Screen inks print brighter than a scan of them: lift chroma a little."""
    L, C, h = lch(c)
    return [*from_lch(L, C * k, h), c[3]]


def choose(clusters: list) -> dict | None:
    """Two inks + paper (+ spot) from Lab clusters; None if the image has no usable ink."""
    if not clusters:
        return None
    clusters = [_vivid(c) for c in clusters]
    # paper = the sleeve's ground. A strongly coloured ground (yellow, red, pink) stays as
    # coloured stock; a neutral one is pushed to clean white/cream or near-black.
    quiet = [c for c in clusters if lch(c)[1] < 20]
    base = clusters[0]
    if base[3] < 0.25 and quiet and quiet[0][3] >= 0.15:
        base = quiet[0]
    L, C, h = lch(base)
    if C >= 25:
        paper_lab = tuple(base[:3])
    elif L >= 50:
        paper_lab = from_lch(min(max(L, 88), 96), min(C, 10), h)
    else:
        paper_lab = from_lch(min(max(L, 6), 14), min(C, 8), h)
    paper = to_rgb(paper_lab)
    # inks: big areas, or small marks that stand right off the paper (a lone red figure)
    cands = [c for c in clusters if c is not base and de(c, paper_lab) >= 25
             and (c[3] >= 0.03 or (c[3] >= 0.008 and de(c, paper_lab) >= 40))]
    if not cands:
        if C < 25:
            return None
        # solid coloured sleeve (red field, small lettering): print it with key ink
        key = (12, 0, 0) if contrast((18, 18, 18), paper) >= contrast((250, 250, 250), paper) \
            else (98, 0, 0)
        cands = [[*key, 0.0]]
    cands.sort(key=lambda c: -c[3] * (1 + lch(c)[1] / 30))
    ink1 = cands[0]
    # second ink: prefer a real colour over another grey when the sleeve has one
    ink2 = next((c for c in cands[1:] if de(c, ink1) >= 20 and lch(c)[1] >= 20), None) or \
        next((c for c in cands[1:] if de(c, ink1) >= 20), None)
    mono = ink2 is None
    if mono:   # one-ink sleeve: second ink is a halftone tint of the first
        ink2 = [paper_lab[i] + (ink1[i] - paper_lab[i]) * 0.55 for i in range(3)]
    used = [ink1, ink2]
    spot = next((c for c in clusters
                 if c is not base and all(c is not u for u in used) and c[3] >= 0.008
                 and lch(c)[1] >= 40 and all(de(c, u) >= 25 for u in used)
                 and de(c, paper_lab) >= 25), None)
    out = {"paper": hexc(paper),
           "ink": hexc(_push_contrast(ink1, paper, 4.5)),
           "ink2": hexc(_push_contrast(ink2, paper, 3.0)),
           "spot": hexc(_push_contrast(spot, paper, 3.0)) if spot else None}
    if mono:
        out["mono"] = True
    return out


# ------------------------------------------------------------------ label liveries
# Approximate house colours of labels' own sleeves/labels: (paper, ink, ink2, spot or None).
LIVERY = {
    "sun":          ("#f4d33c", "#4a2c17", "#1b1a17", None),           # yellow, brown rooster
    "chess":        ("#f3efe4", "#1f3f8f", "#111111", None),
    "blue note":    ("#f2f2ee", "#1b4f9c", "#101010", None),
    "impulse":      ("#f05a28", "#141414", "#fff4e6", None),           # orange + black spine
    "island":       ("#f6d7e4", "#111111", "#c2185b", "#f7a600"),      # pink label era
    "atlantic":     ("#f4efe6", "#c8102e", "#111111", None),           # red/black 50s labels
    "capitol":      ("#e9e4f2", "#4b2a6e", "#9a9a9a", None),           # purple label, silver print
    "columbia":     ("#f4ece3", "#b3191e", "#111111", None),
    "motown":       ("#eef3fb", "#1d4f9e", "#111111", None),
    "stax":         ("#eef3fb", "#2a5db0", "#111111", "#f5b800"),
    "stiff":        ("#f7f5f0", "#111111", "#555555", None),
    "rough trade":  ("#f7f5f0", "#111111", "#6b6b6b", None),
    "factory":      ("#ecebe7", "#111111", "#7a7a7a", "#e8501d"),
    "sub pop":      ("#f7f5f0", "#111111", "#6b6b6b", None),
    "4ad":          ("#efede8", "#151515", "#8a8a8a", None),
    "mute":         ("#f2f2f2", "#111111", "#7a7a7a", None),
    "warp":         ("#5b2a86", "#f4eefb", "#c9b3e6", None),           # purple sleeves
    "sst":          ("#f7f5f0", "#111111", "#c8102e", None),
    "dischord":     ("#f7f5f0", "#111111", "#6b6b6b", None),
    "in the red":   ("#f7efe9", "#c8102e", "#111111", None),
    "trojan":       ("#fbefe0", "#e0641b", "#111111", None),
    "studio one":   ("#f4efe2", "#1d6b38", "#111111", "#d82b2b"),
}
_LABEL_NOISE = re.compile(r"\b(records?|recordings?|music|label|ltd\.?|inc\.?|co\.?|company)\b"
                          r"|[^\w\s]", re.I)


def livery(label: str | None) -> tuple[dict, str] | None:
    if not label:
        return None
    key = re.sub(r"\s+", " ", _LABEL_NOISE.sub(" ", label)).strip().lower()
    hit = LIVERY.get(key)
    if not hit:
        return None
    pal = dict(zip(("paper", "ink", "ink2", "spot"), hit))
    return pal, label


def station(cluster_sets: list[list]) -> dict | None:
    """Station colours of a playlist: pool its sleeves' clusters (each sleeve weighs the same)."""
    pts, ws = [], []
    for cl in cluster_sets:
        for c in cl:
            pts.append(tuple(c[:3]))
            ws.append(c[3])
    return choose(kmeans(pts, ws, k=7, iters=12)) if pts else None
