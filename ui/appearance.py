"""Settings › Appearance: Follow the desktop, Light or Dark. Light and Dark keep the desktop's accent,
state colours and corners; when the desktop's palette is the other brightness, the background,
text, muted and selection colours are derived from the accent (a near-black or near-white tinted by
it). Port of appearance.dart."""
from __future__ import annotations

from ui.skin import skin_style

APPEARANCES = ("desktop", "light", "dark")


def appearance_palette(colors: dict, appearance: str, skin=None) -> tuple[dict, bool]:
    """The palette for `appearance` over the desktop's `colors` (with an optional App skin), and
    whether it is dark."""
    from ui.theme import is_dark_palette
    style = skin_style(skin)
    if style is not None:
        merged = {**colors, **style.to_desktop_colors()}
        return merged, True
    dark = is_dark_palette(colors)
    want = {"light": False, "dark": True}.get(appearance)
    if want is None or want == dark:
        return dict(colors), dark
    return {**colors, **derived_palette(colors, want)}, want


def derived_palette(colors: dict, dark: bool) -> dict:
    """The desktop's accent and state colours with a `dark` (or light) background, text, muted and
    selection made from the accent."""
    from ui.theme import lerp, luminance, valid_hex
    accent = colors.get("accent") if valid_hex(colors.get("accent")) else "#3584e4"
    background = lerp("#141414" if dark else "#f7f7f7", accent, .06 if dark else .04)
    foreground = lerp("#e8e8e8" if dark else "#1c1c1c", accent, .05)

    def state(k):
        c = colors[k]
        light = luminance(c) > .3
        if not dark and light:
            return lerp(c, "#000000", .3)
        if dark and not light:
            return lerp(c, "#ffffff", .25)
        return c

    out = {k: state(k) for k in ("red", "green", "yellow", "orange") if valid_hex(colors.get(k))}
    out.update({
        "accent": accent,
        "background": background,
        "foreground": foreground,
        "muted": lerp(background, foreground, .5),
        "selection": lerp(background, accent, .22),
    })
    return out


def toggled_appearance(shown_dark: bool) -> str:
    """The sidebar's sun/moon button: from the shown brightness to the other one."""
    return "light" if shown_dark else "dark"
