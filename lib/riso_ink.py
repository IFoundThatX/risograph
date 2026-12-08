"""riso_ink — the drawing vocabulary of the Risograph shell, in Cairo.

The look follows the writeups site (``styles/globals.css``), so the desktop and
the site read as one printed object:

    borders      2px everywhere, 3px for the bar rule and large panels
    elevation    hard, zero-blur offset shadows in the line colour:
                 2px stamps/tiles, 4px panels/balloons, 6px feature panels
    physics      hover lifts by elev/2 and grows the shadow 1.5x; a press sinks
                 by elev and the shadow collapses; 150ms ease-out
    radii        3px stamps, 4px tiles, 6px panels
    halftone     round dots, 1.4px radius on a 10px grid
    motion       pop-in: translateY(10px) rotate(-1deg) -> rest over 400ms on
                 cubic-bezier(0.34, 1.56, 0.64, 1)

Colours are never hard-coded: they come from ~/.config/risograph/active, the
snapshot ``riso-theme`` writes, so a theme switch reaches the shell without
restarting anything.

Everything expensive is cached: Pango layouts, halftone tiles and parsed icon
paths are built once and reused frame after frame.
"""

import math
import os
import re

import cairo

# ---- scale ----------------------------------------------------------------

SCALE = 1.0


def set_scale(value):
    """Set the device scale (1.0 at 96 dpi). Clears every size-keyed cache."""
    global SCALE
    SCALE = max(0.75, min(3.0, float(value)))
    _LAYOUTS.clear()
    _FONTS.clear()
    _TILES.clear()


def px(value):
    """A metric in device pixels. Non-zero metrics never round to nothing."""
    if not value:
        return 0
    return max(1, int(round(value * SCALE)))


# ---- metrics (CSS pixels at 96 dpi) ----------------------------------------

BORDER = 2
BORDER_LG = 3
ELEV_SM = 2
ELEV = 4
ELEV_LG = 6
R_STAMP = 3
R_TILE = 4
R_PANEL = 6
GUTTER = 10

DOT_GRID = 10
DOT_R = 1.4

HOVER_MS = 150
POP_MS = 400

EASE_OUT = (0.0, 0.0, 0.2, 1.0)          # tailwind ease-out
SPRING = (0.34, 1.56, 0.64, 1.0)         # the site's pop-in overshoot

DISPLAY_FACE = "Space Grotesk"            # aliased to the shipped subset
BODY_FACE = "Inter"
MONO_FACE = "JetBrains Mono"

# ---- palette ---------------------------------------------------------------

_CONF = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
ACTIVE = os.path.join(_CONF, "risograph", "active")

# The dark Risograph roles, as riso-theme derives them. Only used before the
# first `riso-theme` run, or if the snapshot is unreadable.
_DEFAULTS = {
    "THEME": "riso-dark", "NAME": "Risograph Dark", "VARIANT": "dark",
    # what riso-theme derives for riso-dark, so a first start matches it
    "BG": "#16130F", "SURFACE": "#26221E", "SURFACE_ALT": "#34302C",
    "LINE": "#6A6760", "BORDER": "#6A6760", "SHADOW": "#6A6760",
    "FG": "#EBE6DB", "FG_DIM": "#A9A49B",
    "ACCENT": "#17A8C4", "ALERT": "#E8412C", "HILITE": "#FFCF3F",
    "EXTRA": "#8D52E0", "GREEN": "#2EB860",
    "ON_ACCENT": "#16130F", "ON_ALERT": "#16130F",
    "ON_HILITE": "#16130F", "ON_EXTRA": "#FFFFFF",
    "INK": "#16130F", "PAPER": "#F4EFE3",
}

_LINE_RE = re.compile(r'^([A-Z][A-Z_]*)="?([^"\n]*)"?\s*$')


def rgb(value):
    """'#RRGGBB' -> (r, g, b) floats."""
    h = value.lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    try:
        return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except ValueError:
        return (1.0, 0.0, 1.0)


def hexof(r, g, b):
    return "#%02X%02X%02X" % tuple(int(round(max(0.0, min(1.0, v)) * 255))
                                   for v in (r, g, b))


def mix(a, b, t):
    """Blend two hex colours; t=0 gives a, t=1 gives b."""
    ra, ga, ba = rgb(a)
    rb, gb, bb = rgb(b)
    return hexof(ra + (rb - ra) * t, ga + (gb - ga) * t, ba + (bb - ba) * t)


