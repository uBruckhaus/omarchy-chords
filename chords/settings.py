"""Chords' settings (port of ``flutter_app/lib/settings_store.dart``):
``~/.config/omarchy/chords/settings.json``, written atomically (0600 file in a 0700 folder),
unknown keys kept, broken values fall back to their defaults. Same JSON keys as Maprisma Chords,
plus ``ai_enabled`` (``None`` = automatic: Ask AI is on as soon as an AI agent or model server is ready;
``True``/``False`` only once the user switched it), ``ai_helper`` (the ``plugin_ai`` helper id; '' = the
first ready one), ``ai_token_hint`` (the token-use hint on the Ask AI page) and ``launcher_entry``
(``None`` = not asked yet, nothing written; ``True`` = the user agreed to the app-launcher entry;
``False`` = declined or removed).

Two views of the same file:

- ``SettingsStore.read() -> dict`` / ``set(key, value)`` / ``valid(key, value)`` (1:1 with Dart);
- ``SettingsStore.load() -> Settings`` / ``save(Settings)`` (a typed dataclass of the known keys).
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import os
from dataclasses import field

from .files import (FileLock, atomic_private_write, chmod_path, make_private_folder, read_regular_no_follow,
                    xdg_config_home)

__all__ = ["SETTING_DEFAULTS", "LANGUAGES", "Settings", "SettingsStore", "default_file", "MAX_SETTINGS_BYTES",
           "ai_effective", "PRACTICE_SPEED_RANGES", "DEFAULT_SPEED_CHOICES", "practice_speed_limits",
           "clamp_practice_speed", "MAX_COLLAPSED_GROUPS"]

MAX_SETTINGS_BYTES = 256 * 1024
#: At most this many collapsed Library group cards are remembered (``library_collapsed_groups``).
MAX_COLLAPSED_GROUPS = 500
_MAX_FILTER_CHARS = 200
_MAX_COLLAPSED_KEY_CHARS = 300


def valid_collapsed_group_key(key) -> bool:
    """One entry of ``library_collapsed_groups`` as the setting keeps it: printable, 1–300 characters
    (an artist with a tab or a very long name stays folded for the session only)."""
    return isinstance(key, str) and 0 < len(key) <= _MAX_COLLAPSED_KEY_CHARS and key.isprintable()
_LIBRARY_FILTERS = ("library_filter_artist", "library_filter_style", "library_filter_category")

SETTING_DEFAULTS: dict = {
    "language": "auto",
    "corners": "desktop",
    "appearance": "desktop",
    "skin": "native",
    "screenshot_key": True,
    "sidebar_collapsed": False,
    "left_handed": False,
    # letters (C D E), solfege (Do Re Mi), german (H for B)
    "note_names": "letters",
    # Practice's speed range: "normal" = 50–100 %, "wide" = 40–120 % (PRACTICE_SPEED_RANGES).
    "practice_speed_range": "normal",
    "default_speed": 100,
    "paper": "a4",
    "keep_audio": True,
    "max_import_minutes": 30,
    "library_sort": "added",
    # Library groups (docs/library-groups.md): group by none|artist|style|category; the drop-down
    # filters ("" = All: an artist's or style's lower-case key, a category id); collapsed group cards
    # as "<kind>:<key>" (at most MAX_COLLAPSED_GROUPS).
    "library_group": "none",
    "library_filter_artist": "",
    "library_filter_style": "",
    "library_filter_category": "",
    "library_collapsed_groups": [],
    "timeline_chords": True,
    "timeline_solo": True,
    "timeline_notation": True,
    "timeline_griffe": True,
    "timeline_bass": True,
    "timeline_drums": True,
    "timeline_beat": True,
    "timeline_split": False,
    "timeline_sidebar": True,
    "timeline_tooltips": True,
    "timeline_seconds": 8,
    "tuner_instrument": "guitar",
    "tuner_a4_hz": 440,
    "note_capture": "max",
    "sheet_diagrams": True,
    "sheet_chords": True,
    "sheet_solo": True,
    # Chords (plugin) only. ai_enabled None = automatic (on while a helper is ready); the user's
    # switch stores True/False and is never overridden. ai_helper is a plugin_ai helper id.
    "ai_enabled": None,
    "ai_helper": "",
    "ai_token_hint": True,
    # The app-launcher entry, asked once: None = not asked yet (nothing is written), True = the user
    # agreed (the entry is kept in sync), False = declined or switched off (removed).
    "launcher_entry": None,
    "practice_count_in": False,
}

LANGUAGES = ("auto", "en", "de", "fr", "es", "it", "pt", "nl", "pl")

_CHOICES = {
    "language": set(LANGUAGES),
    "corners": {"desktop", "slight", "rounded", "square"},
    "skin": {"native", "synthwave", "cozy", "terminal", "disco", "zen"},
    "appearance": {"desktop", "light", "dark"},
    "note_names": {"letters", "solfege", "german"},
    "paper": {"a4", "letter"},
    "library_sort": {"added", "title", "lastPlayed"},
    "chord_mode": {"guitar", "piano", "bass"},
    "tuner_instrument": {"guitar", "violin", "bass", "ukulele"},
    "note_capture": {"standard", "high", "max"},
    "practice_speed_range": {"normal", "wide"},
    "library_group": {"none", "artist", "style", "category"},
}
#: Practice's speed range (factors): the setting ``practice_speed_range`` picks one.
PRACTICE_SPEED_RANGES = {"normal": (0.5, 1.0), "wide": (0.4, 1.2)}
#: Settings › Practice and export › Default speed (percent) offered in each range.
DEFAULT_SPEED_CHOICES = {"normal": (50, 75, 100), "wide": (40, 50, 75, 100, 120)}
_INT_CHOICES = {
    # every range's choices (the page offers 40 and 120 only under "wide"; under "normal" a 40 or 120
    # shows and plays clamped into 50–100 %, the file keeps it)
    "default_speed": set(DEFAULT_SPEED_CHOICES["wide"]),
    "timeline_seconds": {0, 2, 4, 8, 16},
}
# Every key whose default is a bool is a bool switch: derived, so a new switch can't miss its check.
_BOOLS = frozenset(k for k, v in SETTING_DEFAULTS.items() if isinstance(v, bool))
# Keys outside SETTING_DEFAULTS that are still checked: kept in ``Settings.extra``, dropped when broken.
_OPTIONAL = ("window_size", "window_position", "chord_mode", "timeline_lane_order", "tuner_preset")
_OPTIONAL_LISTS = _OPTIONAL  # old name


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def default_file(env=None) -> str:
    """``$XDG_CONFIG_HOME/omarchy/chords/settings.json`` (else ``~/.config/...``)."""
    try:
        from .paths import ChordsPaths  # written by another part of the port
        return str(ChordsPaths.from_environment(env).settings_file)
    except (ImportError, AttributeError, TypeError):
        return os.path.join(xdg_config_home(env), "omarchy", "chords", "settings.json")


class _SettingsMethods:
    """The known settings, typed: one field per ``SETTING_DEFAULTS`` key (same name and default,
    built from it, so a new key can never be missing here) plus ``extra``, which keeps every other
    key of the file (``window_size``, ``chord_mode``, ``timeline_lane_order``, unknown keys)."""

    @classmethod
    def from_json(cls, data: dict) -> "Settings":
        data = data if isinstance(data, dict) else {}
        known = {f.name for f in dataclasses.fields(cls)} - {"extra"}
        values = {}
        for key in known:
            v = data.get(key)
            values[key] = copy.deepcopy(v if key in data and SettingsStore.valid(key, v) else SETTING_DEFAULTS[key])
        extra = {}
        for key, v in data.items():
            if key in known:
                continue
            if key in _OPTIONAL and not SettingsStore.valid(key, v):
                continue
            extra[key] = copy.deepcopy(v)
        return cls(**values, extra=extra)

    def to_json(self) -> dict:
        out = dict(copy.deepcopy(self.extra))
        for f in dataclasses.fields(self):
            if f.name != "extra":
                out[f.name] = copy.deepcopy(getattr(self, f.name))
        return out

    def copy_with(self, **changes) -> "Settings":
        return dataclasses.replace(self, **changes)

    # Small helpers the UI needs (as the Dart model reads them).
    @property
    def window_size(self) -> tuple | None:
        v = self.extra.get("window_size")
        return tuple(v) if SettingsStore.valid("window_size", v) else None

    @property
    def window_position(self) -> tuple | None:
        v = self.extra.get("window_position")
        return tuple(v) if SettingsStore.valid("window_position", v) else None

    @property
    def chord_mode(self) -> str:
        v = self.extra.get("chord_mode")
        return v if v in ("piano", "bass") else "guitar"

    @property
    def timeline_lane_order(self) -> list:
        v = self.extra.get("timeline_lane_order")
        return [x for x in v if isinstance(x, str) and x] if isinstance(v, list) else []

    @property
    def max_import_minutes_clamped(self) -> int:
        v = self.max_import_minutes
        return v if _is_int(v) and 1 <= v <= 120 else 30


def _field_type(default):
    if default is None:
        return "bool | None"
    return type(default).__name__


Settings = dataclasses.make_dataclass(
    "Settings",
    [(key, _field_type(default), field(default_factory=lambda d=default: copy.deepcopy(d)))
     for key, default in SETTING_DEFAULTS.items()] + [("extra", "dict", field(default_factory=dict))],
    bases=(_SettingsMethods,),
    module=__name__,
)
Settings.__doc__ = _SettingsMethods.__doc__
Settings.__qualname__ = "Settings"


class SettingsStore:
    """The settings file. ``path`` defaults to ``default_file(env)``."""

    def __init__(self, path: str | os.PathLike | None = None, env=None):
        self.file = str(path) if path is not None else default_file(env)

    @staticmethod
    def default_file(env=None) -> str:
        return default_file(env)

    @staticmethod
    def valid(key: str, v) -> bool:
        if key in _CHOICES:
            return isinstance(v, str) and v in _CHOICES[key]
        if key in _INT_CHOICES:
            return _is_int(v) and v in _INT_CHOICES[key]
        if key in _BOOLS:
            return isinstance(v, bool)
        if key == "max_import_minutes":
            return _is_int(v) and 1 <= v <= 120
        if key == "tuner_a4_hz":
            return _is_int(v) and 430 <= v <= 450
        if key == "tuner_preset":
            return isinstance(v, str) and 0 < len(v) <= 40 and v.isprintable() and "\x00" not in v
        if key in ("ai_enabled", "launcher_entry"):
            return v is None or isinstance(v, bool)
        if key in _LIBRARY_FILTERS:
            return isinstance(v, str) and len(v) <= _MAX_FILTER_CHARS and v.isprintable()
        if key == "library_collapsed_groups":
            return isinstance(v, list) and len(v) <= MAX_COLLAPSED_GROUPS and all(
                valid_collapsed_group_key(x) for x in v)
        if key == "ai_helper":
            return isinstance(v, str) and len(v) <= 192 and all(c.isprintable() for c in v)
        if key == "window_size":
            return isinstance(v, list) and len(v) == 2 and all(_is_int(x) and 0 < x <= 20000 for x in v)
        if key == "window_position":
            return isinstance(v, list) and len(v) == 2 and all(_is_int(x) and abs(x) <= 100000 for x in v)
        if key == "timeline_lane_order":
            return isinstance(v, list) and len(v) <= 24 and all(isinstance(x, str) and x for x in v)
        if key in SETTING_DEFAULTS:  # a key without its own rule: the default's JSON type
            d = SETTING_DEFAULTS[key]
            if d is None:
                return v is None or isinstance(v, bool)
            if isinstance(d, bool):
                return isinstance(v, bool)
            if _is_int(d):
                return _is_int(v)
            if isinstance(d, float):
                return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            return isinstance(v, type(d))
        return True

    def _raw(self) -> dict:
        text = read_regular_no_follow(self.file, max_bytes=MAX_SETTINGS_BYTES)
        if not text:
            return {}
        try:
            v = json.loads(text, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return {}
        return v if isinstance(v, dict) else {}

    def lock(self) -> FileLock:
        """Exclusive lock for a read-modify-write of the file (``.settings.json.lock`` next to it,
        ``fcntl.flock``, never truncated; re-entrant in this process)."""
        folder = self._folder()
        return FileLock(os.path.join(folder, f".{os.path.basename(self.file)}.lock"))

    def _folder(self) -> str:
        folder = os.path.dirname(os.path.abspath(self.file))
        make_private_folder(folder)
        if not chmod_path(folder, 0o700):
            raise PermissionError(13, "Cannot make the settings folder private", folder)
        return folder

    def read(self) -> dict:
        """Every key of the file, the known ones checked (broken → default)."""
        raw = self._raw()
        out = dict(raw)
        for key, fallback in SETTING_DEFAULTS.items():
            v = raw.get(key)
            out[key] = v if key in raw and self.valid(key, v) else copy.deepcopy(fallback)
        for key in _OPTIONAL:
            if key in out and not self.valid(key, out[key]):
                del out[key]
        return out

    def _write(self, data: dict) -> None:
        self._folder()
        atomic_private_write(self.file, json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                             private_folder=True)

    def set(self, key: str, value) -> None:
        """Sets ``key`` (refusing a value that is not valid for it: ValueError) and writes the file."""
        if not self.valid(key, value):
            raise ValueError(f"invalid value for {key}: {value!r}")
        with self.lock():
            data = self._raw()
            data[key] = value
            self._write(data)

    def load(self) -> Settings:
        return Settings.from_json(self._raw())

    def save(self, settings: Settings) -> None:
        """Writes ``settings`` (ValueError when a known value is invalid). Keys of the file that
        neither the dataclass nor ``settings.extra`` know are kept (another writer's); the known
        keys and the optional checked keys (``window_size``, ``window_position``, ``chord_mode``,
        ``timeline_lane_order``) come from ``settings``
        only, so removing one from ``extra`` really removes it."""
        values = settings.to_json()
        for key, value in values.items():
            if not self.valid(key, value):
                raise ValueError(f"invalid value for {key}: {value!r}")
        with self.lock():
            data = {k: v for k, v in self._raw().items() if k not in SETTING_DEFAULTS and k not in _OPTIONAL}
            data.update(values)
            self._write(data)


def _reject_constant(name: str):
    raise ValueError(f"Non-standard JSON number: {name}")


def practice_speed_limits(speed_range) -> tuple[float, float]:
    """The speeds (factors) Practice offers for a ``practice_speed_range`` value: (0.5, 1.0) for
    "normal" and anything unknown, (0.4, 1.2) for "wide"."""
    return PRACTICE_SPEED_RANGES.get(speed_range if isinstance(speed_range, str) else "normal",
                                     PRACTICE_SPEED_RANGES["normal"])


def clamp_practice_speed(factor, speed_range) -> float:
    """``factor`` brought into the range (a saved 0.45 plays at 0.5 under "normal"); 1.0 when it is not
    a finite number."""
    lo, hi = practice_speed_limits(speed_range)
    if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not math.isfinite(factor):
        return 1.0
    return float(min(max(float(factor), lo), hi))


def ai_effective(setting, ready_helpers) -> bool:
    """Whether Ask AI is on: the user's explicit choice, else (automatic) whether a helper is ready."""
    if setting is True or setting is False:
        return setting
    return bool(ready_helpers)
