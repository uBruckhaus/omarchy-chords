"""The 8 interface languages (port of maprisma_chords_core i18n.dart).

The English text is the key; ``translations/<lang>.json`` holds each language's catalog (made by
``tools/gen_translations.py``). Placeholders are as in the original: ``{0}``, ``{1}``, … filled
from positional arguments (``tr('Capo {0}', 2)`` = Dart ``trf('Capo {0}', [2])``); ``{name}``
placeholders are filled from keyword arguments. Without arguments the text is returned as it is
(Dart ``tr``). The original has no plural rules: it keeps one key per form and picks by count
(``count == 1 ? '1 song · {0} on disk' : '{0} songs · {1} on disk'``); :func:`trn` does exactly that.

Language = the setting when it is one of the 8, else the system's (LC_ALL, LC_MESSAGES, LANG), else en.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

LANGUAGES: dict[str, str] = {
    "en": "English", "de": "Deutsch", "fr": "Français", "es": "Español",
    "it": "Italiano", "pt": "Português", "nl": "Nederlands", "pl": "Polski",
}
LANGUAGE_NAMES = LANGUAGES  # Dart name: languageNames

TRANSLATIONS_DIR = Path(__file__).resolve().parent.parent / "translations"
_MAX_CATALOG = 4 * 1024 * 1024

_current = "en"
_catalogs: dict[str, dict[str, str]] = {}
_lock = threading.Lock()
_PLACEHOLDER = re.compile(r"\{(?:(\d+)|([A-Za-z_][A-Za-z0-9_]*))\}")


def system_language(environment=None) -> str:
    """The first non-empty of LC_ALL, LC_MESSAGES, LANG as one of the 8 codes, else 'en'."""
    env = os.environ if environment is None else environment
    locale = next((env.get(key, "") or "" for key in ("LC_ALL", "LC_MESSAGES", "LANG")
                   if env.get(key, "")), "en")
    code = re.split(r"[_ .@-]", locale)[0].lower()
    return code if code in LANGUAGES else "en"


def configure_language(setting: str | None, environment=None) -> str:
    """The setting when it is one of the 8, else the system language; returns the language."""
    global _current
    _current = setting if setting in LANGUAGES else system_language(environment)
    return _current


def set_language(code: str | None, environment=None) -> str:
    """Same as :func:`configure_language` ('' / None / 'system' / unknown → system language)."""
    return configure_language(code, environment)


def language() -> str:
    """The current interface language code."""
    return _current


def _load(code: str) -> dict[str, str]:
    from chords.files import read_regular_bytes  # regular file only, no symlink, bounded

    raw = read_regular_bytes(str(TRANSLATIONS_DIR / f"{code}.json"), max_bytes=_MAX_CATALOG, follow=False)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def catalog_for(code: str) -> dict[str, str]:
    """One language's catalog (empty for en and unknown codes)."""
    if code not in LANGUAGES:
        return {}
    with _lock:
        catalog = _catalogs.get(code)
        if catalog is None:
            catalog = _catalogs[code] = _load(code)
        return catalog


def _fill(text: str, values: tuple, named: dict) -> str:
    """One pass over the template, so a filled-in value is never substituted again."""
    def replace(match: re.Match) -> str:
        index, name = match.group(1), match.group(2)
        if index is not None:
            i = int(index)
            return f"{values[i]}" if i < len(values) else match.group(0)
        return f"{named[name]}" if name in named else match.group(0)
    return _PLACEHOLDER.sub(replace, text)


def tr(text: str, *values, **named) -> str:
    """``text`` in the current language, with {0}, {1}, … / {name} filled in when given."""
    translated = catalog_for(_current).get(text, text) if _current != "en" else text
    return _fill(translated, values, named) if values or named else translated


def trf(text: str, values=(), **named) -> str:
    """Dart ``trf(english, [values])``: :func:`tr` with a list of positional values."""
    return tr(text, *list(values), **named)


def trn(one: str, other: str, count: int, *values, **named) -> str:
    """``one`` when ``count == 1`` else ``other`` (the original's plural pattern), translated and filled."""
    return tr(one if count == 1 else other, *values, **named)


def reload_catalogs() -> None:
    """Forget the loaded catalogs (after the JSON files changed)."""
    with _lock:
        _catalogs.clear()