def luminance(value):
    r, g, b = rgb(value)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


class Theme(dict):
    """The active role palette, re-read when the snapshot changes."""

    def __init__(self, path=ACTIVE):
        super().__init__(_DEFAULTS)
        self.path = path
        self._rgb = {}
        self.load()

    def load(self):
        """Re-read the snapshot. Returns True when the palette changed."""
        try:
            with open(self.path, "r") as fh:
                text = fh.read()
        except OSError:
            return False
        fresh = dict(_DEFAULTS)
        for line in text.splitlines():
            m = _LINE_RE.match(line.strip())
            if m:
                fresh[m.group(1)] = m.group(2)
        # Snapshots written before LINE existed: derive it, never guess blank.
        if "LINE=" not in text:
            fresh["LINE"] = mix(fresh["BG"], fresh["FG"], 0.38)
        if fresh == dict(self):
            return False
        self.clear()
        self.update(fresh)
        self._rgb.clear()
        return True

    def rgb(self, role):
        got = self._rgb.get(role)
        if got is None:
            got = self._rgb[role] = rgb(self.get(role, "#FF00FF"))
        return got

    @property
    def dark(self):
        return self.get("VARIANT", "dark") == "dark"


def source(c, theme, role, alpha=1.0):
    r, g, b = theme.rgb(role)
    if alpha >= 1.0:
        c.set_source_rgb(r, g, b)
    else:
        c.set_source_rgba(r, g, b, alpha)


# ---- motion ----------------------------------------------------------------

def ease(t, curve=EASE_OUT):
    """cubic-bezier(x1, y1, x2, y2) at t. y may overshoot (springs)."""
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    x1, y1, x2, y2 = curve

    def bez(a, b, u):
        v = 1.0 - u
        return 3 * v * v * u * a + 3 * v * u * u * b + u * u * u

    def dbez(a, b, u):
        v = 1.0 - u
        return 3 * v * v * a + 6 * v * u * (b - a) + 3 * u * u * (1 - b)

    u = t
    for _ in range(8):
        err = bez(x1, x2, u) - t
        if abs(err) < 1e-5:
            return bez(y1, y2, u)
        d = dbez(x1, x2, u)
        if abs(d) < 1e-6:
            break
        u = min(1.0, max(0.0, u - err / d))
    lo, hi = 0.0, 1.0
    for _ in range(30):
        u = (lo + hi) / 2
        if bez(x1, x2, u) < t:
            lo = u
        else:
            hi = u
    return bez(y1, y2, u)


def physics(elev, hover, press):
    """(offset, shadow) of a raised element, per the site's hover/press rule.

    hover/press are 0..1 animation progress. Rest: (0, elev). Hover: lifted
    by elev/2 with a 1.5x shadow. Press: sunk by elev with no shadow.
    """
    off = -elev / 2.0 * hover
    shadow = elev + elev / 2.0 * hover
    if press:
        off = off + (elev - off) * press
        shadow = shadow * (1.0 - press)
    return off, shadow


# ---- primitives ------------------------------------------------------------

def rrect(c, x, y, w, h, r):
    """Rounded rectangle path. Degrades to a plain rectangle when r is 0."""
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    c.new_sub_path()
    if r <= 0:
        c.rectangle(x, y, w, h)
        return
    c.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    c.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    c.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    c.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    c.close_path()


def raised(c, theme, x, y, w, h, fill, line="LINE", elev=0.0, radius=R_STAMP,
           border=BORDER, shadow_role=None):
    """A bordered card with a hard offset shadow, in device pixels.

    The border is painted as two fills (outer in the line colour, inner in the
    fill) instead of a stroke, so a 2px rule stays two crisp pixels wide.
    fill may be None for an outline-only element.
    """
    rad = px(radius)
    b = px(border) if border else 0
    if elev > 0.05:
        rrect(c, x + elev, y + elev, w, h, rad)
        source(c, theme, shadow_role or line)
        c.fill()
    if b:
        rrect(c, x, y, w, h, rad)
        source(c, theme, line)
        if fill is None:
            rrect(c, x + b, y + b, w - 2 * b, h - 2 * b, max(0, rad - b))
            c.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
            c.fill()
            c.set_fill_rule(cairo.FILL_RULE_WINDING)
            return
        c.fill()
    if fill is not None:
        rrect(c, x + b, y + b, w - 2 * b, h - 2 * b, max(0, rad - b))
        source(c, theme, fill)
        c.fill()


