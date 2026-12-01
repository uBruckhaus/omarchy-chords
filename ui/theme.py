"""The window's look: the Omarchy theme's colours (palette.py, live), Settings › Appearance, App skin
and Corners, as one palette and one GTK stylesheet. Port of theme.dart (the Material theme becomes
CSS classes `chords-*`; drawing code reads `colors()` and `radius()`).

Pages that draw with cairo call `on_change(fn)` to redraw after a theme, appearance or skin change.
"""
from __future__ import annotations

import colorsys
import re
import sys

import corners
from palette import ThemePalette

from ui.appearance import appearance_palette
from ui.skin import skin_style

SLIGHT_RADIUS, ROUNDED_RADIUS = 6, 12
NERD = '"JetBrainsMono Nerd Font", "Symbols Nerd Font", monospace'
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


# --- colour math ------------------------------------------------------------------------------------
def valid_hex(v) -> bool:
    return isinstance(v, str) and bool(_HEX.match(v))


def _rgb(h: str) -> tuple[float, float, float]:
    return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))


def _hex(r: float, g: float, b: float) -> str:
    return "#%02x%02x%02x" % tuple(round(max(0.0, min(1.0, c)) * 255) for c in (r, g, b))


def rgba(h: str, alpha: float | None = None):
    """`#rrggbb` as cairo floats: (r, g, b), or (r, g, b, a) with `alpha`."""
    r, g, b = _rgb(h if valid_hex(h) else "#808080")
    return (r, g, b) if alpha is None else (r, g, b, alpha)


def lerp(a: str, b: str, t: float) -> str:
    ra, rb = _rgb(a), _rgb(b)
    return _hex(*(x + (y - x) * t for x, y in zip(ra, rb)))


def luminance(h: str) -> float:
    """Relative luminance (as Flutter's Color.computeLuminance)."""
    def lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = _rgb(h)
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two colours (1…21)."""
    la, lb = luminance(a), luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def on_color(hex_color: str) -> str:
    """Black or white text with the higher WCAG contrast ratio on ``hex_color``
    (crossover relative luminance ~0.179, guaranteeing at least 4.58:1 contrast)."""
    if not valid_hex(hex_color):
        return "#ffffff"
    return "#000000" if contrast("#000000", hex_color) >= contrast("#ffffff", hex_color) else "#ffffff"


def readable_accent(accent: str, bg: str, fg: str, minimum: float = 3.0) -> str:
    """The accent, moved toward the text colour until it stands out from the background
    (a light theme accent on Light appearance, or a dark one on Dark)."""
    if contrast(accent, bg) >= minimum:
        return accent
    for i in range(1, 11):
        c = lerp(accent, fg, i / 10)
        if contrast(c, bg) >= minimum:
            return c
    return fg


TEXT_CONTRAST = 4.5      # WCAG AA for normal text (the accent as a fill or ring needs only 3:1)


def readable_text(color: str, backgrounds, fg: str, minimum: float = TEXT_CONTRAST) -> str:
    """`color` as a text colour: moved toward the foreground until it reaches `minimum` contrast on
    every one of `backgrounds` (the page, the cards and the sidebar it is drawn on)."""
    bgs = [b for b in backgrounds if valid_hex(b)]

    def ok(c):
        return all(contrast(c, b) >= minimum for b in bgs)
    if ok(color):
        return color
    for i in range(1, 21):
        c = lerp(color, fg, i / 20)
        if ok(c):
            return c
    return fg


def is_dark_palette(colors: dict) -> bool:
    bg = colors.get("background")
    return luminance(bg) < .5 if valid_hex(bg) else True


def dim_of(fg: str) -> str:
    """The family's dim text: the foreground's HSV value / 1.45 (Qt.darker(fg, 1.45))."""
    h, s, v = colorsys.rgb_to_hsv(*_rgb(fg))
    return _hex(*colorsys.hsv_to_rgb(h, s, v / 1.45))


def corner_radius(setting, window_rounding) -> int:
    """"desktop" follows the desktop's window corners, "slight" 6, "rounded" 12, "square" 0."""
    if setting == "slight":
        return SLIGHT_RADIUS
    if setting == "rounded":
        return ROUNDED_RADIUS
    if setting == "square":
        return 0
    return int(window_rounding) if isinstance(window_rounding, int) else 12


# --- the desktop's look ---------------------------------------------------------------------------------
_theme_palette = ThemePalette()


