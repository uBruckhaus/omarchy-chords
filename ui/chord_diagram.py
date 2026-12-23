"""The chord box diagram used everywhere (port of chord_diagram.dart).

Sheet row, Practice, settings preview; the PDF draws the same layout with :class:`DiagramLayout`:
six strings, four or five frets, x/o above the nut, finger dots with their numbers, a barre bar,
the root marked by a ring. Left-handed mirrors the strings. ``pop`` 0→1 lets the finger dots pop
in one after another (Practice).

This module also holds the small drawing helpers the other ui-sheet painters share (colours of
the theme as a Material-like scheme, Pango text on cairo, rounded rectangles, easing curves,
translations, chord/key names); they have no Dart file of their own (Flutter has them built in).
"""

from __future__ import annotations

import math

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gtk, Pango, PangoCairo  # noqa: E402

# --- translations --------------------------------------------------------------------------------

try:  # the core's catalogs (8 languages)
    from chords.i18n import tr as _core_tr
except Exception:  # pragma: no cover - the core not there yet
    _core_tr = None


def tr(text: str) -> str:
    """``text`` in the interface language (Dart ``tr``)."""
    if _core_tr is None:
        return text
    try:
        return _core_tr(text)
    except Exception:
        return text


def trf(text: str, values=()) -> str:
    """Dart ``trf(text, [values])``: the translation with ``{0}``, ``{1}`` … filled in."""
    out = tr(text)
    for i, v in enumerate(values):
        out = out.replace("{%d}" % i, f"{v}")
    return out


# --- names ---------------------------------------------------------------------------------------

def naming_of(setting):
    """Settings › Note names (``letters``, ``solfege``, ``german``) as the core's naming."""
    try:
        from ui.core_bridge import naming_of as shell_naming_of
        return shell_naming_of(setting)
    except Exception:
        pass
    from chords.theory import NoteNaming
    if setting == "german":
        return NoteNaming.german
    if setting == "solfege":
        return NoteNaming.solfege
    return NoteNaming.standard


def chord_name(chord, naming=None) -> str:
    """``chord`` in Settings › Note names (labels.dart ``chordName``)."""
    try:
        from ui.labels import chord_name as shell_chord_name
        return shell_chord_name(chord, naming)
    except Exception:
        pass
    try:
        return chord.spell(naming=naming) if naming is not None else chord.spell()
    except Exception:
        return f"{chord}"


def key_name(key, naming=None) -> str:
    """A key like "G" or "Em" in the chosen note names; '' when unknown."""
    if key is None:
        return ""
    try:
        from ui.labels import key_name as shell_key_name
        return shell_key_name(key, naming)
    except Exception:
        pass
    try:
        return key.spell(naming=naming) if naming is not None else key.spell()
    except Exception:
        return f"{key}"


def duration_label(seconds: float) -> str:
    """``m:ss`` (labels.dart ``durationLabel``)."""
    try:
        from ui.labels import duration_label as shell_duration_label
        return shell_duration_label(seconds)
    except Exception:
        pass
    s = int(math.floor(seconds + 0.5)) if seconds >= 0 else -int(math.floor(-seconds + 0.5))
    return f"{s // 60}:{s % 60:02d}"


# --- colours -------------------------------------------------------------------------------------

_RGBA_CACHE: dict = {}


def rgba(value, alpha: float | None = None) -> tuple[float, float, float, float]:
    """A colour ('#rgb', '#rrggbb', '#rrggbbaa', (r, g, b[, a]) floats or ints, Gdk.RGBA) as RGBA floats;
    ``alpha`` replaces the alpha (Flutter ``withValues(alpha:)``). Hex strings are parsed once (the
    painters ask for the same few colours thousands of times a second)."""
    if isinstance(value, str):
        key = (value, alpha)
        hit = _RGBA_CACHE.get(key)
        if hit is None:
            if len(_RGBA_CACHE) > 4096:
                _RGBA_CACHE.clear()
            hit = _RGBA_CACHE[key] = _rgba(value, alpha)
        return hit
    if isinstance(value, tuple) and len(value) == 4 and alpha is None and all(type(v) is float for v in value):
        return value
    return _rgba(value, alpha)