_TILES = {}


def _dot_tile(colour, alpha, grid, radius):
    key = (colour, alpha, grid, radius)
    tile = _TILES.get(key)
    if tile is None:
        n = max(2, int(round(grid)))
        tile = cairo.ImageSurface(cairo.FORMAT_ARGB32, n, n)
        tc = cairo.Context(tile)
        r, g, b = rgb(colour)
        tc.set_source_rgba(r, g, b, alpha)
        tc.arc(n / 2.0, n / 2.0, radius, 0, 2 * math.pi)
        tc.fill()
        tile.flush()
        _TILES[key] = tile
    return tile


def halftone(c, x, y, w, h, colour, alpha=0.18, grid=None, radius=None):
    """Round Ben-Day dots on a fixed grid, clipped to the box.

    One repeating surface pattern: a single paint, not hundreds of arcs. The
    pattern origin is the surface origin, so neighbouring boxes share one
    continuous screen.
    """
    grid = grid or DOT_GRID * SCALE
    radius = radius or DOT_R * SCALE
    pat = cairo.SurfacePattern(_dot_tile(colour, alpha, grid, radius))
    pat.set_extend(cairo.EXTEND_REPEAT)
    c.save()
    c.rectangle(x, y, w, h)
    c.clip()
    c.set_source(pat)
    c.paint()
    c.restore()


def balloon_path(c, x, y, w, h, r, tail_x, tail_w, tail_h):
    """A panel with a speech tail rising from its top edge, as ONE outline.

    Drawing the tail as a separate triangle leaves a seam where two strokes
    meet; sharing the outline is what makes it read as printed.
    """
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    tx = max(x + r + tail_w, min(x + w - r - tail_w, tail_x))
    c.new_sub_path()
    c.move_to(x + r, y)
    c.line_to(tx - tail_w, y)
    c.line_to(tx + tail_w * 0.15, y - tail_h)
    c.line_to(tx, y)
    c.line_to(x + w - r, y)
    c.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    c.line_to(x + w, y + h - r)
    c.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    c.line_to(x + r, y + h)
    c.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    c.line_to(x, y + r)
    c.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    c.close_path()


def burst(c, cx, cy, radius, spikes=12, inner=0.62, spin=-12.0):
    """A starburst path. Callers fill and stroke it (mitred, never rounded)."""
    c.new_sub_path()
    for i in range(spikes * 2):
        a = math.radians(spin) + i * math.pi / spikes
        rr = radius if i % 2 == 0 else radius * inner
        x, y = cx + rr * math.cos(a), cy + rr * math.sin(a)
        if i:
            c.line_to(x, y)
        else:
            c.move_to(x, y)
    c.close_path()


# ---- icons -----------------------------------------------------------------
# Lucide icons (ISC licence, lucide.dev): the same set the site draws, as
# 24x24 stroke paths. Parsed once, replayed at any size.

ICONS = {
    "skull": ("m12.5 17-.5-1-.5 1h1z",
              "M15 22a1 1 0 0 0 1-1v-1a2 2 0 0 0 1.56-3.25 8 8 0 1 0-11.12 0"
              "A2 2 0 0 0 8 20v1a1 1 0 0 0 1 1z",
              "M16 12a1 1 0 1 1-2 0a1 1 0 1 1 2 0z",
              "M10 12a1 1 0 1 1-2 0a1 1 0 1 1 2 0z"),
    "lock": ("M5 11h14a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7"
             "a2 2 0 0 1 2-2z",
             "M7 11V7a5 5 0 0 1 10 0v4"),
    "network": ("M17 16h4a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1v-4"
                "a1 1 0 0 1 1-1z",
                "M3 16h4a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-4"
                "a1 1 0 0 1 1-1z",
                "M10 2h4a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1V3"
                "a1 1 0 0 1 1-1z",
                "M5 16v-3a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v3",
                "M12 12V8"),
    "crosshair": ("M22 12a10 10 0 1 1-20 0a10 10 0 1 1 20 0z",
                  "M22 12h-4", "M6 12H2", "M12 6V2", "M12 22v-4"),
    "clock": ("M22 12a10 10 0 1 1-20 0a10 10 0 1 1 20 0z",
              "M12 6v6l4 2"),
    "bell-off": ("M8.7 3A6 6 0 0 1 18 8a21.3 21.3 0 0 0 .6 5",
                 "M17 17H3s3-2 3-9a4.67 4.67 0 0 1 .3-1.7",
                 "M10.3 21a1.94 1.94 0 0 0 3.4 0",
                 "m2 2 20 20"),
    "pause": ("M6 4h4v16H6z", "M14 4h4v16h-4z"),
}