def read_desktop_look() -> dict:
    """{colors, rounding}: the Omarchy theme's colours and Hyprland's window rounding."""
    _theme_palette.reload()
    rounding = None
    try:
        import ui_util
        rounding = ui_util.hyprland_rounding()
    except Exception:  # noqa: BLE001 - no Hyprland: 12 px
        rounding = None
    return {"colors": dict(_theme_palette.colors), "rounding": rounding}


# --- the palette in effect ------------------------------------------------------------------------------
_state = {"look": {}, "appearance": "desktop", "skin": "native", "corners": "desktop"}
_palette: dict = {}
_dark = True
_radius = 12
_listeners: list = []


def _resolve() -> None:
    global _palette, _dark, _radius
    look = _state["look"] or {}
    base = dict(look.get("colors") or _theme_palette.colors)
    colors, dark = appearance_palette(base, _state["appearance"], _state["skin"])
    bg = colors.get("background") if valid_hex(colors.get("background")) else ("#1e1e2e" if dark else "#f7f7f7")
    fg = colors.get("foreground") if valid_hex(colors.get("foreground")) else ("#cdd6f4" if dark else "#1c1c1c")
    accent = colors.get("accent") if valid_hex(colors.get("accent")) else "#3584e4"
    accent = readable_accent(accent, bg, fg)
    muted = colors.get("muted") if valid_hex(colors.get("muted")) else lerp(bg, fg, .6)

    def step(t):
        return lerp(bg, fg, t)
    p = {
        "background": bg, "foreground": fg, "accent": accent,
        # black or white, whichever has higher WCAG contrast on the accent
        "on_accent": on_color(accent),
        "muted": muted,
        "selection": colors.get("selection") if valid_hex(colors.get("selection")) else step(.2),
        "red": colors.get("red") if valid_hex(colors.get("red")) else "#e5484d",
        "green": colors.get("green") if valid_hex(colors.get("green")) else "#3a944a",
        "yellow": colors.get("yellow") if valid_hex(colors.get("yellow")) else "#c88800",
        "orange": colors.get("orange") if valid_hex(colors.get("orange")) else "#ed5b00",
        "surface_lowest": step(.02), "surface": step(.05), "surface_container": step(.08),
        "surface_high": step(.11), "surface_highest": step(.14), "outline": step(.18),
        "dim": lerp(muted, fg, .35),
        "border_width": 1.0,
    }
    p["on_green"] = on_color(p["green"])
    p["on_red"] = on_color(p["red"])
    p["on_orange"] = on_color(p["orange"])
    p["on_yellow"] = on_color(p["yellow"])
    style = skin_style(_state["skin"])
    if style is not None:
        wb, tint = style.window_bg, style.bg_tint
        p.update({
            "surface_lowest": lerp(wb, tint, .14), "surface": lerp(wb, tint, .28),
            "surface_container": lerp(wb, tint, .40),
            "surface_high": lerp(lerp(wb, tint, .50), style.foreground, .05),
            "surface_highest": lerp(lerp(wb, tint, .58), style.foreground, .09),
            "outline": lerp(wb, style.border_tint, .42), "dim": lerp(wb, style.foreground, .65),
            "selection": lerp(wb, style.accent, .24), "border_width": style.border_width,
        })
    # the accent where it colours text (chord names, the active page, outlined and text buttons,
    # headings): 4.5:1 on the page and on the cards and sidebar; `accent` stays for fills and rings
    p["accent_text"] = readable_text(accent, (bg, p["surface"], p["surface_container"], p["surface_high"],
                                              lerp(p["surface_container"], fg, .12)), fg)
    p["secondary_container"] = p["selection"]
    p["error"] = p["red"]
    p["surface_high_text"] = fg
    _palette = p
    _dark = dark
    _radius = corner_radius(_state["corners"], look.get("rounding"))


def update(look: dict | None = None, settings: dict | None = None) -> bool:
    """New look and/or settings; True (and listeners told) when the palette or corners changed."""
    before = (dict(_palette), _radius, _dark)
    if look is not None:
        _state["look"] = look
    if settings is not None:
        _state["appearance"] = settings.get("appearance") or "desktop"
        _state["skin"] = settings.get("skin") or "native"
        _state["corners"] = settings.get("corners") or "desktop"
    _resolve()
    changed = before != (_palette, _radius, _dark)
    if changed:
        for fn in list(_listeners):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                print(f"chords: theme listener failed: {e!r}", file=sys.stderr)
    return changed


def colors() -> dict:
    if not _palette:
        _resolve()
    return _palette


