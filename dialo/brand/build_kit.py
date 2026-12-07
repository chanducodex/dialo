"""Build the Dialo logo kit (Voice D · Clean, Atlas family) as flat, filled SVG paths.

No clip paths, masks, strokes or live text: every shape is a filled path, so the files scale,
recolour and convert cleanly. The wordmark letters are drawn here from geometric primitives
(monoline caps), so no font licence is involved.

Usage:  python -I build_kit.py            (writes into ./svg next to this file)
"""
from __future__ import annotations

import math
import re
from pathlib import Path

OUT = Path(__file__).with_name("svg")

# ── palette ────────────────────────────────────────────────────────────────────────────────
MAROON = "#821719"   # Atlas maroon (primary)
INK = "#231F20"      # Atlas charcoal
GREY = "#8C8D90"     # weave joints
WHITE = "#FFFFFF"

# ── emblem geometry (256 grid) ─────────────────────────────────────────────────────────────
C = 128
RINGS = ((124, 119), (112, 109))           # outer ring, inner ring (outer r, inner r)
BAND_TOP, BAND_BOTTOM, LINE = 113, 143, 2.5
JOINT = 7
XC, R = 122, 78                            # D bowl: centre x, radius (D spans y 50..206)
STEM_X, STEM_W = 60, 22
BAR_W, PITCH, N_BARS = 12, 17, 7
CORNER = 6
MIN_UNDER_H = 80