def _rgba(value, alpha: float | None = None) -> tuple[float, float, float, float]:
    if value is None:
        r = g = b = 0.0
        a = 0.0
    elif isinstance(value, str):
        h = value.strip().lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        try:
            r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
            a = int(h[6:8], 16) / 255 if len(h) >= 8 else 1.0
        except ValueError:
            r = g = b = 0.5
            a = 1.0
    elif hasattr(value, "red") and hasattr(value, "alpha"):
        r, g, b, a = value.red, value.green, value.blue, value.alpha
    else:
        vals = list(value)
        if any(v > 1 for v in vals[:3]):
            vals = [v / 255 for v in vals[:3]] + vals[3:]
        r, g, b = (float(v) for v in vals[:3])
        a = float(vals[3]) if len(vals) > 3 else 1.0
    if alpha is not None:
        a = alpha
    return (r, g, b, a)


def lerp_color(a, b, t: float):
    """Flutter ``Color.lerp``."""
    ca, cb = rgba(a), rgba(b)
    t = max(0.0, min(1.0, t))
    return tuple(ca[i] + (cb[i] - ca[i]) * t for i in range(4))


def to_hex(c) -> str:
    r, g, b, a = rgba(c)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


#: The look without a theme module (the manual's dark look).
DARK_SCHEME = {
    "brightness": "dark",
    "primary": "#d9a066", "on_primary": "#1b1f21",
    "secondary": "#9aa5ab", "on_secondary": "#1b1f21",
    "secondary_container": "#33393c", "on_secondary_container": "#dfe3e5",
    "tertiary": "#8fbf8f",
    "surface": "#13181a", "on_surface": "#d6dadc", "on_surface_variant": "#8d979c",
    "surface_container_low": "#1a2023", "surface_container": "#1e2427",
    "surface_container_high": "#252c30", "surface_container_highest": "#2e363a",
    "outline": "#5f696e", "outline_variant": "#394246",
    "error": "#e06c75", "error_container": "#4a2226", "on_error_container": "#f5d0d3",
    "fresh": "#c88800",
}

LIGHT_SCHEME = {
    "brightness": "light",
    "primary": "#b5651d", "on_primary": "#ffffff",
    "secondary": "#5b6469", "on_secondary": "#ffffff",
    "secondary_container": "#dde3e6", "on_secondary_container": "#1b1f21",
    "tertiary": "#3f7f4f",
    "surface": "#fbfaf8", "on_surface": "#1c1f21", "on_surface_variant": "#5d666b",
    "surface_container_low": "#f3f2ef", "surface_container": "#eeedea",
    "surface_container_high": "#e8e7e4", "surface_container_highest": "#e1e0dc",
    "outline": "#79838a", "outline_variant": "#c8cdd0",
    "error": "#ba1a1a", "error_container": "#ffdad6", "on_error_container": "#410002",
    "fresh": "#c88800",
}


def _from_shell_palette(p: dict, dark: bool) -> dict:
    """ui/theme.py's palette (background, foreground, accent, muted, …) as the Material-like keys
    the painters were written for."""
    from ui.theme import on_color
    bg = p.get("background") or ("#13181a" if dark else "#fbfaf8")
    fg = p.get("foreground") or ("#d6dadc" if dark else "#1c1f21")
    accent = p.get("accent") or ("#d9a066" if dark else "#b5651d")
    muted = p.get("muted") or lerp_color(fg, bg, .4)
    surface = p.get("surface") or lerp_color(bg, fg, .05)
    high = p.get("surface_high") or lerp_color(bg, fg, .12)
    outline = p.get("outline") or lerp_color(fg, bg, .6)
    red = p.get("red") or "#e06c75"
    green = p.get("green") or "#8fbf8f"
    return {
        "brightness": "dark" if dark else "light",
        "primary": accent,
        "on_primary": on_color(accent),
        "primary_text": p.get("accent_text") or accent,
        "secondary": muted,
        "on_secondary": on_color(muted),
        "secondary_container": p.get("selection") or high,
        "on_secondary_container": fg,
        "tertiary": green,
        "on_tertiary": on_color(green),
        "surface": bg,
        "on_surface": fg,
        "on_surface_variant": muted,
        "surface_container_low": surface,
        "surface_container": lerp_color(surface, high, .5),
        "surface_container_high": high,
        "surface_container_highest": lerp_color(high, fg, .06),
        "outline": outline,
        "outline_variant": lerp_color(outline, bg, .45),
        "error": red,
        "on_error": on_color(red),
        "error_container": lerp_color(red, bg, .75),
        "on_error_container": fg,
        "fresh": p.get("yellow") or p.get("orange") or "#c88800",
    }