def is_dark() -> bool:
    if not _palette:
        _resolve()
    return _dark


def radius() -> int:
    if not _palette:
        _resolve()
    return _radius


def control() -> int:
    return corners.control(radius())


def small() -> int:
    return corners.small(radius())


def on_change(fn) -> None:
    _listeners.append(fn)


def off_change(fn) -> None:
    if fn in _listeners:
        _listeners.remove(fn)


def color_scheme() -> dict:
    """The palette under Material ColorScheme names (snake_case), for code that draws."""
    p = colors()
    fg, bg, ac = p["foreground"], p["background"], p["accent"]
    sec = lerp(ac, fg, .35)
    return {
        "brightness": "dark" if is_dark() else "light",
        "primary": ac, "on_primary": on_color(ac),
        # the accent for text (4.5:1); `primary` is for fills, rings and lines (3:1)
        "primary_text": p.get("accent_text", ac),
        "secondary": sec, "on_secondary": on_color(sec),
        "secondary_container": p["secondary_container"], "on_secondary_container": fg,
        "tertiary": p["orange"], "on_tertiary": on_color(p["orange"]),
        "surface": bg, "on_surface": fg, "on_surface_variant": p["dim"],
        "surface_container_lowest": p["surface_lowest"], "surface_container_low": p["surface"],
        "surface_container": p["surface_container"], "surface_container_high": p["surface_high"],
        "surface_container_highest": p["surface_highest"],
        "outline": lerp(bg, fg, .35), "outline_variant": p["outline"],
        "error": p["red"], "on_error": on_color(p["red"]),
        "error_container": lerp(bg, p["red"], .25), "on_error_container": fg,
        "inverse_surface": fg, "on_inverse_surface": bg,
        # MarkColors
        "running": p["green"], "on_running": on_color(p["green"]),
        "update": p["orange"], "on_update": on_color(p["orange"]),
        "fresh": p["yellow"], "on_fresh": on_color(p["yellow"]),
    }


scheme = color_scheme


def corner_sizes() -> dict:
    """Settings › Corners in its three sizes (theme.dart Corners)."""
    r = radius()
    return {"radius": r, "control": min(r, 8), "small": min(r, 4), "board": min(r, 12)}


def corners_radius() -> int:
    return radius()


def reduced_motion() -> bool:
    """The desktop asks for no animations (GTK's gtk-enable-animations off)."""
    try:
        from gi.repository import Gtk
        s = Gtk.Settings.get_default()
        return s is not None and not s.get_property("gtk-enable-animations")
    except Exception:  # noqa: BLE001
        return False


# --- the stylesheet ---------------------------------------------------------------------------------
def font_family() -> str:
    """Family for text painted with cairo/Pango: the GTK font's family."""
    try:
        from gi.repository import Gtk, Pango
        st = Gtk.Settings.get_default()
        name = st.get_property("gtk-font-name") if st else ""
        fam = Pango.FontDescription.from_string(name or "").get_family()
        return fam or "sans-serif"
    except Exception:
        return "sans-serif"