def f(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def ring(cx: float, cy: float, ro: float, ri: float) -> str:
    """Annulus as one evenodd-safe path (outer clockwise, inner anticlockwise)."""
    return (f"M{f(cx - ro)} {f(cy)} A{f(ro)} {f(ro)} 0 1 1 {f(cx + ro)} {f(cy)} "
            f"A{f(ro)} {f(ro)} 0 1 1 {f(cx - ro)} {f(cy)} Z "
            f"M{f(cx - ri)} {f(cy)} A{f(ri)} {f(ri)} 0 1 0 {f(cx + ri)} {f(cy)} "
            f"A{f(ri)} {f(ri)} 0 1 0 {f(cx - ri)} {f(cy)} Z")


def rect(x: float, y: float, w: float, h: float) -> str:
    return f"M{f(x)} {f(y)} H{f(x + w)} V{f(y + h)} H{f(x)} Z"


def round_rect(x: float, y: float, w: float, h: float, r: float, top=True, bottom=True) -> str:
    """Rectangle with optional rounded top and/or bottom corners."""
    r = min(r, w / 2, h / 2)
    rt, rb = (r if top else 0), (r if bottom else 0)
    p = f"M{f(x + rt)} {f(y)} H{f(x + w - rt)} "
    p += f"A{f(rt)} {f(rt)} 0 0 1 {f(x + w)} {f(y + rt)} " if rt else ""
    p += f"V{f(y + h - rb)} "
    p += f"A{f(rb)} {f(rb)} 0 0 1 {f(x + w - rb)} {f(y + h)} " if rb else ""
    p += f"H{f(x + rb)} "
    p += f"A{f(rb)} {f(rb)} 0 0 1 {f(x)} {f(y + h - rb)} " if rb else ""
    p += f"V{f(y + rt)} "
    p += f"A{f(rt)} {f(rt)} 0 0 1 {f(x + rt)} {f(y)} " if rt else ""
    return p + "Z"


def voice_bars() -> list[tuple[float, float, float, float]]:
    """Stem + bars whose tops/bottoms trace the D's bowl."""
    bars = [(STEM_X, C - R, STEM_W, 2 * R)]
    x = STEM_X + STEM_W + (PITCH - BAR_W)
    for _ in range(N_BARS):
        dx = max(0.0, x + BAR_W / 2 - XC)
        half = max(math.sqrt(max(R * R - dx * dx, 0)) if dx < R else 0, 12)
        bars.append((x, round(C - half), BAR_W, round(2 * half)))
        x += PITCH
    return bars


def emblem_paths() -> dict[str, list[str]]:
    """Paths grouped by colour role: ink, maroon, grey."""
    ink = [ring(C, C, *RINGS[0]), ring(C, C, *RINGS[1])]
    chord = RINGS[1][1] + 0.5                       # line ends tuck into the inner ring
    ink += [rect(C - chord, BAND_TOP - LINE / 2, 2 * chord, LINE),
            rect(C - chord, BAND_BOTTOM - LINE / 2, 2 * chord, LINE)]
    maroon, grey = [], []
    for i, (x, y, w, h) in enumerate(voice_bars()):
        if i % 2 == 0 and h >= MIN_UNDER_H:          # passes UNDER the band: split, with joints
            maroon.append(round_rect(x, y, w, BAND_TOP - JOINT - y, CORNER, top=True, bottom=False))
            maroon.append(round_rect(x, BAND_BOTTOM + JOINT, w, y + h - BAND_BOTTOM - JOINT, CORNER, top=False, bottom=True))
            grey += [rect(x, BAND_TOP - JOINT, w, JOINT), rect(x, BAND_BOTTOM, w, JOINT)]
    over = [round_rect(x, y, w, h, CORNER) for i, (x, y, w, h) in enumerate(voice_bars())
            if not (i % 2 == 0 and h >= MIN_UNDER_H)]
    return {"ink": ink, "grey": grey, "maroon": maroon, "over": over}


def emblem_group(colours: dict[str, str], dx: float = 0, dy: float = 0, scale: float = 1) -> str:
    p = emblem_paths()
    t = f' transform="translate({f(dx)} {f(dy)}) scale({f(scale)})"' if (dx or dy or scale != 1) else ""
    return (f'<g{t}>'
            f'<path fill="{colours["ink"]}" fill-rule="evenodd" d="{" ".join(p["ink"])}"/>'
            f'<path fill="{colours["grey"]}" d="{" ".join(p["grey"])}"/>'
            f'<path fill="{colours["maroon"]}" d="{" ".join(p["maroon"] + p["over"])}"/>'
            "</g>")


def small_bars_path() -> str:
    """The bold voice-D used at small sizes (stem + 4 bars on a 256 grid, centred)."""
    bars, x = [(56, 58, 28, 140)], 92
    for w in (20, 20, 20, 20):
        dx = max(0.0, x + w / 2 - 118)
        half = max(math.sqrt(max(70 * 70 - dx * dx, 0)) if dx < 70 else 0, 20)
        bars.append((x, round(C - half), w, round(2 * half)))
        x += 28
    return " ".join(round_rect(bx, by, bw, bh, 10) for bx, by, bw, bh in bars)


def app_icon(bg: str, fg: str, maskable: bool) -> str:
    """Rounded-square app icon; the maskable one is full-bleed with the bars inside the 80% safe zone."""
    tile = rect(0, 0, 256, 256) if maskable else round_rect(0, 0, 256, 256, 56)
    scale, shift = (0.72, 128 * 0.28) if maskable else (0.86, 128 * 0.14)
    return (f'<path fill="{bg}" d="{tile}"/>'
            f'<path fill="{fg}" transform="translate({f(shift)} {f(shift)}) scale({f(scale)})" d="{small_bars_path()}"/>')


def small_icon_group(bg: str, fg: str) -> str:
    """Small-size cut (16–48 px): bold white voice-D on a maroon disc, no rings or band."""
    bars, x = [(56, 58, 28, 140)], 92
    for w in (20, 20, 20, 20):
        dx = max(0.0, x + w / 2 - 118)
        half = max(math.sqrt(max(70 * 70 - dx * dx, 0)) if dx < 70 else 0, 20)
        bars.append((x, round(C - half), w, round(2 * half)))
        x += 28
    disc = f"M4 128 A124 124 0 1 1 252 128 A124 124 0 1 1 4 128 Z"
    shapes = " ".join(round_rect(bx, by, bw, bh, 10) for bx, by, bw, bh in bars)
    return f'<path fill="{bg}" d="{disc}"/><path fill="{fg}" d="{shapes}"/>'


# ── geometric monoline caps (cap height 100, stroke W) ─────────────────────────────────────
def arc_band(cx, cy, ro, ri, a0, a1) -> str:
    """Annular sector between angles a0→a1 (degrees, maths convention, y up), going anticlockwise."""
    def pt(r, a):
        return cx + r * math.cos(math.radians(a)), cy - r * math.sin(math.radians(a))
    sweep = (a1 - a0) % 360 or 360
    large = 1 if sweep > 180 else 0
    (x0, y0), (x1, y1) = pt(ro, a0), pt(ro, a1)
    (x2, y2), (x3, y3) = pt(ri, a1), pt(ri, a0)
    return (f"M{f(x0)} {f(y0)} A{f(ro)} {f(ro)} 0 {large} 0 {f(x1)} {f(y1)} "
            f"L{f(x2)} {f(y2)} A{f(ri)} {f(ri)} 0 {large} 1 {f(x3)} {f(y3)} Z")


def poly(*pts) -> str:
    return "M" + " L".join(f"{f(x)} {f(y)}" for x, y in pts) + " Z"


def bowl(x0: float, y0: float, width: float, height: float, w: float) -> str:
    """D-shaped bowl: top bar, half-ring, bottom bar (no stem)."""
    r = height / 2
    cx = x0 + width - r
    seam = 1.5                       # bars run into the arc so no hairline shows at the joins
    return " ".join([rect(x0, y0, cx - x0 + seam, w), rect(x0, y0 + height - w, cx - x0 + seam, w),
                     arc_band(cx, y0 + r, r, r - w, -91, 91)])


def glyph(ch: str, w: float) -> tuple[str, float]:
    """Return (path, advance) for one cap letter, cap height 100, top-left at (0,0)."""
    H = 100.0
    if ch == " ":
        return "", 34
    if ch == "I":
        return rect(0, 0, w, H), w
    if ch == "L":
        return rect(0, 0, w, H) + " " + rect(0, H - w, 50, w), 50
    if ch == "T":
        return rect(0, 0, 62, w) + " " + rect(31 - w / 2, 0, w, H), 62
    if ch == "E":
        return " ".join([rect(0, 0, w, H), rect(0, 0, 50, w), rect(0, H / 2 - w / 2, 45, w),
                         rect(0, H - w, 50, w)]), 50
    if ch == "D":
        return rect(0, 0, w, H) + " " + bowl(0, 0, 78, H, w), 78
    if ch == "B":
        upper = (H + w) / 2
        return " ".join([rect(0, 0, w, H), bowl(0, 0, 54, upper, w),
                         bowl(0, upper - w, 62, H - upper + w, w)]), 62
    if ch == "O":
        o = 1.5                                            # optical overshoot
        r = H / 2 + o
        return arc_band(r, H / 2, r, r - w, -2, 182) + " " + arc_band(r, H / 2, r, r - w, 178, 362), 2 * r
    if ch == "A":
        W, half = 84, None
        tw = w / math.sin(math.atan2(H, W / 2))           # horizontal stroke thickness
        ax = W / 2
        left = poly((0, H), (ax - tw / 2, 0), (ax + tw / 2, 0), (tw, H))
        right = poly((W, H), (ax + tw / 2, 0), (ax - tw / 2, 0), (W - tw, H))
        yb = 64
        xl = tw + (ax + tw / 2 - tw) * (H - yb - w) / H
        bar = rect(xl - 1, yb, W - 2 * xl + 2, w)
        return " ".join([left, right, bar]), W
    if ch == "Y":
        W, meet = 70, 54
        tw = w / math.sin(math.atan2(meet, W / 2))
        left = poly((0, 0), (tw, 0), (W / 2 + w / 2, meet), (W / 2 - w / 2, meet))
        right = poly((W, 0), (W - tw, 0), (W / 2 - w / 2, meet), (W / 2 + w / 2, meet))
        return " ".join([left, right, rect(W / 2 - w / 2, meet - 1, w, H - meet + 1)]), W
    if ch == "M":
        W, valley = 88, 72
        tw = w / math.sin(math.atan2(valley, W / 2))
        diag_l = poly((0, 0), (tw, 0), (W / 2 + tw / 2, valley), (W / 2 - tw / 2, valley))
        diag_r = poly((W, 0), (W - tw, 0), (W / 2 - tw / 2, valley), (W / 2 + tw / 2, valley))
        return " ".join([rect(0, 0, w, H), rect(W - w, 0, w, H), diag_l, diag_r]), W
    if ch == "S":
        W = 58
        r = (H + w) / 4                                    # two stacked rings sharing the spine
        top = arc_band(W / 2, r, r, r - w, 28, 270)
        bottom = arc_band(W / 2, H - r, r, r - w, 208, 90)
        return top + " " + bottom, W
    raise ValueError(f"no glyph for {ch!r}")


def word(text: str, cap: float, stroke_ratio: float, tracking: float, x: float, y: float) -> tuple[str, float]:
    """Lay out text as one path. Returns (path transformed into place, total width)."""
    s = cap / 100.0
    w = 100.0 * stroke_ratio
    parts, cursor = [], 0.0
    for ch in text:
        path, adv = glyph(ch, w)
        if path:
            # one <path> per primitive: primitives drawn in opposite directions would cancel
            # each other out under the nonzero fill rule (the A's crossbar used to punch a notch)
            pieces = [p.strip() for p in re.split(r"(?=M)", path) if p.strip()]
            inner = "".join(f'<path d="{p}"/>' for p in pieces)
            parts.append(f'<g transform="translate({f(x + cursor * s)} {f(y)}) scale({f(s)})">{inner}</g>')
        cursor += adv + tracking
    return "".join(parts), (cursor - tracking) * s


def svg(view: str, body: str, title: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view}">\n'
            f"  <title>{title}</title>\n  {body}\n</svg>\n")