def color_scheme(colors: dict | None = None) -> dict:
    """The colours to paint with: the live theme (ui/theme.py) when there is one, else the dark
    default; ``colors`` overrides single keys (tests, previews)."""
    scheme = None
    if colors is None or "primary" not in colors or len(colors) < 8:
        try:
            from ui import theme
            dark = True
            try:
                dark = bool(theme.is_dark())
            except Exception:
                pass
            for name in ("color_scheme", "scheme"):
                fn = getattr(theme, name, None)
                if callable(fn):
                    scheme = dict(fn())
                    break
            if scheme is None and callable(getattr(theme, "colors", None)):
                scheme = _from_shell_palette(dict(theme.colors()), dark)
        except Exception:
            scheme = None
    if scheme is None:
        scheme = dict(DARK_SCHEME)
    else:
        base = DARK_SCHEME if scheme.get("brightness", "dark") == "dark" else LIGHT_SCHEME
        scheme = {**base, **scheme}
    if colors:
        scheme.update(colors)
    return scheme


def text_accent(scheme: dict):
    """The accent for text: ``primary_text`` (≥ 4.5:1 on the page, ui/theme.py) when the scheme has
    it; ``primary`` (3:1, fills and lines) is too light for words in light mode (UX A1)."""
    return scheme.get("primary_text") or scheme["primary"]


def is_dark(scheme: dict) -> bool:
    return scheme.get("brightness", "dark") == "dark"


def corner_radius(kind: str = "control") -> float:
    """Settings › Corners: the theme's radius (control ~ 12, small ~ 8)."""
    try:
        from ui import theme
        r = float(theme.radius())
        return r if kind == "control" else max(2.0, r * .66)
    except Exception:
        return 10.0 if kind == "control" else 6.0


def reduced_motion() -> bool:
    """The desktop's reduce-animations setting (GTK ``gtk-enable-animations`` off)."""
    try:
        from ui import theme
        fn = getattr(theme, "reduced_motion", None)
        if callable(fn):
            return bool(fn())
    except Exception:
        pass
    try:
        s = Gtk.Settings.get_default()
        return s is not None and not s.get_property("gtk-enable-animations")
    except Exception:
        return False


_FONT = []


def font_family() -> str | None:
    """The theme's font, else the desktop's (gtk-font-name), else Sans."""
    try:
        from ui import theme
        fn = getattr(theme, "font_family", None)
        if callable(fn):
            f = fn()
            if f:
                return f
    except Exception:
        pass
    if not _FONT:
        fam = "Sans"
        try:
            st = Gtk.Settings.get_default()
            name = st.get_property("gtk-font-name") if st is not None else None
            if name:
                fam = Pango.FontDescription.from_string(name).get_family() or fam
        except Exception:
            pass
        _FONT.append(fam)
    return _FONT[0]


MONO = "monospace"


# --- cairo helpers -------------------------------------------------------------------------------

def set_color(cr, c, alpha: float | None = None) -> None:
    cr.set_source_rgba(*rgba(c, alpha))


def rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2, h / 2))
    if r <= 0:
        cr.rectangle(x, y, w, h)
        return
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def fill_rrect(cr, x, y, w, h, r, color) -> None:
    rounded_rect(cr, x, y, w, h, r)
    set_color(cr, color)
    cr.fill()


def stroke_rrect(cr, x, y, w, h, r, color, width: float = 1.0) -> None:
    rounded_rect(cr, x, y, w, h, r)
    set_color(cr, color)
    cr.set_line_width(width)
    cr.stroke()