def css() -> str:
    p = colors()
    r, c, s = radius(), control(), small()
    pill = min(r, 16)
    bg, fg, ac, on_ac = p["background"], p["foreground"], p["accent"], on_color(p["accent"])
    at = p.get("accent_text", ac)       # the accent as text colour
    dim, red, green, yellow = p["dim"], p["red"], p["green"], p["yellow"]
    on_red, on_green = on_color(red), on_color(green)
    low, cont, high, highest, outline = p["surface"], p["surface_container"], p["surface_high"], p["surface_highest"], p["outline"]
    lowest, sel = p["surface_lowest"], p["selection"]
    bw = p["border_width"]
    tip_bg = highest if is_dark() else lerp(fg, bg, .08)
    tip_fg = fg if is_dark() else bg
    return f"""
window.chords-window {{ background: {bg}; color: {fg}; }}
window.chords-window, .chords-root {{ background: {bg}; color: {fg}; }}
.chords-root label {{ color: inherit; }}
.chords-sidebar {{ background: {cont}; border-radius: {c}px; padding: 8px; margin: 8px 0 8px 8px; }}
.chords-sidebar.chords-rail {{ padding: 4px; }}
.chords-sidebar separator {{ background: alpha({outline}, 0.6); min-height: 1px; margin: 6px 0; }}
.chords-root button.chords-nav {{ background: transparent; background-image: none; box-shadow: none; border: none; border-radius: {pill}px;
    min-height: 32px; padding: 0 12px; color: {fg}; margin-bottom: 4px; }}
.chords-root .chords-rail button.chords-nav {{ padding: 0; }}
.chords-root button.chords-nav:hover {{ background: alpha({fg}, 0.08); }}
.chords-root button.chords-nav.chords-nav-on {{ background: alpha({fg}, 0.12); color: {at}; }}
.chords-root button.chords-nav.chords-nav-on label.chords-nav-label {{ font-weight: 600; }}
.chords-root button.chords-nav:disabled {{ color: alpha({fg}, 0.38); }}
.chords-root button.chords-nav label.chords-nav-detail {{ font-size: 11px; color: {dim}; }}
.chords-glyph {{ font-family: {NERD}; }}
.chords-page {{ background: {bg}; }}
.chords-header {{ padding: 12px 12px 12px 16px; }}
.chords-title {{ font-size: 21px; font-weight: 400; }}
.chords-subtitle, .chords-dim {{ color: {dim}; }}
.chords-small {{ font-size: 12px; }}
.chords-tiny {{ font-size: 11px; }}
.chords-strong {{ font-weight: 700; }}
.chords-heading {{ font-size: 15px; font-weight: 700; }}
.chords-section-title {{ font-size: 14px; font-weight: 600; color: {at}; margin: 16px 0 4px 0; }}
.chords-accent {{ color: {at}; }}
.chords-error {{ color: {red}; }}
.chords-good {{ color: {green}; }}
.chords-fresh {{ color: {yellow}; }}
.chords-mono {{ font-family: monospace; }}
separator.chords-rule {{ background: {outline}; min-height: 1px; min-width: 1px; }}
.chords-card {{ background: {low}; border: {bw}px solid {outline}; border-radius: {r}px; }}
.chords-card-pad {{ padding: 12px; }}
.chords-card-lg {{ padding: 16px; }}
.chords-card.chords-busy {{ border-color: alpha({ac}, 0.55); }}
.chords-card-accent {{ background: alpha({ac}, 0.08); border: 1px solid alpha({ac}, 0.32); border-radius: {c}px; padding: 6px 12px; }}
.chords-card-error {{ background: alpha({red}, 0.12); border: 1px solid alpha({red}, 0.5); border-radius: {c}px; padding: 12px; }}
.chords-card-answer {{ border-color: alpha({ac}, 0.45); }}
.chords-card-empty {{ background: {lowest}; border: 1px solid alpha({outline}, 0.6); border-radius: {r}px; padding: 24px 16px; }}
.chords-badge {{ background: alpha({ac}, 0.14); border-radius: {c}px; color: {at}; min-width: 36px; min-height: 36px; }}
.chords-badge-lg {{ min-width: 40px; min-height: 40px; background: alpha({ac}, 0.12); }}
.chords-count {{ background: {high}; border-radius: 999px; padding: 2px 8px; font-size: 11px; color: {dim}; }}
.chords-count-accent {{ background: alpha({ac}, 0.12); color: {at}; font-weight: 700; }}
.chords-tag {{ background: {sel}; border-radius: {s}px; padding: 2px 7px; font-size: 11px; }}
.chords-key {{ background: {high}; border: 1px solid {outline}; border-radius: {s}px; padding: 3px 8px; min-width: 58px;
    font-family: monospace; font-weight: 700; color: {at}; font-size: 12px; }}
.chords-root button {{ border-radius: {c}px; min-height: 30px; padding: 2px 12px; box-shadow: none; background-image: none;
    background-color: {cont}; color: {fg}; border: 1px solid transparent; }}
.chords-root button:hover {{ background-color: {high}; }}
.chords-root button.chords-filled {{ background: {ac}; color: {on_ac}; border: none; font-weight: 600; }}
.chords-root button.chords-filled:hover {{ background: alpha({ac}, 0.86); }}
.chords-root button.chords-filled:disabled {{ background: alpha({fg}, 0.12); color: alpha({fg}, 0.38); }}
.chords-root button.chords-tonal {{ background: {sel}; color: {fg}; border: none; }}
.chords-root button.chords-tonal:hover {{ background: alpha({ac}, 0.24); }}
.chords-root button.chords-outlined {{ background: transparent; color: {at}; border: 1px solid {outline}; }}
.chords-root button.chords-outlined:hover {{ background: alpha({ac}, 0.08); }}
.chords-root button.chords-text {{ background: transparent; color: {at}; border: none; padding: 2px 8px; }}
.chords-root button.chords-text:hover {{ background: alpha({ac}, 0.08); }}
.chords-root button.chords-icon {{ background: transparent; border: none; padding: 4px; min-width: 28px; min-height: 28px; color: {fg}; }}
.chords-root button.chords-icon:hover {{ background: alpha({fg}, 0.08); }}
.chords-root button.chords-danger {{ color: {red}; }}
.chords-root button.chords-fresh, .chords-root button.chords-fresh image {{ color: {yellow}; }}
.chords-root button.chords-error, .chords-root button.chords-error image {{ color: {red}; }}
.chords-root button:disabled {{ opacity: 0.55; }}
.chords-root button.chords-chip, .chords-root togglebutton.chords-chip {{ background: transparent; border: 1px solid {outline}; color: {fg};
    border-radius: {c}px; min-height: 26px; padding: 0 10px; font-size: 12px; }}
.chords-root button.chords-chip:checked, .chords-root button.chords-chip.chords-chip-on {{ background: {sel}; border-color: {ac}; }}
.chords-root button.chords-chip:hover {{ background: alpha({ac}, 0.08); }}
.chords-root button.chords-chip:checked:hover {{ background: {sel}; }}
.chords-root button.chords-chip image, .chords-root button.chords-chip .chords-glyph {{ color: {at}; }}
.chords-root menubutton.chords-filter > button {{ background: transparent; border: 1px solid {outline}; color: {fg};
    border-radius: {s}px; min-height: 28px; padding: 0 8px; font-size: 12px; }}
.chords-root menubutton.chords-filter > button:hover {{ background: alpha({ac}, 0.08); }}
.chords-root menubutton.chords-filter.chords-filter-on > button {{ background: {sel}; border-color: {sel}; }}
.chords-root menubutton.chords-filter image, .chords-root menubutton.chords-filter .chords-glyph {{ color: {dim}; }}
.chords-group-card {{ background: {lowest}; border: 1px solid alpha({outline}, 0.8); border-radius: {r}px; }}
.chords-root button.chords-group-head {{ background: transparent; border: none; border-radius: 0; padding: 6px 12px;
    min-height: 36px; }}
.chords-root button.chords-group-head:hover {{ background: alpha({fg}, 0.05); }}
.chords-root button.chords-filled.chords-running {{ background: {green}; color: {on_green}; }}
.chords-root button.chords-filled.chords-running:hover {{ background: alpha({green}, 0.86); }}
.chords-root button.chords-filled.chords-danger-filled {{ background: {red}; color: {on_red}; }}
.chords-root button:focus-visible,
.chords-root togglebutton:focus-visible,
.chords-root button.chords-nav:focus-visible,
.chords-root button.chords-chip:focus-visible,
.chords-root togglebutton.chords-chip:focus-visible,
.chords-root dropdown > button:focus-visible,
.chords-root menubutton > button:focus-visible,
.chords-root switch:focus-visible,
.chords-root checkbutton:focus-visible {{ outline: 2px solid {ac}; outline-offset: 1px; }}
.chords-cat-tag {{ border: 1px solid {outline}; border-radius: {s}px; padding: 1px 7px; font-size: 11px; }}
.chords-root entry, .chords-root textview.chords-field, .chords-root spinbutton {{ background: {cont}; color: {fg}; border-radius: {c}px;
    border: 1px solid transparent; box-shadow: none; min-height: 32px; outline: none; }}
.chords-root entry:focus-within {{ border-color: {ac}; }}
.chords-root textview.chords-field text {{ background: {cont}; color: {fg}; }}
.chords-root .chords-field-frame {{ background: {cont}; border-radius: {c}px; border: 1px solid transparent; padding: 6px; }}
.chords-root .chords-field-frame:focus-within {{ border-color: {ac}; }}
.chords-root dropdown > button {{ background: {cont}; color: {fg}; border: none; border-radius: {c}px; min-height: 28px; padding: 0 8px; }}
.chords-root switch {{ background: alpha({fg}, 0.2); border-radius: 999px; }}
.chords-root switch:checked {{ background: {ac}; }}
.chords-root switch slider {{ background: {bg}; border-radius: 999px; }}
.chords-root checkbutton check {{ border-radius: {s}px; }}
.chords-root checkbutton check:checked {{ background: {ac}; color: {on_ac}; border-color: {ac}; }}
progressbar.chords-progress trough {{ min-height: 4px; background: {highest}; border-radius: {s}px; }}
progressbar.chords-progress progress {{ min-height: 4px; background: {ac}; border-radius: {s}px; }}
progressbar.chords-level trough {{ min-height: 10px; background: {highest}; border-radius: {s}px; }}
progressbar.chords-level progress {{ min-height: 10px; background: {ac}; border-radius: {s}px; }}
progressbar.chords-level.chords-loud progress {{ background: {red}; }}
.chords-root list, .chords-root listview {{ background: transparent; }}
popover > contents, popover.menu > contents {{ background: {high}; color: {fg}; border-radius: {r}px; border: 1px solid {outline}; }}
popover modelbutton, popover button.chords-menu-item {{ border-radius: {c}px; min-height: 30px; padding: 0 10px; color: {fg};
    background: transparent; border: none; box-shadow: none; }}
popover button.chords-menu-item:hover {{ background: alpha({fg}, 0.08); }}
popover button.chords-menu-item.chords-danger {{ color: {red}; }}
popover button.chords-menu-item:disabled {{ opacity: 0.45; }}
popover separator {{ background: {outline}; min-height: 1px; margin: 4px 0; }}
tooltip, tooltip.background {{ background: {tip_bg}; color: {tip_fg}; border-radius: {c}px; border: 1px solid {outline}; }}
.chords-toast {{ background: {high}; color: {fg}; border-radius: {r}px; border: 1px solid {outline}; padding: 6px 6px 6px 16px;
    margin: 16px; box-shadow: 0 4px 16px alpha(black, 0.3); }}
.chords-drop {{ background: alpha({ac}, 0.10); border: 2px solid {ac}; border-radius: {r}px; margin: 8px; }}
.chords-drop label {{ color: {at}; font-size: 22px; }}
.chords-dialog-backdrop {{ background: alpha({bg}, 0.6); }}
.chords-dialog {{ background: {high}; color: {fg}; border: 1px solid {outline}; border-radius: {r}px; padding: 20px; min-width: 360px; }}
.chords-dialog-title {{ font-size: 20px; }}
.chords-footer {{ padding: 16px; }}
.chords-preview {{ background: {lowest}; border-bottom: 1px solid {outline}; }}
.chords-help-card {{ background: {low}; border: 1px solid {outline}; border-radius: {r}px; }}
.chords-root selection, .chords-root text selection {{ background: alpha({ac}, 0.35); }}
.chords-pill, .chords-root button.chords-pill {{ background: transparent; border: 1px solid {outline}; border-radius: {c}px;
    padding: 2px 10px; min-height: 24px; color: {fg}; font-size: 12px; }}
.chords-pill-on, .chords-root button.chords-pill-on, .chords-root button.chords-pill:checked {{ background: {sel}; border-color: {ac}; }}
.chords-chord, .chords-root button.chords-chord {{ color: {at}; font-weight: 700; background: transparent; border: none;
    padding: 0 2px; min-height: 0; }}
.chords-chord-on, .chords-root button.chords-chord-on {{ background: alpha({ac}, 0.18); border-radius: {s}px; }}
.chords-section {{ color: {at}; font-weight: 700; }}
.chords-muted {{ color: {dim}; }}
.chords-header-title {{ font-size: 21px; }}
.chords-header-subtitle {{ color: {dim}; font-size: 12px; }}
.chords-stepper button {{ min-width: 28px; padding: 2px 6px; }}
.chords-stepper {{ border: 1px solid {outline}; border-radius: {c}px; }}
.chords-stepper > label {{ padding: 0 8px; }}
.chords-lyric {{ color: {fg}; }}
.chords-root .osd, .osd {{ background: {cont}; color: {fg}; border: 1px solid {outline}; border-radius: {c}px; padding: 2px 10px; }}
.chords-root button.suggested-action {{ background: {ac}; color: {on_ac}; border: none; font-weight: 600; }}
.chords-root button.suggested-action:hover {{ background: alpha({ac}, 0.86); }}
.chords-root button.flat {{ background: transparent; border: none; }}
.chords-root button.flat:hover {{ background: alpha({fg}, 0.08); }}
.chords-root .linked > button {{ border-radius: 0; }}
.chords-root .linked > button:first-child {{ border-top-left-radius: {c}px; border-bottom-left-radius: {c}px; }}
.chords-root .linked > button:last-child {{ border-top-right-radius: {c}px; border-bottom-right-radius: {c}px; }}
.chords-root button.toggle:checked {{ background: {sel}; border-color: {ac}; }}
.chords-root scrollbar slider {{ background: alpha({fg}, 0.3); border-radius: 999px; min-width: 6px; min-height: 6px; }}
"""