def lockup(colours: dict[str, str], word_colour: str, desc_colour: str, stacked: bool) -> tuple[str, str]:
    em = emblem_group(colours)
    if not stacked:
        name, name_w = word("DIALO", 82, 0.10, 34, 300, 72)
        desc, desc_w = word("BY ATLAS SYSTEMS", 25, 0.13, 46, 302, 176)
        width = 300 + max(name_w, desc_w) + 12
        body = (em + f'<g fill="{word_colour}">{name}</g>' + f'<g fill="{desc_colour}">{desc}</g>')
        return f"0 0 {f(width)} 256", body
    name, name_w = word("DIALO", 82, 0.10, 34, 0, 300)
    desc, desc_w = word("BY ATLAS SYSTEMS", 25, 0.13, 46, 0, 410)
    width = max(256, name_w, desc_w) + 8
    em = emblem_group(colours, dx=(width - 256) / 2)
    body = (em + f'<g fill="{word_colour}" transform="translate({f((width - name_w) / 2)} 0)">{name}</g>'
            + f'<g fill="{desc_colour}" transform="translate({f((width - desc_w) / 2)} 0)">{desc}</g>')
    return f"0 0 {f(width)} 446", body


LOADER_CSS = """<style>
    .bar { transform-box: fill-box; transform-origin: center; animation: dialo-talk 1.1s ease-in-out infinite; }
    @keyframes dialo-talk { 0%, 100% { transform: scaleY(1); } 45% { transform: scaleY(0.42); } }
    @media (prefers-reduced-motion: reduce) { .bar { animation: none; } }
  </style>"""