_TOKEN = re.compile(r"[MmLlHhVvCcSsAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_ARGC = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "A": 7, "Z": 0}
_PARSED = {}


def _parse(d):
    """SVG path data -> absolute ops: ('M',x,y) ('L',x,y) ('C',...) ('A',...) ('Z',)."""
    toks = _TOKEN.findall(d)
    ops = []
    i, cmd = 0, None
    x = y = sx = sy = 0.0
    lcx = lcy = None
    while i < len(toks):
        t = toks[i]
        if t.isalpha():
            cmd = t
            i += 1
            if cmd in "Zz":
                ops.append(("Z",))
                x, y = sx, sy
                lcx = lcy = None
                continue
        if cmd is None:
            break
        up = cmd.upper()
        n = _ARGC[up]
        a = [float(v) for v in toks[i:i + n]]
        if len(a) < n:
            break
        i += n
        rel = cmd.islower()
        if up == "M":
            x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
            sx, sy = x, y
            ops.append(("M", x, y))
            cmd = "l" if rel else "L"      # implicit lineto after a moveto
            lcx = lcy = None
        elif up == "L":
            x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
            ops.append(("L", x, y))
            lcx = lcy = None
        elif up == "H":
            x = x + a[0] if rel else a[0]
            ops.append(("L", x, y))
            lcx = lcy = None
        elif up == "V":
            y = y + a[0] if rel else a[0]
            ops.append(("L", x, y))
            lcx = lcy = None
        elif up in "CS":
            if up == "S":
                c1x, c1y = (2 * x - lcx, 2 * y - lcy) if lcx is not None else (x, y)
                c2x, c2y, ex, ey = a
                if rel:
                    c2x, c2y, ex, ey = x + c2x, y + c2y, x + ex, y + ey
            else:
                c1x, c1y, c2x, c2y, ex, ey = a
                if rel:
                    c1x, c1y, c2x, c2y = x + c1x, y + c1y, x + c2x, y + c2y
                    ex, ey = x + ex, y + ey
            ops.append(("C", c1x, c1y, c2x, c2y, ex, ey))
            lcx, lcy = c2x, c2y
            x, y = ex, ey
        elif up == "A":
            rx, ry, phi, large, sweep, ex, ey = a
            if rel:
                ex, ey = x + ex, y + ey
            ops.append(("A", x, y, rx, ry, phi, int(large), int(sweep), ex, ey))
            x, y = ex, ey
            lcx = lcy = None
    return ops


def _arc(c, x1, y1, rx, ry, phi, large, sweep, x2, y2):
    """SVG endpoint arc -> Cairo centre arc (SVG 1.1 implementation notes F.6)."""
    if rx == 0 or ry == 0 or (x1 == x2 and y1 == y2):
        c.line_to(x2, y2)
        return
    rx, ry = abs(rx), abs(ry)
    cp, sp = math.cos(math.radians(phi)), math.sin(math.radians(phi))
    dx, dy = (x1 - x2) / 2.0, (y1 - y2) / 2.0
    x1p, y1p = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1:
        s = math.sqrt(lam)
        rx, ry = rx * s, ry * s
    num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    co = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        co = -co
    cxp, cyp = co * rx * y1p / ry, -co * ry * x1p / rx
    cx = cp * cxp - sp * cyp + (x1 + x2) / 2.0
    cy = sp * cxp + cp * cyp + (y1 + y2) / 2.0
    ux, uy = (x1p - cxp) / rx, (y1p - cyp) / ry
    vx, vy = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    t1 = math.atan2(uy, ux)
    dt = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    c.save()
    c.translate(cx, cy)
    c.rotate(math.radians(phi))
    c.scale(rx, ry)
    if sweep:
        c.arc(0, 0, 1, t1, t1 + dt)
    else:
        c.arc_negative(0, 0, 1, t1, t1 + dt)
    c.restore()


def icon(c, name, x, y, size, colour_rgb, stroke=2.0):
    """Stroke a lucide icon into the size x size box at (x, y)."""
    paths = _PARSED.get(name)
    if paths is None:
        paths = _PARSED[name] = [_parse(d) for d in ICONS.get(name, ())]
    k = size / 24.0
    c.save()
    c.translate(x, y)
    c.scale(k, k)
    c.new_path()
    for ops in paths:
        for op in ops:
            kind = op[0]
            if kind == "M":
                c.move_to(op[1], op[2])
            elif kind == "L":
                c.line_to(op[1], op[2])
            elif kind == "C":
                c.curve_to(*op[1:])
            elif kind == "A":
                _arc(c, *op[1:])
            else:
                c.close_path()
    c.restore()
    c.set_source_rgb(*colour_rgb)
    c.set_line_width(max(1.0, stroke * k))
    c.set_line_cap(cairo.LINE_CAP_ROUND)
    c.set_line_join(cairo.LINE_JOIN_ROUND)
    c.stroke()


# ---- text ------------------------------------------------------------------

_pango = None
_FONTS = {}
_LAYOUTS = {}


def _text_api():
    """Import Pango lazily and build one shared context for every layout."""
    global _pango
    if _pango is None:
        import gi
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
        ctx = PangoCairo.FontMap.get_default().create_context()
        opts = cairo.FontOptions()
        opts.set_antialias(cairo.ANTIALIAS_GRAY)
        opts.set_hint_style(cairo.HINT_STYLE_SLIGHT)
        opts.set_hint_metrics(cairo.HINT_METRICS_ON)
        PangoCairo.context_set_font_options(ctx, opts)
        PangoCairo.context_set_resolution(ctx, 96.0)
        _pango = (Pango, PangoCairo, ctx)
    return _pango


def _font(face, size, weight):
    key = (face, size, weight)
    desc = _FONTS.get(key)
    if desc is None:
        Pango = _text_api()[0]
        desc = Pango.FontDescription()
        desc.set_family(face)
        desc.set_absolute_size(size * SCALE * Pango.SCALE)
        desc.set_weight(Pango.Weight(weight))
        _FONTS[key] = desc
    return desc


def layout(text, face, size, weight=400, tracking=0.0, width=None, lines=1,
           markup=False, align=0):
    """A cached Pango layout. width is in device pixels; lines<=0 is unbounded.

    Layouts are keyed by everything that shapes them, so a frame that repeats
    the previous frame's text does no text shaping at all.
    """
    key = (text, face, size, weight, tracking, width, lines, markup, align)
    lay = _LAYOUTS.get(key)
    if lay is not None:
        return lay
    Pango, _PangoCairo, ctx = _text_api()
    lay = Pango.Layout.new(ctx)
    lay.set_font_description(_font(face, size, weight))
    if tracking:
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_letter_spacing_new(
            int(tracking * SCALE * Pango.SCALE)))
        lay.set_attributes(attrs)
    if width is not None:
        lay.set_width(int(max(1, width) * Pango.SCALE))
        lay.set_ellipsize(Pango.EllipsizeMode.END)
        if lines != 1:
            lay.set_wrap(Pango.WrapMode.WORD_CHAR)
            if lines > 1:
                lay.set_height(-lines)
        else:
            lay.set_single_paragraph_mode(True)
    if align:
        lay.set_alignment(Pango.Alignment.CENTER if align == 1
                          else Pango.Alignment.RIGHT)
    if markup:
        lay.set_markup(text, -1)
    else:
        lay.set_text(text, -1)
    if len(_LAYOUTS) > 384:
        _LAYOUTS.clear()
    _LAYOUTS[key] = lay
    return lay


def size_of(lay):
    """(width, height) in device pixels, from the logical extents."""
    return lay.get_pixel_size()


def ink_box(lay):
    """(top, height) of the inked glyphs, in pixels from the layout top.

    Centring by logical height leaves capitals sitting low, because the line
    box reserves descender space. Uppercase labels centre on their ink.
    """
    ink, _logical = lay.get_pixel_extents()
    return ink.y, ink.height


def show(c, lay, x, y, colour_rgb, alpha=1.0):
    _Pango, PangoCairo, _ctx = _text_api()
    if alpha >= 1.0:
        c.set_source_rgb(*colour_rgb)
    else:
        c.set_source_rgba(colour_rgb[0], colour_rgb[1], colour_rgb[2], alpha)
    c.move_to(x, y)
    PangoCairo.show_layout(c, lay)


def escape(text):
    """Escape plain text for Pango markup."""
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))