def line(cr, x1, y1, x2, y2, color, width: float = 1.0, cap=cairo.LINE_CAP_BUTT) -> None:
    set_color(cr, color)
    cr.set_line_width(width)
    cr.set_line_cap(cap)
    cr.move_to(x1, y1)
    cr.line_to(x2, y2)
    cr.stroke()


def circle(cr, cx, cy, r, color, *, stroke: float | None = None) -> None:
    if r <= 0:
        return
    cr.new_sub_path()
    cr.arc(cx, cy, r, 0, 2 * math.pi)
    set_color(cr, color)
    if stroke is None:
        cr.fill()
    else:
        cr.set_line_width(stroke)
        cr.stroke()


_measure_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
_LAYOUTS: dict = {}
_LAYOUTS_MAX = 3000
_FAMILY = {"at": -1.0, "name": None}


def _family_now() -> str | None:
    """font_family(), looked up at most twice a second (it reads GTK settings and parses a font)."""
    import time as _time
    now = _time.monotonic()
    if now - _FAMILY["at"] > .5:
        _FAMILY["name"] = font_family()
        _FAMILY["at"] = now
    return _FAMILY["name"]


def clear_text_cache() -> None:
    """Forget the cached layouts (the font or the theme changed)."""
    _LAYOUTS.clear()
    _FAMILY["at"] = -1.0


def text_layout(cr, text: str, size: float, *, weight: int = 400, italic: bool = False,
                family: str | None = None, max_width: float | None = None, ellipsize: bool = True,
                wrap: bool = False):
    """A Pango layout of ``text`` at ``size`` px (one line, ellipsized to ``max_width``).

    Layouts are cached by their text and look (the lanes draw the same chips and names every
    frame); a cached one is updated to ``cr``'s font options before it is used, so it draws the
    same as a fresh one. Callers must not change a returned layout."""
    fam = family or _family_now()
    mw = None if max_width is None or max_width >= 1e8 else int(max(0.0, max_width))
    key = (text, round(float(size), 2), int(weight), bool(italic), fam, mw, bool(ellipsize), bool(wrap))
    layout = _LAYOUTS.get(key)
    if layout is not None:
        if cr is not None:
            PangoCairo.update_layout(cr, layout)
        return layout
    layout = PangoCairo.create_layout(cr if cr is not None else cairo.Context(_measure_surface))
    desc = Pango.FontDescription()
    if fam:
        desc.set_family(fam)
    desc.set_absolute_size(max(1.0, size) * Pango.SCALE)
    desc.set_weight(Pango.Weight(int(weight)) if int(weight) in (100, 200, 300, 400, 500, 600, 700, 800, 900) else Pango.Weight.NORMAL)
    if italic:
        desc.set_style(Pango.Style.ITALIC)
    layout.set_font_description(desc)
    layout.set_text(text, -1)
    if mw is not None:
        layout.set_width(int(mw * Pango.SCALE))
        if wrap:
            layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        elif ellipsize:
            layout.set_ellipsize(Pango.EllipsizeMode.END)
    if len(_LAYOUTS) >= _LAYOUTS_MAX:
        _LAYOUTS.clear()
    _LAYOUTS[key] = layout
    return layout


# --- cached sprites (a drawing kept as a small image and painted again) ---------------------------

_SPRITES: dict = {}
_SPRITE_BYTES = {"n": 0}
_SPRITE_BUDGET = 48 * 1024 * 1024


def clear_sprites() -> None:
    _SPRITES.clear()
    _SPRITE_BYTES["n"] = 0


def sprite(key, width: float, height: float, draw, scale: float = 1.0):
    """A cairo image of ``draw(cr, width, height)`` (``width`` × ``height`` user units at the device
    ``scale``), cached under ``key``; None for an empty size. Painting it again costs one blit
    instead of the Python drawing calls."""
    w, h = int(math.ceil(width)), int(math.ceil(height))
    if w <= 0 or h <= 0 or w > 4096 or h > 4096:
        return None
    sc = max(1.0, float(scale or 1.0))
    # the font family too: a sprite with text drawn in the old font is never reused
    full = (key, w, h, sc, _family_now())
    img = _SPRITES.get(full)
    if img is not None:
        return img
    pw, ph = int(math.ceil(w * sc)), int(math.ceil(h * sc))
    img = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
    img.set_device_scale(sc, sc)
    c = cairo.Context(img)
    draw(c, width, height)
    img.flush()
    size = pw * ph * 4
    if _SPRITE_BYTES["n"] + size > _SPRITE_BUDGET:
        clear_sprites()
    _SPRITES[full] = img
    _SPRITE_BYTES["n"] += size
    return img