def loader(fg: str, badge: str | None) -> str:
    """Animated 'talking D' loader: the voice bars pulse in a wave and settle back into the D.

    Pure SVG + CSS, so it works as <img src>, inline SVG, or a CSS background. Respects
    prefers-reduced-motion (the bars then stay still as the D).
    """
    shapes = []
    if badge:
        shapes.append(f'<path fill="{badge}" d="M4 128 A124 124 0 1 1 252 128 A124 124 0 1 1 4 128 Z"/>')
    bars = voice_bars()
    scale, dx = (0.78, 30) if badge else (1.0, 0)
    for i, (x, y, w, h) in enumerate(bars):
        delay = f"{i * 0.09:.2f}"
        shapes.append(f'<path class="bar" style="animation-delay:{delay}s" fill="{fg}" '
                      f'd="{round_rect(x, y, w, h, CORNER)}"/>')
    inner = "\n    ".join(shapes[1:] if badge else shapes)
    group = (f'<g transform="translate({f(dx - 8 if badge else 0)} {f(28 if badge else 0)}) scale({f(scale)})">\n    {inner}\n  </g>')
    body = LOADER_CSS + "\n  " + (shapes[0] + "\n  " if badge else "") + group
    return svg("0 0 256 256", body, "Dialo is loading")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    light = {"ink": INK, "grey": GREY, "maroon": MAROON}
    dark = {"ink": WHITE, "grey": GREY, "maroon": "#C8383C"}
    mono_black = {"ink": INK, "grey": INK, "maroon": INK}
    mono_white = {"ink": WHITE, "grey": WHITE, "maroon": WHITE}
    files = {
        "dialo-mark.svg": svg("0 0 256 256", emblem_group(light), "Dialo mark"),
        "dialo-mark-on-dark.svg": svg("0 0 256 256", emblem_group(dark), "Dialo mark, for dark backgrounds"),
        "dialo-mark-black.svg": svg("0 0 256 256", emblem_group(mono_black), "Dialo mark, one colour black"),
        "dialo-mark-white.svg": svg("0 0 256 256", emblem_group(mono_white), "Dialo mark, one colour white"),
        "dialo-icon-small.svg": svg("0 0 256 256", small_icon_group(MAROON, WHITE), "Dialo small-size icon"),
    }
    for stacked, label in ((False, "horizontal"), (True, "stacked")):
        view, body = lockup(light, MAROON, INK, stacked)
        files[f"dialo-lockup-{label}.svg"] = svg(view, body, f"Dialo by Atlas Systems, {label} lockup")
        view, body = lockup(dark, WHITE, "#C9CACC", stacked)
        files[f"dialo-lockup-{label}-on-dark.svg"] = svg(view, body, f"Dialo by Atlas Systems, {label} lockup for dark backgrounds")
    name, name_w = word("DIALO", 82, 0.10, 34, 4, 4)
    files["dialo-wordmark.svg"] = svg(f"0 0 {f(name_w + 8)} 90", f'<g fill="{MAROON}">{name}</g>', "Dialo wordmark")
    name2, name2_w = word("DIALO", 82, 0.10, 34, 0, 0)
    desc2, desc2_w = word("BY ATLAS SYSTEMS", 25, 0.13, 46, 2, 104)
    files["dialo-wordmark-2line.svg"] = svg(
        f"0 0 {f(max(name2_w, desc2_w) + 4)} 130",
        f'<g fill="{MAROON}">{name2}</g><g fill="{INK}">{desc2}</g>', "Dialo wordmark, two lines (for 3D)")
    files["dialo-app-icon.svg"] = svg("0 0 256 256", app_icon(MAROON, WHITE, False), "Dialo app icon")
    files["dialo-app-icon-maskable.svg"] = svg("0 0 256 256", app_icon(MAROON, WHITE, True), "Dialo app icon, maskable")
    files["dialo-loader.svg"] = loader(MAROON, None)
    files["dialo-loader-badge.svg"] = loader(WHITE, MAROON)
    for filename, content in files.items():
        (OUT / filename).write_text(content, encoding="utf-8")
        print("wrote", filename)


if __name__ == "__main__":
    main()
