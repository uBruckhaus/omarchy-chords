"""Settings › App skin: Native keeps the desktop theme; the others are fixed dark palettes (ported
from maprisma-hue-lights v0.5.0 through skin.dart)."""
from __future__ import annotations

from dataclasses import dataclass

SKIN_KEY = "skin"
APP_SKINS = ("native", "synthwave", "cozy", "terminal", "disco", "zen")


def _hex_lerp(a: str, b: str, t: float) -> str:
    from ui.theme import lerp
    return lerp(a, b, t)


@dataclass(frozen=True)
class AppSkinStyle:
    accent: str
    border_tint: str
    bg_tint: str
    window_bg: str
    foreground: str
    border_width: float

    def to_desktop_colors(self) -> dict:
        return {
            "accent": self.accent,
            "background": self.window_bg,
            "foreground": self.foreground,
            "muted": _hex_lerp(self.window_bg, self.foreground, 0.55),
            "selection": _hex_lerp(self.window_bg, self.accent, 0.24),
        }


_SKIN_STYLES = {
    "synthwave": AppSkinStyle("#ff2e93", "#00e5ff", "#3a1259", "#130924", "#f4eaff", 1.5),
    "cozy": AppSkinStyle("#f09a36", "#e0822a", "#593012", "#21150e", "#f5e8d6", 1.25),
    "terminal": AppSkinStyle("#2ce868", "#22c55e", "#0d381a", "#09130b", "#d2fce0", 1.25),
    "disco": AppSkinStyle("#d946ef", "#facc15", "#4c1666", "#1c0c2b", "#f8ecff", 1.5),
    "zen": AppSkinStyle("#52b798", "#64c2a4", "#1e3832", "#141d1c", "#e2f0ec", 1.0),
}


def normalize_skin(raw) -> str:
    """A raw skin setting as a valid identifier, falling back to `native`."""
    if not isinstance(raw, str):
        return "native"
    n = raw.strip().lower()
    return n if n in APP_SKINS else "native"


def skin_style(skin) -> AppSkinStyle | None:
    """The palette of a non-native skin; None for `native` so the desktop theme stays untouched."""
    return _SKIN_STYLES.get(normalize_skin(skin))


def skin_label(skin, tr) -> str:
    return {
        "synthwave": tr("Synthwave"), "cozy": tr("Cozy"), "terminal": tr("Terminal"), "disco": tr("Disco"),
        "zen": tr("Zen"),
    }.get(normalize_skin(skin), tr("Native"))