def snap(v: float, scale: float = 1.0) -> float:
    """``v`` on the device pixel grid (a sprite painted there stays sharp)."""
    sc = max(1.0, float(scale or 1.0))
    return round(v * sc) / sc


def paint_sprite(cr, img, x: float, y: float, scale: float = 1.0) -> None:
    if img is None:
        return
    cr.set_source_surface(img, snap(x, scale), snap(y, scale))
    cr.paint()


def device_scale(cr) -> float:
    """The device scale of ``cr``'s target (2 on a HiDPI screen, 1 for an image in a test)."""
    try:
        sx, _sy = cr.get_target().get_device_scale()
        return max(1.0, float(sx))
    except Exception:
        return 1.0


def layout_size(layout) -> tuple[float, float]:
    _ink, logical = layout.get_pixel_extents()
    return float(logical.width), float(logical.height)


def measure_text(text: str, size: float, **kw) -> tuple[float, float]:
    return layout_size(text_layout(None, text, size, **kw))


def draw_text(cr, text: str, x: float, y: float, size: float, color, *, center: bool = False,
              weight: int = 400, bold: bool = False, italic: bool = False, family: str | None = None,
              max_width: float | None = None) -> tuple[float, float]:
    """``text`` with its top-left at (x, y), or its centre there with ``center``; returns its size."""
    layout = text_layout(cr, text, size, weight=700 if bold else weight, italic=italic, family=family,
                         max_width=max_width)
    w, h = layout_size(layout)
    if center:
        x -= w / 2
        y -= h / 2
    set_color(cr, color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    cr.new_path()
    return w, h


# --- easing --------------------------------------------------------------------------------------

def ease_out_back(t: float) -> float:
    """Flutter ``Curves.easeOutBack`` (overshoot 1.70158)."""
    if t <= 0:
        return 0.0
    if t >= 1:
        return 1.0
    s = 1.70158
    t -= 1
    return t * t * ((s + 1) * t + s) + 1


def ease_out(t: float) -> float:
    """Flutter ``Curves.easeOut`` (cubic 0.0, 0.0, 0.58, 1.0) approximated."""
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 2.2


# --- the diagram ---------------------------------------------------------------------------------

STANDARD_TUNING = [4, 9, 2, 7, 11, 4]


def _standard_tuning():
    try:
        from chords.shapes import standard_tuning
        return list(standard_tuning)
    except Exception:
        return STANDARD_TUNING


def shape_for(chord, prefer_open: bool = True):
    """The core's voicing for ``chord`` (``GuitarShapes.shape_for``), None when it has none."""
    try:
        from chords.shapes import GuitarShapes
    except Exception:
        return None
    try:
        return GuitarShapes.shape_for(chord, prefer_open=prefer_open)
    except TypeError:
        return GuitarShapes.shape_for(chord)


def _barre_to(b) -> int:
    for name in ("to_string_index", "to_string"):
        v = getattr(b, name, None)
        if isinstance(v, int):
            return v
    return 5


class DiagramLayout:
    """Where things go in a diagram ``width`` × ``height`` (shared by the painter and the PDF)."""

    def __init__(self, width: float, height: float, shape, left_handed: bool = False, frets: int = 4):
        self.width = float(width)
        self.height = float(height)
        self.shape = shape
        self.left_handed = left_handed
        self.frets = frets

    # room above the nut for x/o and at the left for the "5fr" label
    @property
    def top(self) -> float:
        return self.height * .16

    @property
    def left(self) -> float:
        return self.width * .2

    @property
    def right(self) -> float:
        return self.width * .08

    @property
    def bottom(self) -> float:
        return self.height * .04

    @property
    def grid_width(self) -> float:
        return self.width - self.left - self.right

    @property
    def grid_height(self) -> float:
        return self.height - self.top - self.bottom

    @property
    def string_gap(self) -> float:
        return self.grid_width / 5

    @property
    def fret_gap(self) -> float:
        return self.grid_height / self.frets

    @property
    def dot_radius(self) -> float:
        return min(self.string_gap, self.fret_gap) * .42

    def string_x(self, s: int) -> float:
        """x of string ``s`` (0 = low E): low E at the left, or at the right when left-handed."""
        return self.left + self.string_gap * ((5 - s) if self.left_handed else s)

    def fret_y(self, f: int) -> float:
        """y of the middle of fret ``f`` (absolute fret number) in the window from base_fret."""
        return self.top + self.fret_gap * (f - self.shape.base_fret + .5)

    @property
    def fret_lines(self) -> list[float]:
        """Fret lines' y, the nut first."""
        return [self.top + self.fret_gap * i for i in range(self.frets + 1)]

    def dot(self, s: int) -> tuple[float, float]:
        return (self.string_x(s), self.fret_y(self.shape.frets[s]))


class ChordDiagramColors:
    def __init__(self, grid, dot, on_dot, muted, label, root):
        self.grid, self.dot, self.on_dot, self.muted, self.label, self.root = grid, dot, on_dot, muted, label, root

    def __eq__(self, other):
        return isinstance(other, ChordDiagramColors) and vars(self) == vars(other)

    __hash__ = None

    @classmethod
    def of(cls, scheme: dict, highlight: bool = False) -> "ChordDiagramColors":
        return cls(
            grid=rgba(scheme["on_surface"], .55),
            dot=scheme["primary"] if highlight else scheme["on_surface"],
            on_dot=scheme["on_primary"] if highlight else scheme["surface"],
            muted=scheme["on_surface_variant"],
            label=scheme["on_surface_variant"],
            root=scheme["primary"],
        )

    @classmethod
    def inverse(cls, scheme: dict) -> "ChordDiagramColors":
        """Painted over an accent-coloured block (the lit chord of the timeline)."""
        return cls(
            grid=rgba(scheme["on_primary"], .72),
            dot=scheme["on_primary"],
            on_dot=scheme["primary"],
            muted=rgba(scheme["on_primary"], .8),
            label=scheme["on_primary"],
            root=scheme["on_primary"],
        )

    @classmethod
    def lane(cls, scheme: dict) -> "ChordDiagramColors":
        return cls(
            grid=rgba(scheme["on_surface"], .58),
            dot=scheme["on_surface"],
            on_dot=scheme["surface"],
            muted=scheme["on_surface_variant"],
            label=scheme["on_surface_variant"],
            root=scheme["primary"],
        )


class ChordDiagramPainter:
    """Paints a guitar shape into a cairo context of ``width`` × ``height``."""

    def __init__(self, shape, colors: ChordDiagramColors, root: int | None = None, left_handed: bool = False,
                 pop: float = 1.0, show_fingers: bool = True, font_family: str | None = None, capo: int = 0):
        self.shape = shape
        self.colors = colors
        self.root = root
        self.left_handed = left_handed
        self.pop = pop
        self.show_fingers = show_fingers
        self.font_family = font_family
        self.capo = capo

    @staticmethod
    def dot_scale(i: int, n: int, t: float) -> float:
        """The scale (0…~1.15) of dot ``i`` of ``n`` at pop progress ``t``: one after another,
        with a little overshoot."""
        if t >= 1:
            return 1.0
        start = 0.0 if n <= 1 else i / n * .55
        local = max(0.0, min(1.0, (t - start) / .45))
        return ease_out_back(local)

    # the drawing primitives (tests count them)
    def _line(self, cr, x1, y1, x2, y2, color, width, cap=cairo.LINE_CAP_BUTT):
        line(cr, x1, y1, x2, y2, color, width, cap)

    def _circle(self, cr, cx, cy, r, color, stroke=None):
        circle(cr, cx, cy, r, color, stroke=stroke)

    def _rrect(self, cr, x, y, w, h, r, color):
        fill_rrect(cr, x, y, w, h, r, color)

    def _text(self, cr, text, x, y, size, color, bold=False):
        draw_text(cr, text, x, y, max(6.0, size), color, center=True, weight=700 if bold else 500,
                  family=self.font_family)

    def lowest_root(self) -> int | None:
        """The lowest sounding string that plays the root."""
        if self.root is None:
            return None
        tuning = _standard_tuning()
        for s in range(6):
            f = self.shape.frets[s]
            if f >= 0 and (tuning[s] + f) % 12 == self.root:
                return s
        return None

    def paint(self, cr, width: float, height: float) -> None:
        shape, colors = self.shape, self.colors
        lay = DiagramLayout(width, height, shape, left_handed=self.left_handed)
        stroke = max(1.0, width / 90)
        for s in range(6):
            x = lay.string_x(s)
            gauge = 1.3 - (s / 5.0) * 0.45
            self._line(cr, x, lay.top, x, lay.top + lay.grid_height, colors.grid, stroke * gauge)
        for i, y in enumerate(lay.fret_lines):
            nut = i == 0 and shape.base_fret == 1
            nut_col = colors.root if (nut and self.capo > 0) else colors.grid
            self._line(cr, lay.left - stroke / 2, y, lay.left + lay.grid_width + stroke / 2, y, nut_col,
                       stroke * 3.5 if nut else stroke)
        if shape.base_fret > 1:
            self._text(cr, f"{shape.base_fret}fr", lay.left * .45, lay.fret_y(shape.base_fret), lay.fret_gap * .42,
                       colors.label)
        elif self.capo > 0:
            self._text(cr, f"C{self.capo}", lay.left * .45, lay.top + stroke, lay.fret_gap * .36,
                       colors.root, bold=True)
        # x and o above the nut
        mark = lay.top * .32
        root_string = self.lowest_root()
        for s in range(6):
            cx, cy = lay.string_x(s), lay.top * .5
            f = shape.frets[s]
            if f < 0:
                d = mark * .7
                self._line(cr, cx - d, cy - d, cx + d, cy + d, colors.muted, stroke * 1.3, cairo.LINE_CAP_ROUND)
                self._line(cr, cx - d, cy + d, cx + d, cy - d, colors.muted, stroke * 1.3, cairo.LINE_CAP_ROUND)
            elif f == 0:
                is_root = self.root is not None and root_string == s
                self._circle(cr, cx, cy, mark * .75, colors.root if is_root else colors.muted,
                             stroke=stroke * (2 if is_root else 1.3))
        fretted = [s for s in range(6) if shape.frets[s] > 0]
        b = shape.barre
        n = len(fretted) + (0 if b is None else 1)
        order = 0
        # the barre first
        if b is not None:
            k = self.dot_scale(order, n, self.pop)
            order += 1
            if k > 0:
                y = lay.fret_y(b.fret)
                x1, x2 = lay.string_x(b.from_string), lay.string_x(_barre_to(b))
                r = lay.dot_radius * k
                self._rrect(cr, min(x1, x2) - r, y - r, abs(x2 - x1) + 2 * r, 2 * r, r, colors.dot)
        for s in fretted:
            under = False
            if b is not None:
                lo, hi = min(b.from_string, _barre_to(b)), max(b.from_string, _barre_to(b))
                under = shape.frets[s] == b.fret and lo <= s <= hi and shape.fingers[s] == b.finger
            if under:
                k = self.dot_scale(0, n, self.pop)
            else:
                k = self.dot_scale(order, n, self.pop)
                order += 1
            if k <= 0:
                continue
            cx, cy = lay.dot(s)
            r = lay.dot_radius * k
            if not under:
                self._circle(cr, cx, cy, r, colors.dot)
            if s == root_string:
                self._circle(cr, cx, cy, r + stroke * 1.6, colors.root, stroke=stroke * 1.4)
            if (self.show_fingers and shape.fingers[s] > 0 and k > .6
                    and not (under and s != _barre_to(b))):
                self._text(cr, f"{shape.fingers[s]}", cx, cy, r * 1.45, colors.on_dot, bold=True)


def name_size(width: float) -> tuple[float, int]:
    """The chord name's text size over a diagram ``width`` wide (headlineSmall / titleMedium /
    titleSmall) and its weight."""
    if width > 140:
        return 24.0, 600
    if width >= 88:
        return 16.0, 600
    return 14.0, 600


class ChordDiagram(Gtk.DrawingArea):
    """A chord's name over its diagram (one DrawingArea: name, box or "?", caption)."""

    def __init__(self, chord, *, label: str | None = None, width: float = 72, left_handed: bool = False,
                 pop: float = 1.0, highlight: bool = False, show_name: bool = True, naming=None,
                 shape_of=None, colors: dict | None = None):
        super().__init__()
        self.chord = chord
        self.naming = naming
        self.label = label if label is not None else chord_name(chord, naming)
        self.diagram_width = float(width)
        self.left_handed = left_handed
        self.pop = pop
        self.highlight = highlight
        self.show_name = show_name
        self.colors = colors
        self.shape = (shape_of or shape_for)(chord)
        if self.shape is None:
            self.set_tooltip_text(tr("No diagram for this chord"))
        w, h = self.measure()
        self.set_content_width(int(math.ceil(w)))
        self.set_content_height(int(math.ceil(h)))
        self.set_draw_func(lambda _a, cr, w, h: self.paint(cr, w, h))

    @property
    def bass_omitted(self) -> bool:
        return self.shape is not None and bool(getattr(self.shape, "bass_omitted", False))

    def _name_metrics(self):
        size, weight = name_size(self.diagram_width)
        return size, weight, measure_text(self.label or " ", size, weight=weight)[1]

    def measure(self) -> tuple[float, float]:
        h = self.diagram_width * 1.15
        if self.show_name:
            h += self._name_metrics()[2]
        if self.bass_omitted:
            h += measure_text("x", 11)[1]
        return max(self.diagram_width, measure_text(self.label, self._name_metrics()[0])[0] if self.show_name else 0), h

    def set_pop(self, pop: float) -> None:
        if pop != self.pop:
            self.pop = pop
            self.queue_draw()

    def paint(self, cr, width: float, height: float) -> None:
        scheme = color_scheme(self.colors)
        y = 0.0
        x0 = (width - self.diagram_width) / 2
        if self.show_name:
            size, weight, nh = self._name_metrics()
            color = text_accent(scheme) if self.highlight else scheme["on_surface"]
            draw_text(cr, self.label, width / 2, nh / 2, size, color, center=True, weight=weight,
                      max_width=width)
            y += nh
        dh = self.diagram_width * 1.15
        if self.shape is None:
            # an exotic chord without a voicing in the table
            stroke_rrect(cr, x0 + .5, y + .5, self.diagram_width - 1, dh - 1, corner_radius("small"),
                         scheme["outline_variant"])
            draw_text(cr, "?", x0 + self.diagram_width / 2, y + dh / 2, 22, scheme["on_surface_variant"], center=True)
            return
        cr.save()
        cr.translate(x0, y)
        root = getattr(getattr(self.chord, "root", None), "pitch_class", None)
        ChordDiagramPainter(self.shape, ChordDiagramColors.of(scheme, highlight=self.highlight), root=root,
                            left_handed=self.left_handed, pop=self.pop,
                            show_fingers=self.diagram_width >= 56).paint(cr, self.diagram_width, dh)
        cr.restore()
        if self.bass_omitted:
            draw_text(cr, tr("without the bass note"), width / 2, y + dh + 1 + measure_text("x", 11)[1] / 2, 11,
                      scheme["on_surface_variant"], center=True, max_width=width)


def fret_readout(shape, left_handed: bool = False) -> str:
    """A guitar shape as frets, low E first (``x 3 2 0 1 0``); mirrored when left-handed."""
    if shape is None:
        return ""
    order = [5, 4, 3, 2, 1, 0] if left_handed else [0, 1, 2, 3, 4, 5]
    return " ".join("×" if shape.frets[s] < 0 else f"{shape.frets[s]}" for s in order)


def _theme_changed() -> None:
    """A new theme (palette, corners, font): the cached layouts and sprites of the old look go."""
    clear_text_cache()
    clear_sprites()


def _listen_theme() -> None:
    try:
        from ui import theme as _theme
    except Exception:  # noqa: BLE001 - drawing without the app's theme (a test)
        return
    if _theme_changed not in _theme._listeners:
        _theme.on_change(_theme_changed)


_listen_theme()
