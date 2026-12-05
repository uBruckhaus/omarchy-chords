"""Rhythm presets, bar-step patterns, pure-Python rhythm extraction from song analyses,
file-backed preset library (``~/.local/share/omarchy-chords/rhythms/``), JSON import/export,
curated starter packs, and hardened HTTPS pack downloads (port of ``rhythm.dart``).

Standard library only (no GTK/Gst/third-party HTTP libs).
"""

from __future__ import annotations

import enum
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urljoin, urlsplit

from chords.ai.sanitize import clip_line
from chords.band import DrumHit, DrumKind
from chords.files import (
    FileLock,
    atomic_private_write,
    chmod_path,
    file_type,
    make_private_folder,
    read_regular_no_follow,
)
from chords.library import dart_iso, parse_dart_time
from chords.paths import rhythms_dir
from chords.song import AnalysisResult, TimeSignature, TimedChord
from chords.styles import normalize_style, style_key

__all__ = [
    "MIN_RHYTHM_BPM", "MAX_RHYTHM_BPM", "MIN_BEATS_PER_BAR", "MAX_BEATS_PER_BAR",
    "MIN_SUBDIVISION", "MAX_SUBDIVISION", "MIN_RHYTHM_SWING", "MAX_RHYTHM_SWING",
    "MIN_RHYTHM_BARS", "MAX_RHYTHM_BARS", "MAX_RHYTHM_FILE_BYTES", "MAX_RHYTHM_DOWNLOAD_BYTES",
    "MAX_RHYTHM_IMPORT_PRESETS", "MAX_RHYTHM_NAME_CHARS", "MAX_RHYTHM_DESCRIPTION_CHARS",
    "MAX_RHYTHM_TAGS", "MAX_RHYTHM_TAG_CHARS", "MAX_RHYTHM_URL_CHARS", "MAX_RHYTHM_HEADER_BYTES",
    "RhythmError", "RhythmSource", "RhythmKit", "RHYTHM_KITS", "StrumStroke", "RhythmStep",
    "RhythmPreset", "WebRhythmPack",
    "BUILT_IN_RHYTHM_PRESETS", "CURATED_WEB_RHYTHM_PACKS",
    "extract_rhythm_preset", "RhythmLibrary",
    "export_preset_json", "export_pack_json", "parse_rhythm_import_json",
    "fetch_rhythm_presets_from_url",
]

# ---------------------------------------------------------------------------
# Bounds & constants
# ---------------------------------------------------------------------------

MIN_RHYTHM_BPM = 30.0
MAX_RHYTHM_BPM = 240.0

MIN_BEATS_PER_BAR = 2
MAX_BEATS_PER_BAR = 12

MIN_SUBDIVISION = 1
MAX_SUBDIVISION = 4

MIN_RHYTHM_SWING = 0.0
MAX_RHYTHM_SWING = 0.5

MIN_RHYTHM_BARS = 1
MAX_RHYTHM_BARS = 4

MAX_RHYTHM_FILE_BYTES = 256 * 1024
_MAX_FAVOURITES_BYTES = 64 * 1024
MAX_RHYTHM_DOWNLOAD_BYTES = 512 * 1024
MAX_RHYTHM_IMPORT_PRESETS = 100

MAX_RHYTHM_NAME_CHARS = 80
MAX_RHYTHM_DESCRIPTION_CHARS = 400
MAX_RHYTHM_TAGS = 24
MAX_RHYTHM_TAG_CHARS = 32

_VALID_PRESET_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _finite(v) -> bool:
    return _is_num(v) and math.isfinite(v)


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _dart_round(x: float) -> int:
    return int(math.floor(x + 0.5)) if x >= 0 else -int(math.floor(-x + 0.5))


def _clamp_vel(v: float) -> float:
    return _clamp(float(v), 0.0, 1.0) if _finite(v) else 0.0


def _round2(v: float) -> float:
    return _dart_round(v * 100.0) / 100.0


def _round3(v: float) -> float:
    return _dart_round(v * 1000.0) / 1000.0


def _reject_constant(name: str):
    raise ValueError(f"Non-standard JSON number: {name}")


def _loads(raw: str):
    try:
        return json.loads(raw, parse_constant=_reject_constant)
    except RecursionError:
        # deeply nested JSON (a file or download) is malformed input like any other, not a crash
        raise ValueError("Rhythm JSON is too deeply nested") from None


def _pretty(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _to_base36(n: int) -> str:
    if n <= 0:
        return "0"
    digits = []
    while n:
        n, rem = divmod(n, 36)
        digits.append(_BASE36[rem])
    return "".join(reversed(digits))


def _rand_base36(length: int) -> str:
    return "".join(secrets.choice(_BASE36) for _ in range(length))


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Error type
# ---------------------------------------------------------------------------

class RhythmError(Exception):
    """Error raised by ``RhythmLibrary`` and ``fetch_rhythm_presets_from_url``."""

    def __init__(self, code: str, message: str):
        super().__init__(f"RhythmError({code}): {message}")
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"RhythmError({self.code}): {self.message}"


# ---------------------------------------------------------------------------
# Core enums & value types
# ---------------------------------------------------------------------------

class RhythmSource(enum.Enum):
    """Origin of a ``RhythmPreset``."""

    BUILTIN = "builtin"
    BUILT_IN = "builtin"
    builtin = "builtin"
    CUSTOM = "custom"
    custom = "custom"
    SONG = "song"
    song = "song"
    AI = "ai"
    ai = "ai"
    WEB = "web"
    web = "web"
    FILE = "file"
    file = "file"

    @property
    def id(self) -> str:
        return self.value

    @classmethod
    def try_parse(cls, raw) -> "RhythmSource | None":
        if not isinstance(raw, str):
            return None
        low = raw.strip().lower()
        if low == "built_in":
            low = "builtin"
        for member in cls:
            if member.value == low:
                return member
        return None


class RhythmKit(enum.Enum):
    """Selectable percussion instrument sound kit for a ``RhythmPreset``."""

    ACOUSTIC = "acoustic"
    CAJON = "cajon"
    LATIN = "latin"
    JAZZ = "jazz"
    ELECTRONIC = "electronic"
    WOODBLOCK = "woodblock"
    TABLA = "tabla"
    DJEMBE = "djembe"
    DARBUKA = "darbuka"
    TAIKO = "taiko"
    acoustic = "acoustic"
    cajon = "cajon"
    latin = "latin"
    jazz = "jazz"
    electronic = "electronic"
    woodblock = "woodblock"
    tabla = "tabla"
    djembe = "djembe"
    darbuka = "darbuka"
    taiko = "taiko"

    @property
    def id(self) -> str:
        return self.value

    @classmethod
    def try_parse(cls, raw) -> "RhythmKit | None":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, str):
            return None
        low = raw.strip().lower()
        for member in cls:
            if member.value == low:
                return member
        return None

    @classmethod
    def parse(cls, value) -> "RhythmKit":
        parsed = cls.try_parse(value)
        return cls.ACOUSTIC if parsed is None else parsed


RHYTHM_KITS: tuple[str, ...] = tuple(k.value for k in RhythmKit)


class StrumStroke(enum.Enum):
    """Guitar strumming stroke on one rhythmic step."""

    REST = "-"
    DOWN = "D"
    UP = "U"
    MUTE = "X"
    rest = "-"
    down = "D"
    up = "U"
    mute = "X"

    @property
    def wire(self) -> str:
        """Single-character wire representation (``'-'``, ``'D'``, ``'U'``, ``'X'``)."""
        return self.value

    @property
    def is_audible(self) -> bool:
        """Whether this stroke produces a strum or percussive chuck (not a rest)."""
        return self is not StrumStroke.REST

    @classmethod
    def try_parse(cls, raw) -> "StrumStroke | None":
        if not isinstance(raw, str):
            return None
        tok = raw.strip().upper()
        if tok in ("-", ".", "REST"):
            return cls.REST
        if tok in ("D", "DOWN"):
            return cls.DOWN
        if tok in ("U", "UP"):
            return cls.UP
        if tok in ("X", "MUTE", "CHUCK"):
            return cls.MUTE
        return None


@dataclass(frozen=True)
class RhythmStep:
    """One grid step in a ``RhythmPreset`` carrying guitar strum, drum kit velocities,
    metronome click, and accent flag."""

    strum: StrumStroke = StrumStroke.REST
    kick: float = 0.0
    snare: float = 0.0
    hat: float = 0.0
    click: float = 0.0
    accent: bool = False

    def __post_init__(self):
        object.__setattr__(self, "kick", _clamp_vel(self.kick))
        object.__setattr__(self, "snare", _clamp_vel(self.snare))
        object.__setattr__(self, "hat", _clamp_vel(self.hat))
        object.__setattr__(self, "click", _clamp_vel(self.click))
        object.__setattr__(self, "accent", bool(self.accent))

    def copy_with(
        self,
        *,
        strum: StrumStroke | None = None,
        kick: float | None = None,
        snare: float | None = None,
        hat: float | None = None,
        click: float | None = None,
        accent: bool | None = None,
    ) -> "RhythmStep":
        return RhythmStep(
            strum=self.strum if strum is None else strum,
            kick=self.kick if kick is None else kick,
            snare=self.snare if snare is None else snare,
            hat=self.hat if hat is None else hat,
            click=self.click if click is None else click,
            accent=self.accent if accent is None else accent,
        )

    def to_json(self) -> dict:
        return {
            "strum": self.strum.wire,
            "kick": _round3(self.kick),
            "snare": _round3(self.snare),
            "hat": _round3(self.hat),
            "click": _round3(self.click),
            "accent": self.accent,
        }

    @classmethod
    def from_json(cls, data: dict) -> "RhythmStep":
        if not isinstance(data, dict):
            raise ValueError(f"Invalid RhythmStep JSON: {data!r}")
        raw_strum = data.get("strum")
        strum = StrumStroke.REST if raw_strum is None else StrumStroke.try_parse(raw_strum)
        if strum is None:
            raise ValueError(f"Invalid RhythmStep strum: {raw_strum!r}")

        def read_vel(field: str) -> float:
            raw = data.get(field)
            if raw is None:
                return 0.0
            if not _is_num(raw):
                raise ValueError(f"Invalid RhythmStep {field}: {raw!r}")
            v = float(raw)
            if not math.isfinite(v) or v < 0.0 or v > 1.0:
                raise ValueError(f"RhythmStep {field} out of range 0..1: {raw!r}")
            return v

        raw_accent = data.get("accent")
        if raw_accent is not None and not isinstance(raw_accent, bool):
            raise ValueError(f"Invalid RhythmStep accent: {raw_accent!r}")

        return cls(
            strum=strum,
            kick=read_vel("kick"),
            snare=read_vel("snare"),
            hat=read_vel("hat"),
            click=read_vel("click"),
            accent=bool(raw_accent) if raw_accent is not None else False,
        )

    def __repr__(self) -> str:
        bang = ", !" if self.accent else ""
        return (
            f"RhythmStep({self.strum.wire}, k:{_round2(self.kick)}, s:{_round2(self.snare)}, "
            f"h:{_round2(self.hat)}, c:{_round2(self.click)}{bang})"
        )


RhythmStep.EMPTY = RhythmStep()
RhythmStep.empty = RhythmStep.EMPTY


@dataclass(frozen=True, init=False)
class RhythmPreset:
    """A complete rhythm groove preset (time signature, tempo, swing, drums, strums, click)."""

    id: str
    name: str
    description: str
    source: RhythmSource
    source_song_id: str | None
    source_url: str | None
    style: str
    tags: tuple[str, ...]
    favourite: bool
    bpm: float
    beats_per_bar: int
    beat_unit: int
    subdivision: int
    swing: float
    bars: int
    steps: tuple[RhythmStep, ...]
    kit: str
    added_at: datetime | None
    last_played_at: datetime | None

    def __init__(
        self,
        *,
        id: str,
        name: str,
        bpm: float,
        beats_per_bar: int,
        subdivision: int,
        steps: Iterable[RhythmStep],
        description: str = "",
        source: RhythmSource = RhythmSource.CUSTOM,
        source_song_id: str | None = None,
        source_url: str | None = None,
        style: str = "other",
        tags: Iterable[str] = (),
        favourite: bool = False,
        beat_unit: int = 4,
        swing: float = 0.0,
        bars: int = 1,
        kit: str | RhythmKit = "acoustic",
        added_at: datetime | None = None,
        last_played_at: datetime | None = None,
    ):
        if not _finite(bpm) or float(bpm) < MIN_RHYTHM_BPM or float(bpm) > MAX_RHYTHM_BPM:
            raise ValueError(f"bpm must be finite and in {MIN_RHYTHM_BPM}..{MAX_RHYTHM_BPM}: {bpm!r}")
        if not _is_int(beats_per_bar) or not (MIN_BEATS_PER_BAR <= beats_per_bar <= MAX_BEATS_PER_BAR):
            raise ValueError(f"beats_per_bar must be in {MIN_BEATS_PER_BAR}..{MAX_BEATS_PER_BAR}: {beats_per_bar!r}")
        if not _is_int(beat_unit) or beat_unit not in (4, 8):
            raise ValueError(f"beat_unit must be 4 or 8: {beat_unit!r}")
        if not _is_int(subdivision) or not (MIN_SUBDIVISION <= subdivision <= MAX_SUBDIVISION):
            raise ValueError(f"subdivision must be in {MIN_SUBDIVISION}..{MAX_SUBDIVISION}: {subdivision!r}")
        if not _finite(swing) or float(swing) < MIN_RHYTHM_SWING or float(swing) > MAX_RHYTHM_SWING:
            raise ValueError(f"swing must be finite and in {MIN_RHYTHM_SWING}..{MAX_RHYTHM_SWING}: {swing!r}")
        if not _is_int(bars) or not (MIN_RHYTHM_BARS <= bars <= MAX_RHYTHM_BARS):
            raise ValueError(f"bars must be in {MIN_RHYTHM_BARS}..{MAX_RHYTHM_BARS}: {bars!r}")
        step_tuple = tuple(steps)
        expected = beats_per_bar * subdivision * bars
        if len(step_tuple) != expected:
            raise ValueError(
                f"steps length {len(step_tuple)} != expected {expected} ({beats_per_bar} * {subdivision} * {bars})"
            )

        def to_utc(dt: datetime | None) -> datetime | None:
            if dt is None:
                return None
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.astimezone(timezone.utc)

        object.__setattr__(self, "id", id)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "source_song_id", source_song_id)
        object.__setattr__(self, "source_url", source_url)
        object.__setattr__(self, "style", style)
        object.__setattr__(self, "tags", tuple(tags))
        object.__setattr__(self, "favourite", bool(favourite))
        object.__setattr__(self, "bpm", float(bpm))
        object.__setattr__(self, "beats_per_bar", beats_per_bar)
        object.__setattr__(self, "beat_unit", beat_unit)
        object.__setattr__(self, "subdivision", subdivision)
        object.__setattr__(self, "swing", float(swing))
        object.__setattr__(self, "bars", bars)
        object.__setattr__(self, "steps", step_tuple)
        object.__setattr__(self, "kit", RhythmKit.parse(kit).value)
        object.__setattr__(self, "added_at", to_utc(added_at))
        object.__setattr__(self, "last_played_at", to_utc(last_played_at))

    @property
    def time_signature_label(self) -> str:
        """Human-readable time signature (e.g. ``'4/4'``, ``'5/4'``, ``'6/8'``, ``'7/8'``)."""
        return f"{self.beats_per_bar}/{self.beat_unit}"

    @property
    def time_signature(self) -> TimeSignature:
        return TimeSignature(self.beats_per_bar, self.beat_unit)

    @property
    def steps_per_bar(self) -> int:
        return self.beats_per_bar * self.subdivision

    @property
    def total_steps(self) -> int:
        return self.steps_per_bar * self.bars

    @property
    def is_built_in(self) -> bool:
        return self.source is RhythmSource.BUILTIN

    @property
    def strum_summary(self) -> str:
        """Compact strum summary (e.g. ``'D - D U - U D U'``, or bars separated by ``' | '``)."""
        if self.bars <= 1:
            return " ".join(s.strum.wire for s in self.steps)
        per_bar = self.steps_per_bar
        bar_parts = [
            " ".join(self.steps[b * per_bar + i].strum.wire for i in range(per_bar))
            for b in range(self.bars)
        ]
        return " | ".join(bar_parts)

    def to_engine_steps_json(self) -> list[dict]:
        """Serializes ``steps`` into the compact step list expected by the audio rhythm engine."""
        return [s.to_json() for s in self.steps]

    def copy_with(
        self,
        *,
        id: str | None = None,
        name: str | None = None,
        description: str | None = None,
        source: RhythmSource | None = None,
        source_song_id: str | None = None,
        clear_source_song_id: bool = False,
        source_url: str | None = None,
        clear_source_url: bool = False,
        style: str | None = None,
        tags: Iterable[str] | None = None,
        favourite: bool | None = None,
        bpm: float | None = None,
        beats_per_bar: int | None = None,
        beat_unit: int | None = None,
        subdivision: int | None = None,
        swing: float | None = None,
        bars: int | None = None,
        steps: Iterable[RhythmStep] | None = None,
        kit: str | RhythmKit | None = None,
        added_at: datetime | None = None,
        clear_added_at: bool = False,
        last_played_at: datetime | None = None,
        clear_last_played_at: bool = False,
    ) -> "RhythmPreset":
        next_beats = int(_clamp(self.beats_per_bar if beats_per_bar is None else beats_per_bar,
                                MIN_BEATS_PER_BAR, MAX_BEATS_PER_BAR))
        next_unit = self.beat_unit if beat_unit is None else beat_unit
        next_sub = int(_clamp(self.subdivision if subdivision is None else subdivision,
                              MIN_SUBDIVISION, MAX_SUBDIVISION))
        next_bars = int(_clamp(self.bars if bars is None else bars, MIN_RHYTHM_BARS, MAX_RHYTHM_BARS))
        next_total = next_beats * next_sub * next_bars
        if steps is not None:
            next_steps = tuple(steps)
        elif next_total == len(self.steps):
            next_steps = self.steps
        else:
            next_steps = tuple(
                self.steps[i] if i < len(self.steps) else self.steps[i % len(self.steps)]
                for i in range(next_total)
            )
        next_bpm = self.bpm if bpm is None else (
            float(_clamp(bpm, MIN_RHYTHM_BPM, MAX_RHYTHM_BPM)) if _finite(bpm) else self.bpm
        )
        next_swing = self.swing if swing is None else (
            float(_clamp(swing, MIN_RHYTHM_SWING, MAX_RHYTHM_SWING)) if _finite(swing) else self.swing
        )
        return RhythmPreset(
            id=self.id if id is None else id,
            name=self.name if name is None else name,
            description=self.description if description is None else description,
            source=self.source if source is None else source,
            source_song_id=None if clear_source_song_id else (
                self.source_song_id if source_song_id is None else source_song_id
            ),
            source_url=None if clear_source_url else (
                self.source_url if source_url is None else source_url
            ),
            style=self.style if style is None else style,
            tags=self.tags if tags is None else tags,
            favourite=self.favourite if favourite is None else favourite,
            bpm=next_bpm,
            beats_per_bar=next_beats,
            beat_unit=next_unit,
            subdivision=next_sub,
            swing=next_swing,
            bars=next_bars,
            steps=next_steps,
            kit=self.kit if kit is None else kit,
            added_at=None if clear_added_at else (self.added_at if added_at is None else added_at),
            last_played_at=None if clear_last_played_at else (
                self.last_played_at if last_played_at is None else last_played_at
            ),
        )

    def to_json(self) -> dict:
        out: dict = {
            "version": 1,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "source": self.source.id,
        }
        if self.source_song_id is not None:
            out["source_song_id"] = self.source_song_id
        if self.source_url is not None:
            out["source_url"] = self.source_url
        out.update({
            "style": self.style,
            "tags": list(self.tags),
            "favourite": self.favourite,
            "bpm": _round2(self.bpm),
            "beats_per_bar": self.beats_per_bar,
            "beat_unit": self.beat_unit,
            "subdivision": self.subdivision,
            "swing": _round3(self.swing),
            "bars": self.bars,
            "kit": self.kit,
            "steps": [s.to_json() for s in self.steps],
        })
        if self.added_at is not None:
            out["added_at"] = dart_iso(self.added_at)
        if self.last_played_at is not None:
            out["last_played_at"] = dart_iso(self.last_played_at)
        return out

    @classmethod
    def from_json(cls, data: dict) -> "RhythmPreset":
        if not isinstance(data, dict):
            raise ValueError(f"Invalid RhythmPreset JSON: {data!r}")
        version = data.get("version")
        if version is not None and (not _is_int(version) or version != 1):
            raise ValueError(f"Unsupported RhythmPreset version: {version!r}")

        raw_id = data.get("id")
        raw_name = data.get("name")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError(f"Invalid RhythmPreset id: {raw_id!r}")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Invalid RhythmPreset name: {raw_name!r}")

        raw_desc = data.get("description")
        if raw_desc is not None and not isinstance(raw_desc, str):
            raise ValueError(f"Invalid RhythmPreset description: {raw_desc!r}")

        raw_source = data.get("source")
        source = RhythmSource.CUSTOM if raw_source is None else RhythmSource.try_parse(raw_source)
        if source is None:
            raise ValueError(f"Invalid RhythmPreset source: {raw_source!r}")

        raw_song_id = data.get("source_song_id")
        if raw_song_id is not None and not isinstance(raw_song_id, str):
            raise ValueError(f"Invalid RhythmPreset source_song_id: {raw_song_id!r}")

        raw_url = data.get("source_url")
        if raw_url is not None and not isinstance(raw_url, str):
            raise ValueError(f"Invalid RhythmPreset source_url: {raw_url!r}")

        raw_style = data.get("style")
        if raw_style is not None and not isinstance(raw_style, str):
            raise ValueError(f"Invalid RhythmPreset style: {raw_style!r}")

        raw_tags = data.get("tags")
        if raw_tags is not None and not isinstance(raw_tags, list):
            raise ValueError(f"Invalid RhythmPreset tags: {raw_tags!r}")
        tags: list[str] = []
        if isinstance(raw_tags, list):
            for t in raw_tags:
                if not isinstance(t, str):
                    raise ValueError(f"Invalid tag in RhythmPreset: {t!r}")
                clean = clip_line(t, MAX_RHYTHM_TAG_CHARS)
                if clean and clean not in tags and len(tags) < MAX_RHYTHM_TAGS:
                    tags.append(clean)

        raw_fav = data.get("favourite")
        if raw_fav is not None and not isinstance(raw_fav, bool):
            raise ValueError(f"Invalid RhythmPreset favourite: {raw_fav!r}")

        raw_bpm = data.get("bpm")
        if not _is_num(raw_bpm):
            raise ValueError(f"Invalid RhythmPreset bpm: {raw_bpm!r}")
        bpm = float(raw_bpm)
        if not math.isfinite(bpm) or bpm < MIN_RHYTHM_BPM or bpm > MAX_RHYTHM_BPM:
            raise ValueError(f"RhythmPreset bpm out of range ({MIN_RHYTHM_BPM}..{MAX_RHYTHM_BPM}): {bpm}")

        raw_beats = data.get("beats_per_bar")
        if not _is_int(raw_beats) or not (MIN_BEATS_PER_BAR <= raw_beats <= MAX_BEATS_PER_BAR):
            raise ValueError(f"Invalid RhythmPreset beats_per_bar: {raw_beats!r}")

        raw_unit = data.get("beat_unit")
        beat_unit = 4 if raw_unit is None else raw_unit
        if not _is_int(beat_unit) or beat_unit not in (4, 8):
            raise ValueError(f"Invalid RhythmPreset beat_unit (must be 4 or 8): {raw_unit!r}")

        raw_sub = data.get("subdivision")
        if not _is_int(raw_sub) or not (MIN_SUBDIVISION <= raw_sub <= MAX_SUBDIVISION):
            raise ValueError(f"Invalid RhythmPreset subdivision: {raw_sub!r}")

        raw_swing = data.get("swing")
        if raw_swing is not None and not _is_num(raw_swing):
            raise ValueError(f"Invalid RhythmPreset swing: {raw_swing!r}")
        swing = float(raw_swing) if _is_num(raw_swing) else 0.0
        if not math.isfinite(swing) or swing < MIN_RHYTHM_SWING or swing > MAX_RHYTHM_SWING:
            raise ValueError(f"RhythmPreset swing out of range ({MIN_RHYTHM_SWING}..{MAX_RHYTHM_SWING}): {swing}")

        raw_bars = data.get("bars")
        bars = 1 if raw_bars is None else raw_bars
        if not _is_int(bars) or not (MIN_RHYTHM_BARS <= bars <= MAX_RHYTHM_BARS):
            raise ValueError(f"Invalid RhythmPreset bars: {raw_bars!r}")

        raw_kit = data.get("kit")
        if raw_kit is not None and not isinstance(raw_kit, str):
            raise ValueError(f"Invalid RhythmPreset kit: {raw_kit!r}")
        kit = RhythmKit.parse(raw_kit).value if raw_kit is not None else RhythmKit.ACOUSTIC.value

        raw_steps = data.get("steps")
        expected = raw_beats * raw_sub * bars
        if not isinstance(raw_steps, list) or len(raw_steps) != expected:
            got = len(raw_steps) if isinstance(raw_steps, list) else type(raw_steps).__name__
            raise ValueError(f"Invalid RhythmPreset steps length: expected {expected}, got {got}")
        steps = []
        for item in raw_steps:
            if not isinstance(item, dict):
                raise ValueError(f"Invalid RhythmStep entry: {item!r}")
            steps.append(RhythmStep.from_json(item))

        def parse_opt_date(field: str) -> datetime | None:
            raw = data.get(field)
            if raw is None:
                return None
            if not isinstance(raw, str):
                raise ValueError(f"Invalid RhythmPreset {field}: {raw!r}")
            return parse_dart_time(raw)

        name = clip_line(raw_name, MAX_RHYTHM_NAME_CHARS)
        if not name:
            raise ValueError("RhythmPreset name is empty after sanitization")

        return cls(
            id=raw_id.strip(),
            name=name,
            description=clip_line(raw_desc or "", MAX_RHYTHM_DESCRIPTION_CHARS),
            source=source,
            source_song_id=None if (raw_song_id is None or not raw_song_id.strip()) else raw_song_id,
            source_url=None if (raw_url is None or not raw_url.strip()) else raw_url,
            style=normalize_style(raw_style) or "other",
            tags=tags,
            favourite=bool(raw_fav) if raw_fav is not None else False,
            bpm=bpm,
            beats_per_bar=raw_beats,
            beat_unit=beat_unit,
            subdivision=raw_sub,
            swing=swing,
            bars=bars,
            steps=steps,
            kit=kit,
            added_at=parse_opt_date("added_at"),
            last_played_at=parse_opt_date("last_played_at"),
        )

    def __repr__(self) -> str:
        return f'RhythmPreset({self.id}, "{self.name}", {self.time_signature_label} @ {_round2(self.bpm)} BPM)'


# ---------------------------------------------------------------------------
# Step builder helper
# ---------------------------------------------------------------------------

def _build_steps(
    *,
    strums: str,
    kick: list[float],
    snare: list[float],
    hat: list[float],
    click: list[float],
    accents: set[int] | frozenset[int] = frozenset({0}),
) -> list[RhythmStep]:
    tokens = strums.strip().split()
    n = len(tokens)
    assert len(kick) == n and len(snare) == n and len(hat) == n and len(click) == n
    return [
        RhythmStep(
            strum=StrumStroke.try_parse(tokens[i]) or StrumStroke.REST,
            kick=kick[i],
            snare=snare[i],
            hat=hat[i],
            click=click[i],
            accent=i in accents,
        )
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# 14 Built-in Rhythm Presets
# ---------------------------------------------------------------------------

BUILT_IN_RHYTHM_PRESETS: tuple[RhythmPreset, ...] = (
    # 1. Basic Rock (4/4, 112 BPM)
    RhythmPreset(
        id="builtin_basic_rock",
        name="Basic Rock",
        description="Driving 4/4 rock beat with steady eighth-note hi-hat, kick on 1 & 3+, and crisp backbeat on 2 & 4.",
        source=RhythmSource.BUILTIN,
        style="rock",
        tags=("4/4", "rock", "backbeat", "beginner"),
        bpm=112,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        steps=_build_steps(
            strums="D - D U D - D U",
            kick=[1.00, 0.00, 0.00, 0.00, 0.92, 0.60, 0.00, 0.00],
            snare=[0.00, 0.00, 0.95, 0.00, 0.00, 0.00, 1.00, 0.00],
            hat=[0.85, 0.55, 0.78, 0.55, 0.82, 0.55, 0.78, 0.62],
            click=[1.00, 0.00, 0.60, 0.00, 0.75, 0.00, 0.60, 0.00],
            accents={0},
        ),
    ),
    # 2. Campfire Folk (4/4, 100 BPM — classic D - D U - U D U)
    RhythmPreset(
        id="builtin_campfire_folk",
        name="Campfire Folk",
        description="The iconic acoustic campfire strumming pattern (D - D U - U D U) with warm acoustic pulse.",
        source=RhythmSource.BUILTIN,
        style="folk",
        tags=("4/4", "folk", "campfire", "acoustic", "beginner"),
        bpm=100,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        kit="cajon",
        steps=_build_steps(
            strums="D - D U - U D U",
            kick=[0.92, 0.00, 0.00, 0.45, 0.00, 0.72, 0.00, 0.00],
            snare=[0.00, 0.00, 0.68, 0.00, 0.00, 0.00, 0.74, 0.00],
            hat=[0.58, 0.35, 0.52, 0.38, 0.55, 0.42, 0.52, 0.40],
            click=[1.00, 0.00, 0.55, 0.00, 0.72, 0.00, 0.55, 0.00],
            accents={0},
        ),
    ),
    # 3. Pop Ballad (4/4, 82 BPM)
    RhythmPreset(
        id="builtin_pop_ballad",
        name="Pop Ballad",
        description="Spacious slow 4/4 pop ballad groove with gentle eighth-note motion and lyrical backbeat.",
        source=RhythmSource.BUILTIN,
        style="pop",
        tags=("4/4", "pop", "ballad", "slow"),
        bpm=82,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        steps=_build_steps(
            strums="D - D - D U D U",
            kick=[0.90, 0.00, 0.00, 0.00, 0.78, 0.50, 0.00, 0.00],
            snare=[0.00, 0.00, 0.78, 0.00, 0.00, 0.00, 0.85, 0.00],
            hat=[0.62, 0.36, 0.54, 0.36, 0.58, 0.36, 0.54, 0.42],
            click=[1.00, 0.00, 0.55, 0.00, 0.70, 0.00, 0.55, 0.00],
            accents={0},
        ),
    ),
    # 4. Blues Shuffle (4/4, 96 BPM, swing 0.33)
    RhythmPreset(
        id="builtin_blues_shuffle",
        name="Blues Shuffle",
        description="Classic 12-bar triplet shuffle groove with swung eighth notes, crisp backbeat, and percussive chucks.",
        source=RhythmSource.BUILTIN,
        style="blues",
        tags=("4/4", "blues", "shuffle", "swing"),
        bpm=96,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.33,
        bars=1,
        steps=_build_steps(
            strums="D U X U D U X U",
            kick=[0.95, 0.00, 0.00, 0.45, 0.88, 0.00, 0.00, 0.50],
            snare=[0.00, 0.00, 0.90, 0.00, 0.00, 0.00, 0.95, 0.00],
            hat=[0.85, 0.55, 0.75, 0.62, 0.82, 0.55, 0.75, 0.65],
            click=[1.00, 0.00, 0.65, 0.00, 0.75, 0.00, 0.65, 0.00],
            accents={0},
        ),
    ),
    # 5. Take Five Jazz (5/4, 170 BPM, swing 0.30, 3+2 grouping)
    RhythmPreset(
        id="builtin_take_five_5_4",
        name="Take Five Jazz",
        description="Iconic 5/4 jazz groove in 3+2 grouping (accents on beats 1 & 4) with swung ride and syncopated comping.",
        source=RhythmSource.BUILTIN,
        style="jazz",
        tags=("5/4", "odd-meter", "jazz", "swing", "take-five"),
        bpm=170,
        beats_per_bar=5,
        beat_unit=4,
        subdivision=2,
        swing=0.30,
        bars=1,
        kit="jazz",
        steps=_build_steps(
            strums="D - D U D - D - D U",
            kick=[0.90, 0.00, 0.00, 0.00, 0.00, 0.00, 0.82, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.75, 0.00, 0.52, 0.00, 0.00, 0.00, 0.80, 0.00],
            hat=[0.90, 0.00, 0.80, 0.65, 0.75, 0.00, 0.88, 0.65, 0.76, 0.52],
            click=[1.00, 0.00, 0.50, 0.00, 0.50, 0.00, 0.85, 0.00, 0.50, 0.00],
            accents={0, 6},
        ),
    ),
    # 6. Jazz Swing Ride (4/4, 132 BPM, swing 0.33)
    RhythmPreset(
        id="builtin_jazz_swing",
        name="Jazz Swing Ride",
        description="Classic jazz swing ride pattern (spang-a-lang) with feathered kick, 2 & 4 chick, and Freddie Green comping.",
        source=RhythmSource.BUILTIN,
        style="jazz",
        tags=("4/4", "jazz", "swing", "ride"),
        bpm=132,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.33,
        bars=1,
        kit="jazz",
        steps=_build_steps(
            strums="D - - U D - - U",
            kick=[0.48, 0.00, 0.00, 0.00, 0.42, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.38, 0.00, 0.00, 0.00, 0.35, 0.48],
            hat=[0.86, 0.00, 0.92, 0.66, 0.82, 0.00, 0.92, 0.70],
            click=[1.00, 0.00, 0.72, 0.00, 0.65, 0.00, 0.72, 0.00],
            accents={0},
        ),
    ),
    # 7. Classic Waltz (3/4, 108 BPM, boom-chick-chick)
    RhythmPreset(
        id="builtin_waltz_3_4",
        name="Classic Waltz",
        description="Traditional 3/4 waltz feel (boom-chick-chick) with strong beat 1 and light beats 2 & 3.",
        source=RhythmSource.BUILTIN,
        style="folk",
        tags=("3/4", "waltz", "folk", "acoustic"),
        bpm=108,
        beats_per_bar=3,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        steps=_build_steps(
            strums="D - D U D U",
            kick=[0.95, 0.00, 0.00, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.68, 0.00, 0.62, 0.00],
            hat=[0.72, 0.00, 0.62, 0.36, 0.60, 0.38],
            click=[1.00, 0.00, 0.55, 0.00, 0.55, 0.00],
            accents={0},
        ),
    ),
    # 8. 6/8 Ballad & Folk (6/8, 138 BPM, 1-2-3 4-5-6 with accent on 1 & 4)
    RhythmPreset(
        id="builtin_irish_6_8",
        name="6/8 Ballad & Folk",
        description="Compound 6/8 feel (1-2-3 4-5-6) with accents on beats 1 & 4, great for Celtic folk and slow rock ballads.",
        source=RhythmSource.BUILTIN,
        style="folk",
        tags=("6/8", "compound", "folk", "irish", "ballad"),
        bpm=138,
        beats_per_bar=6,
        beat_unit=8,
        subdivision=1,
        swing=0.0,
        bars=1,
        steps=_build_steps(
            strums="D U D D U D",
            kick=[0.95, 0.00, 0.45, 0.60, 0.00, 0.00],
            snare=[0.00, 0.00, 0.00, 0.90, 0.00, 0.00],
            hat=[0.85, 0.45, 0.50, 0.82, 0.45, 0.55],
            click=[1.00, 0.40, 0.40, 0.85, 0.40, 0.40],
            accents={0, 3},
        ),
    ),
    # 9. Reggae Off-Beat Skank (4/4, 84 BPM, one-drop on 3, skank upstrokes on &)
    RhythmPreset(
        id="builtin_reggae_skank",
        name="Reggae Off-Beat Skank",
        description="Roots reggae one-drop groove with kick & rimshot on beat 3 and choppy guitar skank upstrokes on the off-beats.",
        source=RhythmSource.BUILTIN,
        style="reggae",
        tags=("4/4", "reggae", "one-drop", "skank"),
        bpm=84,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.12,
        bars=1,
        kit="latin",
        steps=_build_steps(
            strums="- U - U - U - U",
            kick=[0.00, 0.00, 0.00, 0.00, 1.00, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.00, 0.00, 0.95, 0.00, 0.00, 0.00],
            hat=[0.52, 0.78, 0.48, 0.78, 0.65, 0.78, 0.48, 0.82],
            click=[0.95, 0.00, 0.55, 0.00, 0.88, 0.00, 0.55, 0.00],
            accents={0, 4},
        ),
    ),
    # 10. Bossa Nova Groove (4/4, 128 BPM, 2-bar syncopated Brazilian clave)
    RhythmPreset(
        id="builtin_bossa_nova",
        name="Bossa Nova Groove",
        description="Authentic two-bar Brazilian bossa nova with surdo bass pulse and syncopated cross-stick clave.",
        source=RhythmSource.BUILTIN,
        style="latin",
        tags=("4/4", "latin", "bossa-nova", "clave", "syncopated"),
        bpm=128,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=2,
        kit="latin",
        steps=_build_steps(
            strums="D - - U - D - U - - D - - U D -",
            kick=[0.90, 0.00, 0.00, 0.65, 0.85, 0.00, 0.00, 0.65, 0.90, 0.00, 0.00, 0.65, 0.85, 0.00, 0.00, 0.65],
            snare=[0.82, 0.00, 0.00, 0.82, 0.00, 0.00, 0.82, 0.00, 0.00, 0.00, 0.82, 0.00, 0.00, 0.82, 0.00, 0.00],
            hat=[0.58, 0.40, 0.52, 0.40, 0.56, 0.40, 0.52, 0.42, 0.58, 0.40, 0.52, 0.40, 0.56, 0.40, 0.52, 0.42],
            click=[1.00, 0.00, 0.55, 0.00, 0.70, 0.00, 0.55, 0.00, 1.00, 0.00, 0.55, 0.00, 0.70, 0.00, 0.55, 0.00],
            accents={0, 8},
        ),
    ),
    # 11. Funk 16th Groove (4/4, 102 BPM, subdivision=4 with muted X chucks)
    RhythmPreset(
        id="builtin_funk_16th",
        name="Funk 16th Groove",
        description="Tight sixteenth-note funk pocket with ghosted snare, syncopated kick, and crisp muted X guitar chucks.",
        source=RhythmSource.BUILTIN,
        style="funk",
        tags=("4/4", "funk", "16th", "groove", "chucks"),
        bpm=102,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=4,
        swing=0.08,
        bars=1,
        kit="electronic",
        steps=_build_steps(
            strums="D X U X D X U X X U D X D X U X",
            kick=[1.00, 0.00, 0.00, 0.65, 0.00, 0.00, 0.00, 0.00, 0.90, 0.00, 0.72, 0.00, 0.00, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.00, 0.00, 1.00, 0.00, 0.00, 0.35, 0.00, 0.00, 0.00, 0.00, 1.00, 0.30, 0.00, 0.00],
            hat=[0.85, 0.40, 0.68, 0.45, 0.80, 0.40, 0.68, 0.45, 0.82, 0.40, 0.68, 0.45, 0.80, 0.40, 0.72, 0.50],
            click=[1.00, 0.00, 0.00, 0.00, 0.65, 0.00, 0.00, 0.00, 0.75, 0.00, 0.00, 0.00, 0.65, 0.00, 0.00, 0.00],
            accents={0},
        ),
    ),
    # 12. Country Boom-Chick (4/4, 118 BPM)
    RhythmPreset(
        id="builtin_country_boom_chick",
        name="Country Boom-Chick",
        description="Classic country train beat with alternating bass-kick on 1 & 3 and snappy brushed snare chick on 2 & 4.",
        source=RhythmSource.BUILTIN,
        style="country",
        tags=("4/4", "country", "train-beat", "boom-chick"),
        bpm=118,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        kit="cajon",
        steps=_build_steps(
            strums="D - D U D - D U",
            kick=[0.95, 0.00, 0.00, 0.00, 0.90, 0.00, 0.00, 0.00],
            snare=[0.00, 0.35, 0.92, 0.40, 0.00, 0.35, 0.92, 0.45],
            hat=[0.65, 0.45, 0.78, 0.45, 0.65, 0.45, 0.78, 0.50],
            click=[1.00, 0.00, 0.65, 0.00, 0.75, 0.00, 0.65, 0.00],
            accents={0},
        ),
    ),
    # 13. Odd 7/8 Groove (7/8, 156 BPM, 2+2+3 Balkan grouping)
    RhythmPreset(
        id="builtin_balkan_7_8",
        name="Odd 7/8 Groove",
        description="Balkan Rachenitsa 7/8 dance groove in 2+2+3 grouping (accents on 1, 3 & 5) with pulsing percussion.",
        source=RhythmSource.BUILTIN,
        style="world",
        tags=("7/8", "odd-meter", "balkan", "world", "folk"),
        bpm=156,
        beats_per_bar=7,
        beat_unit=8,
        subdivision=1,
        swing=0.0,
        bars=1,
        kit="darbuka",
        steps=_build_steps(
            strums="D U D U D U D",
            kick=[1.00, 0.00, 0.80, 0.00, 0.95, 0.00, 0.00],
            snare=[0.00, 0.55, 0.00, 0.72, 0.00, 0.55, 0.75],
            hat=[0.85, 0.45, 0.75, 0.45, 0.88, 0.45, 0.62],
            click=[1.00, 0.35, 0.80, 0.35, 0.88, 0.35, 0.40],
            accents={0, 2, 4},
        ),
    ),
    # 14. Acoustic Pulse (4/4, 92 BPM)
    RhythmPreset(
        id="builtin_acoustic_arpeggio",
        name="Acoustic Pulse",
        description="Warm singer-songwriter acoustic pulse with soft rim backbeat and airy eighth-note strum motion.",
        source=RhythmSource.BUILTIN,
        style="acoustic",
        tags=("4/4", "acoustic", "singer-songwriter", "gentle"),
        bpm=92,
        beats_per_bar=4,
        beat_unit=4,
        subdivision=2,
        swing=0.0,
        bars=1,
        kit="cajon",
        steps=_build_steps(
            strums="D - - U D - D U",
            kick=[0.78, 0.00, 0.00, 0.00, 0.68, 0.00, 0.00, 0.00],
            snare=[0.00, 0.00, 0.46, 0.00, 0.00, 0.00, 0.52, 0.00],
            hat=[0.52, 0.32, 0.46, 0.32, 0.50, 0.32, 0.46, 0.36],
            click=[0.95, 0.00, 0.50, 0.00, 0.65, 0.00, 0.50, 0.00],
            accents={0},
        ),
    ),
)

_BUILT_IN_BY_ID: dict[str, RhythmPreset] = {p.id: p for p in BUILT_IN_RHYTHM_PRESETS}


# ---------------------------------------------------------------------------
# Pure-Python Rhythm Extraction from AnalysisResult
# ---------------------------------------------------------------------------

def _slugify(raw: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")
    return clean if clean else "preset"


def _truncate_id(preset_id: str) -> str:
    stripped = preset_id[:64] if len(preset_id) > 64 else preset_id
    trimmed = stripped.rstrip("_-")
    return trimmed if trimmed else "rhythm"


def extract_rhythm_preset(
    song=None,
    analysis: AnalysisResult | None = None,
    *,
    title: str | None = None,
    song_id: str | None = None,
    style: str | None = None,
    existing_strum: str | None = None,
    tempo_factor: float = 1.0,
    override_meter: TimeSignature | str | None = None,
    override_beats_per_bar: int | None = None,
    override_beat_unit: int | None = None,
) -> RhythmPreset:
    """Extracts a playable ``RhythmPreset`` purely in Python from an audio ``AnalysisResult``.

    Accepts either ``extract_rhythm_preset(song, analysis, override_meter=...)`` (where ``song``
    is a ``Song``, ``LibraryEntry``, or title string) or ``extract_rhythm_preset(title=...,
    analysis=..., song_id=..., style=..., existing_strum=..., tempo_factor=...,
    override_beats_per_bar=..., override_beat_unit=...)``.
    """
    if analysis is None:
        raise ValueError("analysis is required")

    resolved_title = title
    resolved_song_id = song_id
    resolved_style = style
    if song is not None:
        if isinstance(song, str):
            if resolved_title is None:
                resolved_title = song
        else:
            if resolved_title is None:
                resolved_title = getattr(song, "title", None) or ""
            if resolved_song_id is None:
                resolved_song_id = getattr(song, "id", None)
            if resolved_style is None:
                resolved_style = getattr(song, "style", None)
    if resolved_title is None:
        resolved_title = ""

    if override_meter is not None:
        parsed_meter = TimeSignature.try_parse(override_meter)
        if parsed_meter is not None:
            if override_beats_per_bar is None:
                override_beats_per_bar = parsed_meter.beats_per_bar
            if override_beat_unit is None:
                override_beat_unit = parsed_meter.beat_unit

    factor = float(tempo_factor) if (_finite(tempo_factor) and tempo_factor > 0) else 1.0

    # 1. Build effective beat timeline and BPM.
    raw_beats = sorted(float(b) for b in analysis.beats if _finite(b) and b >= 0)
    beats = _apply_tempo_factor_to_beats(raw_beats, factor)
    bpm = _resolve_effective_bpm(analysis.tempo_bpm, beats, factor)
    beat_period = 60.0 / bpm

    if len(beats) < 2:
        max_t = _estimate_duration(analysis, beat_period * 16)
        count = max(8, math.ceil(max_t / beat_period))
        beats = [i * beat_period for i in range(count)]

    drums: list[DrumHit] = list(analysis.band.drums) if analysis.band is not None else []
    has_drums = bool(drums)
    downbeats = list(analysis.downbeats)
    chords = list(analysis.chords)

    # 2. Detect or apply meter (beats_per_bar / beat_unit).
    if override_beats_per_bar is not None:
        beats_per_bar = int(_clamp(override_beats_per_bar, MIN_BEATS_PER_BAR, MAX_BEATS_PER_BAR))
    else:
        beats_per_bar = _detect_meter(
            beats=beats,
            downbeats=downbeats,
            chords=chords,
            drums=drums,
            beat_period=beat_period,
        )

    if override_beat_unit is not None:
        beat_unit = 8 if override_beat_unit == 8 else 4
    elif beats_per_bar in (6, 7) or (beats_per_bar >= 9 and bpm >= 115):
        beat_unit = 8
    else:
        beat_unit = 4

    # 3. Align bar start (beat 1 phase within 0..beats_per_bar-1).
    phase = _detect_downbeat_phase(
        beats=beats,
        beats_per_bar=beats_per_bar,
        downbeats=downbeats,
        chords=chords,
        drums=drums,
        beat_period=beat_period,
    )

    # 4. Detect swing from off-beat drum hits (or chord onsets if drumless).
    swing = _detect_swing(beats=beats, drums=drums, chords=chords)

    # 5. Pick subdivision (1 for 6/8 & 7/8, 4 for dense 16th-note straight 4/4, else 2).
    subdivision = _pick_subdivision(
        beats_per_bar=beats_per_bar,
        beat_unit=beat_unit,
        bpm=bpm,
        swing=swing,
        beats=beats,
        drums=drums,
    )

    steps_per_bar = beats_per_bar * subdivision

    # 6. Fold drums (or derive acoustic pulse from chord changes if drumless).
    chord_change_density = _fold_chord_changes(
        beats=beats,
        chords=chords,
        beats_per_bar=beats_per_bar,
        subdivision=subdivision,
        phase=phase,
    )

    if has_drums:
        kick, snare, hat = _fold_drums_across_bars(
            beats=beats,
            drums=drums,
            beats_per_bar=beats_per_bar,
            subdivision=subdivision,
            phase=phase,
            swing=swing,
        )
    else:
        kick, snare, hat = _derive_drumless_groove(
            beats_per_bar=beats_per_bar,
            beat_unit=beat_unit,
            subdivision=subdivision,
            chord_change_density=chord_change_density,
        )

    # 7. Build clicks and accents based on meter grouping.
    accent_steps = _meter_accent_steps(beats_per_bar, beat_unit, subdivision)
    click = [0.0] * steps_per_bar
    for s in range(steps_per_bar):
        if s == 0:
            click[s] = 1.0
        elif s in accent_steps:
            click[s] = 0.85
        elif s % subdivision == 0:
            beat_idx = s // subdivision
            click[s] = 0.72 if (beats_per_bar == 4 and beat_idx == 2) else 0.55

    # 8. Map existing_strum or synthesize authentic strokes from the groove.
    strums = _parse_existing_strum(existing_strum, steps_per_bar)
    if strums is None:
        strums = _synthesize_strums(
            beats_per_bar=beats_per_bar,
            beat_unit=beat_unit,
            subdivision=subdivision,
            swing=swing,
            kick=kick,
            snare=snare,
            hat=hat,
            chord_change_density=chord_change_density,
            accent_steps=accent_steps,
        )

    steps = [
        RhythmStep(
            strum=strums[s],
            kick=kick[s],
            snare=snare[s],
            hat=hat[s],
            click=click[s],
            accent=s in accent_steps,
        )
        for s in range(steps_per_bar)
    ]

    clean_title = clip_line(resolved_title, MAX_RHYTHM_NAME_CHARS)
    display_title = clean_title if clean_title else "Song Rhythm"
    final_style = normalize_style(resolved_style) or ("rock" if has_drums else "acoustic")
    time_sig = f"{beats_per_bar}/{beat_unit}"
    tags = [time_sig]
    if swing >= 0.14:
        tags.append("swing")
    tags.append("drums" if has_drums else "acoustic")
    if final_style not in ("other", "acoustic"):
        tags.append(final_style)

    slug_base = _slugify(resolved_song_id or display_title)
    preset_id = _truncate_id(f"song_{slug_base}")
    swung_note = ", swung" if swing >= 0.14 else ""

    return RhythmPreset(
        id=preset_id,
        name=display_title,
        description=f'Extracted from "{display_title}" ({time_sig}, {_dart_round(bpm)} BPM{swung_note}).',
        source=RhythmSource.SONG,
        source_song_id=resolved_song_id,
        style=final_style,
        tags=tags,
        bpm=_round2(bpm),
        beats_per_bar=beats_per_bar,
        beat_unit=beat_unit,
        subdivision=subdivision,
        swing=_round2(swing),
        bars=1,
        steps=steps,
    )


def _apply_tempo_factor_to_beats(beats: list[float], factor: float) -> list[float]:
    if len(beats) < 2:
        return beats
    if abs(factor - 0.5) < 0.05:
        return [beats[i] for i in range(0, len(beats), 2)]
    if abs(factor - 2.0) < 0.05:
        out: list[float] = []
        for i in range(len(beats) - 1):
            out.append(beats[i])
            out.append((beats[i] + beats[i + 1]) * 0.5)
        out.append(beats[-1])
        return out
    return beats


def _resolve_effective_bpm(tempo_bpm: float, beats: list[float], factor: float) -> float:
    bpm: float | None = None
    if _finite(tempo_bpm) and tempo_bpm > 0:
        bpm = float(tempo_bpm) * factor
    elif len(beats) >= 2:
        diffs = sorted(beats[i + 1] - beats[i] for i in range(len(beats) - 1) if beats[i + 1] > beats[i])
        if diffs:
            med = diffs[len(diffs) // 2]
            if med > 0.05:
                bpm = 60.0 / med
    return float(_clamp(100.0 if bpm is None else bpm, MIN_RHYTHM_BPM, MAX_RHYTHM_BPM))


def _estimate_duration(analysis: AnalysisResult, fallback: float) -> float:
    max_t = 0.0
    for c in analysis.chords:
        if c.end > max_t:
            max_t = c.end
    if analysis.band is not None:
        for h in analysis.band.drums:
            if h.time > max_t:
                max_t = h.time
    return max_t if max_t > 1.0 else fallback


def _nearest_beat_index(beats: list[float], t: float) -> int:
    lo = 0
    hi = len(beats) - 1
    while lo < hi:
        mid = (lo + hi) >> 1
        if beats[mid] < t:
            lo = mid + 1
        else:
            hi = mid
    if lo > 0 and abs(t - beats[lo - 1]) < abs(beats[lo] - t):
        return lo - 1
    return lo


def _detect_meter(
    *,
    beats: list[float],
    downbeats: list[float],
    chords: list[TimedChord],
    drums: list[DrumHit],
    beat_period: float,
) -> int:
    candidates = (3, 4, 5, 6, 7)
    if len(beats) < 6:
        return 4

    # Signal A: Downbeat spacing consistency
    downbeat_scores = {m: 0.0 for m in candidates}
    if len(downbeats) >= 3:
        db_idx = [_nearest_beat_index(beats, d) for d in downbeats]
        counts: dict[int, int] = {}
        total_diffs = 0
        for i in range(len(db_idx) - 1):
            d = db_idx[i + 1] - db_idx[i]
            if 3 <= d <= 7:
                counts[d] = counts.get(d, 0) + 1
                total_diffs += 1
        if total_diffs >= 2:
            for m in candidates:
                frac = counts.get(m, 0) / total_diffs
                downbeat_scores[m] = frac * 0.28 if m == 4 else frac * 0.70

    # Signal B: Chord-change beat periodicity & label autocorrelation
    chord_scores = {m: 0.0 for m in candidates}
    change_beat_indices: list[int] = []
    prev_label: str | None = None
    for c in chords:
        if c.is_no_chord or c.label == prev_label:
            continue
        prev_label = c.label
        idx = _nearest_beat_index(beats, c.start)
        if not change_beat_indices or idx != change_beat_indices[-1]:
            change_beat_indices.append(idx)

    beat_labels: list[str | None] = [None] * len(beats)
    chord_cursor = 0
    for b in range(len(beats)):
        probe = beats[b] + beat_period * 0.15
        while chord_cursor < len(chords) and chords[chord_cursor].end <= probe:
            chord_cursor += 1
        if (chord_cursor < len(chords) and chords[chord_cursor].start <= probe
                and not chords[chord_cursor].is_no_chord):
            beat_labels[b] = chords[chord_cursor].label

    if len(change_beat_indices) >= 3:
        for m in candidates:
            bins = [0] * m
            for idx in change_beat_indices:
                bins[idx % m] += 1
            n = float(len(change_beat_indices))
            entropy = 0.0
            for count in bins:
                if count > 0:
                    p = count / n
                    entropy -= p * math.log(p)
            concentration = 1.0 - (entropy / math.log(m))

            matches = 0
            pairs = 0
            for b in range(len(beat_labels) - m):
                a_lbl = beat_labels[b]
                c_lbl = beat_labels[b + m]
                if a_lbl is not None and c_lbl is not None:
                    pairs += 1
                    if a_lbl == c_lbl:
                        matches += 1
            label_auto = matches / pairs if pairs >= 4 else 0.0

            lag_matches = 0
            lag_total = 0
            for i in range(len(change_beat_indices) - 1):
                d1 = change_beat_indices[i + 1] - change_beat_indices[i]
                if d1 > 0:
                    lag_total += 1
                    if d1 % m == 0:
                        lag_matches += 1
                if i + 2 < len(change_beat_indices):
                    d2 = change_beat_indices[i + 2] - change_beat_indices[i]
                    if d2 > 0:
                        lag_total += 1
                        if d2 % m == 0:
                            lag_matches += 1
            lag_score = lag_matches / lag_total if lag_total > 0 else 0.0

            chord_scores[m] = concentration * 0.55 + label_auto * 0.30 + lag_score * 0.15

    # Signal C: Drum onset beat-vector autocorrelation
    drum_scores = {m: 0.0 for m in candidates}
    if len(drums) >= 6 and len(beats) >= 8:
        feats = [[0.0] * 6 for _ in range(len(beats))]
        b_cur = 0
        for h in drums:
            if h.time < beats[0] - beat_period * 0.3 or h.time > beats[-1] + beat_period:
                continue
            while b_cur + 1 < len(beats) and beats[b_cur + 1] <= h.time:
                b_cur += 1
            dur = (beats[b_cur + 1] - beats[b_cur]) if (b_cur + 1 < len(beats)) else beat_period
            if dur <= 0.05:
                continue
            frac = (h.time - beats[b_cur]) / dur
            if frac < 0.28:
                target_beat = b_cur
                is_off = False
            elif frac > 0.78 and b_cur + 1 < len(beats):
                target_beat = b_cur + 1
                is_off = False
            else:
                target_beat = b_cur
                is_off = True
            if h.kind is DrumKind.kick:
                base = 0
            elif h.kind is DrumKind.snare:
                base = 2
            else:
                base = 4
            slot = base + (1 if is_off else 0)
            if h.velocity > feats[target_beat][slot]:
                feats[target_beat][slot] = h.velocity

        weights = (2.2, 1.4, 2.2, 1.2, 0.7, 0.6)
        for m in candidates:
            dot = 0.0
            norm_a = 0.0
            norm_b = 0.0
            for b in range(len(feats) - m):
                fa = feats[b]
                fb = feats[b + m]
                for k in range(6):
                    wa = fa[k] * weights[k]
                    wb = fb[k] * weights[k]
                    dot += wa * wb
                    norm_a += wa * wa
                    norm_b += wb * wb
            denom = math.sqrt(norm_a * norm_b)
            drum_scores[m] = dot / denom if denom > 1e-6 else 0.0

    # Combine weighted scores.
    has_drum_signal = any(v > 0.15 for v in drum_scores.values())
    has_chord_signal = len(change_beat_indices) >= 3
    total: dict[int, float] = {}
    for m in candidates:
        s = downbeat_scores[m]
        if has_drum_signal:
            s += drum_scores[m] * 1.15
        if has_chord_signal:
            s += chord_scores[m] * 1.00
        if m == 4:
            s += 0.05
        total[m] = s

    if has_drum_signal and (drum_scores[3] >= drum_scores[6] - 0.06) and (chord_scores[3] >= chord_scores[6] - 0.05):
        total[6] -= 0.12

    best_m = 4
    best_score = -1.0
    for m in candidates:
        if total[m] > best_score:
            best_score = total[m]
            best_m = m
    return best_m


def _detect_downbeat_phase(
    *,
    beats: list[float],
    beats_per_bar: int,
    downbeats: list[float],
    chords: list[TimedChord],
    drums: list[DrumHit],
    beat_period: float,
) -> int:
    scores = [0.0] * beats_per_bar

    if len(downbeats) >= 2:
        db_idx = [_nearest_beat_index(beats, d) for d in downbeats]
        agreeing = sum(1 for i in range(len(db_idx) - 1) if db_idx[i + 1] - db_idx[i] == beats_per_bar)
        if agreeing * 2 >= len(db_idx) - 1:
            for idx in db_idx:
                scores[idx % beats_per_bar] += 2.0 / len(db_idx)

    prev: str | None = None
    changes = 0
    change_counts = [0] * beats_per_bar
    for c in chords:
        if c.is_no_chord or c.label == prev:
            continue
        prev = c.label
        change_counts[_nearest_beat_index(beats, c.start) % beats_per_bar] += 1
        changes += 1
    if changes > 0:
        for r in range(beats_per_bar):
            scores[r] += (change_counts[r] / changes) * 1.8

    if drums:
        kick_sum = [0.0] * beats_per_bar
        snare_sum = [0.0] * beats_per_bar
        for h in drums:
            idx = _nearest_beat_index(beats, h.time)
            if abs(h.time - beats[idx]) > beat_period * 0.28:
                continue
            r = idx % beats_per_bar
            if h.kind is DrumKind.kick:
                kick_sum[r] += h.velocity
            elif h.kind is DrumKind.snare:
                snare_sum[r] += h.velocity
        max_k = max(kick_sum)
        max_s = max(snare_sum)
        for r in range(beats_per_bar):
            if max_k > 0:
                scores[r] += (kick_sum[r] / max_k) * 1.1
            if max_s > 0:
                scores[r] -= (snare_sum[r] / max_s) * 0.55

    scores[0] += 0.08
    best_phase = 0
    for r in range(1, beats_per_bar):
        if scores[r] > scores[best_phase]:
            best_phase = r
    return best_phase


def _detect_swing(*, beats: list[float], drums: list[DrumHit], chords: list[TimedChord]) -> float:
    if len(beats) < 4:
        return 0.0
    samples: list[tuple[float, float]] = []

    def add_time(t: float, weight: float) -> None:
        if t < beats[0] or t >= beats[-1]:
            return
        lo = 0
        hi = len(beats) - 1
        while lo + 1 < hi:
            mid = (lo + hi) >> 1
            if beats[mid] <= t:
                lo = mid
            else:
                hi = mid
        dur = beats[lo + 1] - beats[lo]
        if dur <= 0.12:
            return
        frac = (t - beats[lo]) / dur
        if 0.40 <= frac <= 0.76:
            samples.append((frac, weight))

    for h in drums:
        w = h.velocity * 1.2 if h.kind is DrumKind.hat else h.velocity
        add_time(h.time, w)
    if len(samples) < 4:
        for c in chords:
            if not c.is_no_chord:
                add_time(c.start, 0.7)
    if len(samples) < 4:
        return 0.0

    samples.sort(key=lambda pair: pair[0])
    total_w = sum(w for _, w in samples)
    if total_w <= 0:
        return 0.0
    acc = 0.0
    median = 0.5
    for frac, w in samples:
        acc += w
        if acc >= total_w * 0.5:
            median = frac
            break

    if median < 0.56:
        return 0.0
    return float(_clamp((median - 0.50) * 2.0, MIN_RHYTHM_SWING, MAX_RHYTHM_SWING))


def _pick_subdivision(
    *,
    beats_per_bar: int,
    beat_unit: int,
    bpm: float,
    swing: float,
    beats: list[float],
    drums: list[DrumHit],
) -> int:
    if beat_unit == 8:
        return 1
    if beats_per_bar == 4 and bpm <= 118 and swing < 0.12 and len(drums) >= 16 and len(beats) >= 8:
        sixteenth_hits = 0
        total_hits = 0
        b_cur = 0
        for h in drums:
            if h.time < beats[0] or h.time >= beats[-1]:
                continue
            while b_cur + 1 < len(beats) and beats[b_cur + 1] <= h.time:
                b_cur += 1
            dur = beats[b_cur + 1] - beats[b_cur]
            if dur <= 0.15:
                continue
            frac = (h.time - beats[b_cur]) / dur
            total_hits += 1
            if abs(frac - 0.25) < 0.08 or abs(frac - 0.75) < 0.08:
                sixteenth_hits += 1
        if total_hits >= 12 and sixteenth_hits / total_hits >= 0.22:
            return 4
    return 2


def _fold_chord_changes(
    *,
    beats: list[float],
    chords: list[TimedChord],
    beats_per_bar: int,
    subdivision: int,
    phase: int,
) -> list[float]:
    steps_per_bar = beats_per_bar * subdivision
    counts = [0.0] * steps_per_bar
    if len(beats) < 2 or not chords:
        return counts
    prev: str | None = None
    total = 0
    for c in chords:
        if c.is_no_chord or c.label == prev:
            continue
        prev = c.label
        idx = _nearest_beat_index(beats, c.start)
        beat_in_bar = (idx - phase) % beats_per_bar
        counts[beat_in_bar * subdivision] += 1.0
        total += 1
    if total > 0:
        max_c = max(counts)
        if max_c > 0:
            counts = [v / max_c for v in counts]
    return counts


def _fold_drums_across_bars(
    *,
    beats: list[float],
    drums: list[DrumHit],
    beats_per_bar: int,
    subdivision: int,
    phase: int,
    swing: float,
) -> tuple[list[float], list[float], list[float]]:
    steps_per_bar = beats_per_bar * subdivision
    bar_starts = [i for i in range(phase, len(beats) - beats_per_bar + 1, beats_per_bar)]
    if not bar_starts:
        return [0.0] * steps_per_bar, [0.0] * steps_per_bar, [0.0] * steps_per_bar

    if len(bar_starts) >= 4:
        first_bar = math.floor(len(bar_starts) * 0.1)
        last_bar = max(first_bar + 1, math.ceil(len(bar_starts) * 0.9))
    else:
        first_bar = 0
        last_bar = len(bar_starts)
    active_bars = last_bar - first_bar

    kick_sum = [0.0] * steps_per_bar
    snare_sum = [0.0] * steps_per_bar
    hat_sum = [0.0] * steps_per_bar
    kick_hits = [0] * steps_per_bar
    snare_hits = [0] * steps_per_bar
    hat_hits = [0] * steps_per_bar

    sorted_drums = sorted(drums, key=lambda h: h.time)
    cursor = 0

    for bar_idx in range(first_bar, last_bar):
        b0 = bar_starts[bar_idx]
        b_end_idx = b0 + beats_per_bar
        last_beat_dur = (
            beats[b_end_idx] - beats[b_end_idx - 1]
            if b_end_idx < len(beats)
            else beats[b_end_idx - 1] - beats[b_end_idx - 2]
        )
        bar_start_t = beats[b0]
        bar_end_t = beats[b_end_idx] if b_end_idx < len(beats) else (beats[b_end_idx - 1] + last_beat_dur)
        avg_step_dur = (bar_end_t - bar_start_t) / steps_per_bar
        tol = avg_step_dur * 0.45

        while cursor < len(sorted_drums) and sorted_drums[cursor].time < bar_start_t - tol:
            cursor += 1

        step_times = [0.0] * steps_per_bar
        for s in range(steps_per_bar):
            bi = s // subdivision
            sub = s % subdivision
            t_start = beats[b0 + bi]
            t_next = beats[b0 + bi + 1] if (b0 + bi + 1 < len(beats)) else (t_start + last_beat_dur)
            frac = sub / subdivision
            if subdivision == 2 and sub == 1 and swing > 0:
                frac = 0.5 + swing * 0.5
            elif subdivision == 4 and sub % 2 == 1 and swing > 0:
                frac += swing * 0.25
            step_times[s] = t_start + (t_next - t_start) * frac

        bar_kick = [0.0] * steps_per_bar
        bar_snare = [0.0] * steps_per_bar
        bar_hat = [0.0] * steps_per_bar

        j = cursor
        while j < len(sorted_drums) and sorted_drums[j].time <= bar_end_t + tol:
            h = sorted_drums[j]
            j += 1
            best_s = -1
            best_dist = tol
            for s in range(steps_per_bar):
                d = abs(h.time - step_times[s])
                if d < best_dist:
                    best_dist = d
                    best_s = s
            if best_s < 0:
                continue
            if h.kind is DrumKind.kick:
                if h.velocity > bar_kick[best_s]:
                    bar_kick[best_s] = h.velocity
            elif h.kind is DrumKind.snare:
                if h.velocity > bar_snare[best_s]:
                    bar_snare[best_s] = h.velocity
            else:
                if h.velocity > bar_hat[best_s]:
                    bar_hat[best_s] = h.velocity

        for s in range(steps_per_bar):
            if bar_kick[s] > 0:
                kick_sum[s] += bar_kick[s]
                kick_hits[s] += 1
            if bar_snare[s] > 0:
                snare_sum[s] += bar_snare[s]
                snare_hits[s] += 1
            if bar_hat[s] > 0:
                hat_sum[s] += bar_hat[s]
                hat_hits[s] += 1

    def finalize(sums: list[float], hits: list[int], min_presence: float, target_peak: float) -> list[float]:
        raw = [0.0] * steps_per_bar
        peak = 0.0
        for s in range(steps_per_bar):
            presence = hits[s] / active_bars
            if presence < min_presence or hits[s] == 0:
                continue
            mean_vel = sums[s] / hits[s]
            v = mean_vel * (0.55 + 0.45 * presence)
            raw[s] = v
            if v > peak:
                peak = v
        if 0.05 < peak < target_peak:
            scale = target_peak / peak
            for s in range(steps_per_bar):
                raw[s] = _clamp(raw[s] * scale, 0.0, 1.0)
        return [_round2(_clamp(v, 0.0, 1.0)) for v in raw]

    return (
        finalize(kick_sum, kick_hits, 0.25, 0.92),
        finalize(snare_sum, snare_hits, 0.25, 0.90),
        finalize(hat_sum, hat_hits, 0.22, 0.80),
    )


def _derive_drumless_groove(
    *,
    beats_per_bar: int,
    beat_unit: int,
    subdivision: int,
    chord_change_density: list[float],
) -> tuple[list[float], list[float], list[float]]:
    n = beats_per_bar * subdivision
    kick = [0.0] * n
    snare = [0.0] * n
    hat = [0.0] * n

    kick[0] = 0.80
    if beats_per_bar == 3:
        snare[1 * subdivision] = 0.55
        snare[2 * subdivision] = 0.50
    elif beats_per_bar == 4:
        kick[2 * subdivision] = 0.68
        snare[1 * subdivision] = 0.58
        snare[3 * subdivision] = 0.62
    elif beats_per_bar == 5:
        kick[3 * subdivision] = 0.72
        snare[1 * subdivision] = 0.55
        snare[4 * subdivision] = 0.60
    elif beats_per_bar == 6 and beat_unit == 8:
        kick[3 * subdivision] = 0.55
        snare[3 * subdivision] = 0.75
    elif beats_per_bar == 7 and beat_unit == 8:
        kick[2 * subdivision] = 0.68
        kick[4 * subdivision] = 0.76
        snare[1 * subdivision] = 0.48
        snare[3 * subdivision] = 0.55
        snare[6 * subdivision] = 0.60
    else:
        for b in range(1, beats_per_bar):
            if b % 2 == 1:
                snare[b * subdivision] = 0.55
            else:
                kick[b * subdivision] = 0.65

    for s in range(n):
        if s % subdivision == 0:
            hat[s] = 0.58 if s == 0 else 0.46
            if chord_change_density[s] >= 0.4 and kick[s] < 0.55 and snare[s] < 0.55:
                kick[s] = 0.55
        elif subdivision == 2:
            hat[s] = 0.30
        elif subdivision == 4 and s % 2 == 0:
            hat[s] = 0.32

    return kick, snare, hat


def _meter_accent_steps(beats_per_bar: int, beat_unit: int, subdivision: int) -> set[int]:
    if beats_per_bar == 5:
        return {0, 3 * subdivision}
    if beats_per_bar == 6 and beat_unit == 8:
        return {0, 3 * subdivision}
    if beats_per_bar == 7 and beat_unit == 8:
        return {0, 2 * subdivision, 4 * subdivision}
    if beats_per_bar == 9 and beat_unit == 8:
        return {0, 2 * subdivision, 4 * subdivision, 6 * subdivision}
    return {0}


def _parse_existing_strum(raw: str | None, steps_per_bar: int) -> list[StrumStroke] | None:
    if raw is None or not raw.strip():
        return None
    parsed: list[StrumStroke] = []
    for ch in raw:
        if ch in (" ", "\t", "|"):
            continue
        stroke = StrumStroke.try_parse(ch)
        if stroke is None:
            return None
        parsed.append(stroke)
    if not any(s in (StrumStroke.DOWN, StrumStroke.UP) for s in parsed):
        return None
    if len(parsed) == steps_per_bar:
        return parsed
    if len(parsed) < steps_per_bar and steps_per_bar % len(parsed) == 0:
        ratio = steps_per_bar // len(parsed)
        return [parsed[i // ratio] if i % ratio == 0 else StrumStroke.REST for i in range(steps_per_bar)]
    return [parsed[i % len(parsed)] for i in range(steps_per_bar)]


def _synthesize_strums(
    *,
    beats_per_bar: int,
    beat_unit: int,
    subdivision: int,
    swing: float,
    kick: list[float],
    snare: list[float],
    hat: list[float],
    chord_change_density: list[float],
    accent_steps: set[int],
) -> list[StrumStroke]:
    n = beats_per_bar * subdivision
    out = [StrumStroke.REST] * n

    if subdivision == 1:
        for s in range(n):
            if s in accent_steps or kick[s] >= 0.45:
                out[s] = StrumStroke.DOWN
            elif snare[s] >= 0.45 or hat[s] >= 0.40 or chord_change_density[s] >= 0.4:
                out[s] = StrumStroke.UP if (s % 2 == 1) else StrumStroke.DOWN
    elif subdivision == 2:
        is_one_drop = (
            beats_per_bar == 4
            and kick[0] < 0.15
            and kick[4] >= 0.65
            and snare[4] >= 0.65
            and hat[1] > hat[0]
            and hat[3] > hat[2]
        )
        if is_one_drop:
            return [StrumStroke.UP if (s % 2 == 1) else StrumStroke.REST for s in range(n)]

        for s in range(n):
            is_on_beat = (s % 2 == 0)
            if s == 0:
                out[s] = StrumStroke.DOWN
            elif is_on_beat:
                if s in accent_steps or kick[s] >= 0.35 or chord_change_density[s] >= 0.35:
                    out[s] = StrumStroke.DOWN
                elif snare[s] >= 0.45:
                    out[s] = StrumStroke.MUTE if swing >= 0.25 else StrumStroke.DOWN
            else:
                active = kick[s] >= 0.35 or snare[s] >= 0.35 or hat[s] >= 0.48
                turnaround = s == n - 1 and hat[s] >= 0.30
                if active or turnaround:
                    out[s] = StrumStroke.UP
    else:
        for s in range(n):
            if s == 0 or s in accent_steps or kick[s] >= 0.55:
                out[s] = StrumStroke.DOWN
            elif snare[s] >= 0.60:
                out[s] = StrumStroke.DOWN if (s % subdivision == 0) else StrumStroke.MUTE
            elif s % 2 == 0 and (hat[s] >= 0.55 or kick[s] >= 0.35):
                out[s] = StrumStroke.UP
            elif hat[s] >= 0.38:
                out[s] = StrumStroke.MUTE

    audible_count = sum(1 for s in out if s in (StrumStroke.DOWN, StrumStroke.UP))
    if audible_count < 2:
        out[0] = StrumStroke.DOWN
        mid = int(_clamp(n // 2, 1, n - 1))
        out[mid] = StrumStroke.DOWN
        if n > 2:
            out[n - 1] = StrumStroke.UP
    return out


# ---------------------------------------------------------------------------
# File-backed RhythmLibrary (`~/.local/share/omarchy-chords/rhythms/`)
# ---------------------------------------------------------------------------

def _bare_path(path) -> str:
    text = os.fsdecode(os.fspath(path))
    if not text or "\x00" in text:
        raise ValueError(f"Invalid root_dir: {path!r}")
    stripped = text.rstrip("/")
    return stripped if stripped else "/"


class RhythmLibrary:
    """Manages built-in + user-saved ``RhythmPreset``s under ``root_dir`` (``rhythms_dir()``).

    User presets live at ``<root_dir>/<id>.json`` (0600 in a 0700 folder, atomic writes,
    bounded 256 KiB reads with ``O_NOFOLLOW``), soft-deleted files move to ``.trash/``, and
    built-in favourite / last-played overrides live in ``_favourites.json``.
    """

    def __init__(self, root_dir=None, *, clock: Callable[[], datetime] | None = None):
        self.root_dir = _bare_path(rhythms_dir() if root_dir is None else root_dir)
        self._clock = clock or _now_utc

    def _now(self) -> datetime:
        when = self._clock()
        if when.tzinfo is None:
            when = when.astimezone()
        return when.astimezone(timezone.utc)

    @property
    def trash_dir(self) -> str:
        return os.path.join(self.root_dir, ".trash")

    @property
    def favourites_file(self) -> str:
        return os.path.join(self.root_dir, "_favourites.json")

    def _ensure_root(self) -> None:
        make_private_folder(self.root_dir)
        chmod_path(self.root_dir, 0o700)

    def _ensure_trash(self) -> None:
        self._ensure_root()
        make_private_folder(self.trash_dir)
        chmod_path(self.trash_dir, 0o700)

    def lock(self, body=None):
        """Re-entrant exclusive flock on ``<root_dir>/.lock``.

        Works both as a context manager (``with lib.lock():``) and with a callable
        (``lib.lock(fn)``).
        """
        self._ensure_root()
        flock = FileLock(os.path.join(self.root_dir, ".lock"))
        if body is None:
            return flock
        with flock:
            return body()

    @staticmethod
    def _validate_id(preset_id: str) -> None:
        if not isinstance(preset_id, str) or not _VALID_PRESET_ID.match(preset_id):
            raise RhythmError("invalid_id", f'Invalid rhythm preset id: "{preset_id}"')

    def _preset_path(self, preset_id: str) -> str:
        self._validate_id(preset_id)
        return os.path.join(self.root_dir, f"{preset_id}.json")

    def _trash_path(self, preset_id: str) -> str:
        self._validate_id(preset_id)
        return os.path.join(self.trash_dir, f"{preset_id}.json")

    def generate_id(self, prefix: str = "rhythm") -> str:
        """Generates a unique safe preset ID not colliding with built-ins, saved presets, or trash."""
        clean_prefix = _slugify(prefix)[:32]
        for _ in range(32):
            ms = int(self._now().timestamp() * 1000)
            ts = _to_base36(ms)
            rand = _rand_base36(6)
            candidate = _truncate_id(f"{clean_prefix}_{ts}_{rand}")
            if candidate in _BUILT_IN_BY_ID:
                continue
            if (file_type(self._preset_path(candidate)) == "notFound"
                    and file_type(self._trash_path(candidate)) == "notFound"):
                return candidate
        raise RhythmError("id_collision", "Could not allocate unique rhythm preset id")

    def _read_built_in_meta(self) -> tuple[set[str], dict[str, datetime]]:
        if file_type(self.favourites_file) == "notFound":
            return set(), {}
        raw = read_regular_no_follow(self.favourites_file, max_bytes=_MAX_FAVOURITES_BYTES)
        if not raw:
            return set(), {}
        try:
            data = _loads(raw)
        except ValueError:
            return set(), {}
        if not isinstance(data, dict):
            return set(), {}
        favs: set[str] = set()
        raw_favs = data.get("favourites")
        if isinstance(raw_favs, list):
            for item in raw_favs:
                if isinstance(item, str) and item in _BUILT_IN_BY_ID:
                    favs.add(item)
        played: dict[str, datetime] = {}
        raw_played = data.get("last_played")
        if isinstance(raw_played, dict):
            for k, v in raw_played.items():
                if isinstance(k, str) and k in _BUILT_IN_BY_ID and isinstance(v, str):
                    try:
                        played[k] = parse_dart_time(v)
                    except ValueError:
                        continue
        return favs, played

    def _write_built_in_meta(self, favourites: set[str], last_played: dict[str, datetime]) -> None:
        self._ensure_root()
        payload: dict = {
            "version": 1,
            "favourites": sorted(favourites),
        }
        if last_played:
            payload["last_played"] = {k: dart_iso(v) for k, v in last_played.items()}
        atomic_private_write(self.favourites_file, _pretty(payload), private_folder=True)

    @staticmethod
    def _apply_built_in_meta(
        preset: RhythmPreset,
        favs: set[str],
        played: dict[str, datetime],
    ) -> RhythmPreset:
        is_fav = preset.id in favs
        last = played.get(preset.id)
        if is_fav == preset.favourite and last == preset.last_played_at:
            return preset
        return preset.copy_with(favourite=is_fav, last_played_at=last)

    def _read_preset_file(self, path: str, *, expected_id: str | None = None) -> RhythmPreset | None:
        raw = read_regular_no_follow(path, max_bytes=MAX_RHYTHM_FILE_BYTES)
        if not raw:
            return None
        try:
            decoded = _loads(raw)
            if not isinstance(decoded, dict):
                return None
            parsed = RhythmPreset.from_json(decoded)
            if expected_id is not None and parsed.id != expected_id:
                return parsed.copy_with(id=expected_id)
            return parsed
        except (ValueError, TypeError, KeyError):
            return None

    def _read_user_presets(self, folder: str) -> list[RhythmPreset]:
        if file_type(folder) != "directory":
            return []
        out: list[RhythmPreset] = []
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return []
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = entry.name
            if name.startswith(".") or name.startswith("_") or not name.endswith(".json"):
                continue
            preset_id = name[:-5]
            if not _VALID_PRESET_ID.match(preset_id) or preset_id in _BUILT_IN_BY_ID:
                continue
            preset = self._read_preset_file(entry.path, expected_id=preset_id)
            if preset is not None:
                out.append(preset)

        def sort_key(p: RhythmPreset):
            # Most recently added first; presets without added_at after; tie-break by name A-Z.
            if p.added_at is not None:
                return (0, -p.added_at.timestamp(), p.name.lower())
            return (1, 0.0, p.name.lower())

        out.sort(key=sort_key)
        return out

    def get(self, preset_id: str) -> RhythmPreset | None:
        """Gets one preset by ``preset_id`` (built-in or user-saved), or None if not found."""
        built_in = _BUILT_IN_BY_ID.get(preset_id)
        if built_in is not None:
            favs, played = self._read_built_in_meta()
            return self._apply_built_in_meta(built_in, favs, played)
        if not isinstance(preset_id, str) or not _VALID_PRESET_ID.match(preset_id):
            return None
        return self._read_preset_file(self._preset_path(preset_id), expected_id=preset_id)

    def by_id(self, preset_id: str) -> RhythmPreset | None:
        """Alias for :meth:`get`."""
        return self.get(preset_id)

    def list(
        self,
        *,
        search: str | None = None,
        style: str | None = None,
        source: RhythmSource | None = None,
        favourite_only: bool | None = None,
        beats_per_bar: int | None = None,
        include_built_ins: bool = True,
    ) -> list[RhythmPreset]:
        """Lists built-ins + user presets with optional search, style, source, favourite, and meter filters."""
        favs, played = self._read_built_in_meta()
        combined: list[RhythmPreset] = []
        if include_built_ins:
            for b in BUILT_IN_RHYTHM_PRESETS:
                combined.append(self._apply_built_in_meta(b, favs, played))
        combined.extend(self._read_user_presets(self.root_dir))

        filtered = combined
        if source is not None:
            filtered = [p for p in filtered if p.source is source]
        if favourite_only is True:
            filtered = [p for p in filtered if p.favourite]
        if beats_per_bar is not None:
            filtered = [p for p in filtered if p.beats_per_bar == beats_per_bar]
        if style is not None and style.strip():
            want = style_key(normalize_style(style) or style)
            filtered = [p for p in filtered if style_key(p.style) == want]
        if search is not None and search.strip():
            q = search.strip().lower()
            filtered = [
                p for p in filtered
                if (
                    q in p.name.lower()
                    or q in p.description.lower()
                    or q in p.style.lower()
                    or q in p.time_signature_label.lower()
                    or q in p.strum_summary.lower()
                    or any(q in t.lower() for t in p.tags)
                )
            ]
        return filtered

    def all(self, *, include_built_ins: bool = True) -> list[RhythmPreset]:
        """All presets (built-ins + user presets)."""
        return self.list(include_built_ins=include_built_ins)

    def save(self, preset: RhythmPreset) -> RhythmPreset:
        """Atomically saves a user ``preset`` to ``<root_dir>/<id>.json`` (0600)."""
        with self.lock():
            pid = preset.id.strip() if isinstance(preset.id, str) else ""
            if not pid:
                pid = self.generate_id(prefix=preset.name)
            if pid in _BUILT_IN_BY_ID:
                raise RhythmError("builtin_readonly", f'Built-in rhythm preset "{pid}" cannot be overwritten')
            self._validate_id(pid)
            now = self._now()
            normalized = preset.copy_with(
                id=pid,
                source=RhythmSource.CUSTOM if preset.source is RhythmSource.BUILTIN else preset.source,
                added_at=preset.added_at or now,
            )
            self._ensure_root()
            atomic_private_write(self._preset_path(pid), export_preset_json(normalized), private_folder=True)
            return normalized

    def import_presets(self, presets: Iterable[RhythmPreset]) -> list[RhythmPreset]:
        """Saves a batch of imported presets atomically, allocating fresh IDs if needed."""
        with self.lock():
            saved: list[RhythmPreset] = []
            for p in presets:
                pid = p.id.strip() if isinstance(p.id, str) else ""
                if (not pid or not _VALID_PRESET_ID.match(pid) or pid in _BUILT_IN_BY_ID
                        or file_type(self._preset_path(pid)) != "notFound"):
                    pid = self.generate_id(prefix=p.name)
                src = RhythmSource.FILE if p.source is RhythmSource.BUILTIN else p.source
                saved.append(self.save(p.copy_with(id=pid, source=src)))
            return saved

    def _allocate_unique_trash_path(self, preset_id: str) -> str:
        for n in range(2, 10000):
            suffix = f"_{n}"
            max_prefix = 64 - len(suffix)
            prefix = preset_id[:max_prefix]
            candidate = os.path.join(self.trash_dir, f"{prefix}{suffix}.json")
            if file_type(candidate) == "notFound":
                return candidate
        raise RhythmError("trash_collision", f'Could not allocate unique trash file for "{preset_id}"')

    def delete(self, preset_id: str) -> None:
        """Soft-deletes a user preset by moving ``<id>.json`` to ``.trash/<id>.json``."""
        with self.lock():
            if preset_id in _BUILT_IN_BY_ID:
                raise RhythmError("builtin_readonly", f'Built-in rhythm preset "{preset_id}" cannot be deleted')
            self._validate_id(preset_id)
            src = self._preset_path(preset_id)
            if file_type(src) != "file":
                raise RhythmError("not_found", f'Rhythm preset not found: "{preset_id}"')
            self._ensure_trash()
            dst = self._trash_path(preset_id)
            if file_type(dst) != "notFound":
                os.rename(dst, self._allocate_unique_trash_path(preset_id))
            os.rename(src, dst)

    def restore(self, preset_id: str) -> RhythmPreset:
        """Restores a previously soft-deleted preset from ``.trash/<id>.json``."""
        with self.lock():
            self._validate_id(preset_id)
            src = self._trash_path(preset_id)
            if file_type(src) != "file":
                raise RhythmError("not_in_trash", f'Rhythm preset "{preset_id}" is not in trash')
            dst = self._preset_path(preset_id)
            if file_type(dst) != "notFound":
                raise RhythmError("already_exists", f'Rhythm preset "{preset_id}" already exists')
            trashed = self._read_preset_file(src, expected_id=preset_id)
            if trashed is None:
                raise RhythmError("not_found", f'Trashed rhythm preset "{preset_id}" is unreadable')
            os.rename(src, dst)
            return trashed

    def undo_delete(self, preset_id: str) -> RhythmPreset:
        """Alias for :meth:`restore`."""
        return self.restore(preset_id)

    def list_trash(self) -> list[RhythmPreset]:
        """Lists soft-deleted user presets in ``.trash/``."""
        return self._read_user_presets(self.trash_dir)

    def empty_trash(self) -> None:
        """Permanently removes all trashed presets."""
        with self.lock():
            if file_type(self.trash_dir) != "directory":
                return
            for entry in list(os.scandir(self.trash_dir)):
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    try:
                        os.unlink(entry.path)
                    except FileNotFoundError:
                        pass

    def toggle_favourite(self, preset_id: str) -> RhythmPreset:
        """Toggles the favourite star on either a built-in preset (via ``_favourites.json``)
        or a saved user preset."""
        with self.lock():
            built_in = _BUILT_IN_BY_ID.get(preset_id)
            if built_in is not None:
                favs, played = self._read_built_in_meta()
                next_favs = set(favs)
                if preset_id in next_favs:
                    next_favs.remove(preset_id)
                else:
                    next_favs.add(preset_id)
                self._write_built_in_meta(next_favs, played)
                return self._apply_built_in_meta(built_in, next_favs, played)
            self._validate_id(preset_id)
            existing = self._read_preset_file(self._preset_path(preset_id), expected_id=preset_id)
            if existing is None:
                raise RhythmError("not_found", f'Rhythm preset not found: "{preset_id}"')
            updated = existing.copy_with(favourite=not existing.favourite)
            atomic_private_write(self._preset_path(preset_id), export_preset_json(updated), private_folder=True)
            return updated

    def touch_played(self, preset_id: str) -> RhythmPreset:
        """Records ``last_played_at = now`` for either a built-in preset or a saved user preset."""
        with self.lock():
            now = self._now()
            built_in = _BUILT_IN_BY_ID.get(preset_id)
            if built_in is not None:
                favs, played = self._read_built_in_meta()
                next_played = dict(played)
                next_played[preset_id] = now
                self._write_built_in_meta(favs, next_played)
                return self._apply_built_in_meta(built_in, favs, next_played)
            self._validate_id(preset_id)
            existing = self._read_preset_file(self._preset_path(preset_id), expected_id=preset_id)
            if existing is None:
                raise RhythmError("not_found", f'Rhythm preset not found: "{preset_id}"')
            updated = existing.copy_with(last_played_at=now)
            atomic_private_write(self._preset_path(preset_id), export_preset_json(updated), private_folder=True)
            return updated


# ---------------------------------------------------------------------------
# Export / Import JSON helpers
# ---------------------------------------------------------------------------

def export_preset_json(preset: RhythmPreset) -> str:
    """Pretty-printed JSON export of a single ``RhythmPreset``."""
    return _pretty(preset.to_json())


def export_pack_json(
    pack_name: str,
    presets: Iterable[RhythmPreset],
    *,
    description: str = "",
) -> str:
    """Pretty-printed JSON export of a named pack of ``presets``."""
    payload: dict = {
        "version": 1,
        "pack": clip_line(pack_name, MAX_RHYTHM_NAME_CHARS),
    }
    if description.strip():
        payload["description"] = clip_line(description, MAX_RHYTHM_DESCRIPTION_CHARS)
    payload["presets"] = [p.to_json() for p in presets]
    return _pretty(payload)


def _fresh_import_id(name: str) -> str:
    slug = _slugify(name)[:28]
    return _truncate_id(f"imp_{slug}_{_rand_base36(8)}")


def _sanitize_https_url(raw) -> str | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    # printable ASCII only: no spaces, control characters or other characters urlsplit would drop
    if not trimmed or len(trimmed) > MAX_RHYTHM_URL_CHARS or not _URL_SAFE_RE.fullmatch(trimmed):
        return None
    try:
        parts = urlsplit(trimmed)
    except ValueError:
        return None
    if (parts.scheme.lower() != "https" or not parts.hostname
            or parts.username is not None or parts.password is not None):
        return None
    return trimmed


def parse_rhythm_import_json(
    raw: str,
    *,
    default_source: RhythmSource = RhythmSource.FILE,
    source_url: str | None = None,
    id_generator: Callable[[], str] | None = None,
) -> list[RhythmPreset]:
    """Parses either a single ``RhythmPreset`` JSON object OR a pack object
    ``{"version": 1, "pack": "...", "presets": [...]}``.

    Caps imported packs at ``MAX_RHYTHM_IMPORT_PRESETS`` (100), enforces
    ``MAX_RHYTHM_DOWNLOAD_BYTES`` (512 KiB), validates every preset strictly, and sanitizes
    metadata & regenerates fresh IDs (imported presets never retain ``builtin_*`` IDs or
    ``RhythmSource.BUILTIN``).
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Rhythm import JSON is empty")
    if len(raw.encode("utf-8")) > MAX_RHYTHM_DOWNLOAD_BYTES:
        raise ValueError(f"Rhythm import JSON exceeds {MAX_RHYTHM_DOWNLOAD_BYTES} bytes")

    decoded = _loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError("Rhythm import JSON must be an object")

    if "presets" in decoded:
        version = decoded.get("version")
        if version is not None and (not _is_int(version) or version != 1):
            raise ValueError(f"Unsupported rhythm pack version: {version!r}")
        raw_list = decoded.get("presets")
        if not isinstance(raw_list, list) or not raw_list:
            raise ValueError('Rhythm pack "presets" must be a non-empty list')
        raw_presets: list[dict] = []
        for item in raw_list[:MAX_RHYTHM_IMPORT_PRESETS]:
            if not isinstance(item, dict):
                raise ValueError(f"Invalid preset entry in pack: {item!r}")
            raw_presets.append(dict(item))
    else:
        raw_presets = [dict(decoded)]

    effective_source = RhythmSource.FILE if default_source is RhythmSource.BUILTIN else default_source
    clean_source_url = _sanitize_https_url(source_url)
    seen_ids: set[str] = set()
    out: list[RhythmPreset] = []

    for item in raw_presets:
        sanitized = dict(item)
        raw_name = sanitized.get("name")
        if not isinstance(raw_name, str) or not clip_line(raw_name, MAX_RHYTHM_NAME_CHARS):
            raise ValueError(f"Imported rhythm preset missing valid name: {raw_name!r}")
        clean_name = clip_line(raw_name, MAX_RHYTHM_NAME_CHARS)
        while True:
            fresh_id = id_generator() if id_generator is not None else _fresh_import_id(clean_name)
            if (_VALID_PRESET_ID.match(fresh_id) and fresh_id not in _BUILT_IN_BY_ID
                    and fresh_id not in seen_ids):
                seen_ids.add(fresh_id)
                break

        sanitized["id"] = fresh_id
        sanitized["name"] = clean_name
        sanitized["source"] = effective_source.id
        if isinstance(sanitized.get("description"), str):
            sanitized["description"] = clip_line(sanitized["description"], MAX_RHYTHM_DESCRIPTION_CHARS)
        item_url = clean_source_url or _sanitize_https_url(sanitized.get("source_url"))
        if item_url is not None:
            sanitized["source_url"] = item_url
        else:
            sanitized.pop("source_url", None)
        sanitized.pop("source_song_id", None)

        out.append(RhythmPreset.from_json(sanitized))
    return out


# ---------------------------------------------------------------------------
# Curated Web Rhythm Packs & Hardened HTTPS Download
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WebRhythmPack:
    """A curated rhythm pack available for one-click install or HTTPS download."""

    id: str
    name: str
    description: str
    style: str
    url: str
    preview_presets: tuple[RhythmPreset, ...]

    def __post_init__(self):
        object.__setattr__(self, "preview_presets", tuple(self.preview_presets))


CURATED_WEB_RHYTHM_PACKS: tuple[WebRhythmPack, ...] = (
    WebRhythmPack(
        id="pack_odd_meters_jazz",
        name="Odd Meters & Jazz Classics (5/4, 7/8, 9/8)",
        description="Essential asymmetrical jazz and prog meters including 9/8 Blue Rondo, 5/4 pulse, 7/8 fusion, and jazz waltz.",
        style="jazz",
        url="https://maprisma.com/chords/rhythms/odd-meters-jazz.json",
        preview_presets=(
            RhythmPreset(
                id="web_blue_rondo_9_8",
                name="Blue Rondo 9/8",
                description="Classic 9/8 jazz-folk grouping (2+2+2+3) with accents on beats 1, 3, 5 & 7.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/odd-meters-jazz.json",
                style="jazz",
                tags=("9/8", "odd-meter", "jazz", "2+2+2+3"),
                bpm=168,
                beats_per_bar=9,
                beat_unit=8,
                subdivision=1,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D U D U D U D U D",
                    kick=[0.95, 0.00, 0.78, 0.00, 0.80, 0.00, 0.92, 0.00, 0.00],
                    snare=[0.00, 0.50, 0.00, 0.55, 0.00, 0.55, 0.00, 0.60, 0.72],
                    hat=[0.85, 0.45, 0.75, 0.45, 0.75, 0.45, 0.88, 0.48, 0.55],
                    click=[1.00, 0.35, 0.80, 0.35, 0.80, 0.35, 0.88, 0.35, 0.40],
                    accents={0, 2, 4, 6},
                ),
            ),
            RhythmPreset(
                id="web_mission_5_4",
                name="Driving 5/4 Pulse",
                description="Energetic 5/4 rock-jazz groove with punchy 3+2 bassline pulse.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/odd-meters-jazz.json",
                style="jazz",
                tags=("5/4", "odd-meter", "driving"),
                bpm=144,
                beats_per_bar=5,
                beat_unit=4,
                subdivision=2,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D - - U D - D - D U",
                    kick=[1.00, 0.00, 0.00, 0.78, 0.00, 0.00, 0.85, 0.00, 0.65, 0.00],
                    snare=[0.00, 0.00, 0.85, 0.00, 0.00, 0.00, 0.00, 0.00, 0.90, 0.00],
                    hat=[0.85, 0.50, 0.75, 0.55, 0.78, 0.50, 0.82, 0.50, 0.75, 0.55],
                    click=[1.00, 0.00, 0.55, 0.00, 0.55, 0.00, 0.85, 0.00, 0.55, 0.00],
                    accents={0, 6},
                ),
            ),
            RhythmPreset(
                id="web_jazz_waltz_3_4",
                name="Jazz Waltz 3/4",
                description="Swung 3/4 jazz ride feel with crisp hi-hat chick on beat 2.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/odd-meters-jazz.json",
                style="jazz",
                tags=("3/4", "jazz", "waltz", "swing"),
                bpm=148,
                beats_per_bar=3,
                beat_unit=4,
                subdivision=2,
                swing=0.33,
                bars=1,
                steps=_build_steps(
                    strums="D - - U D U",
                    kick=[0.65, 0.00, 0.00, 0.00, 0.35, 0.00],
                    snare=[0.00, 0.00, 0.45, 0.00, 0.42, 0.38],
                    hat=[0.85, 0.00, 0.90, 0.65, 0.80, 0.62],
                    click=[1.00, 0.00, 0.65, 0.00, 0.60, 0.00],
                    accents={0},
                ),
            ),
        ),
    ),
    WebRhythmPack(
        id="pack_acoustic_strumming",
        name="Acoustic Strumming Essentials",
        description="Versatile acoustic guitar grooves from sunny island strums to 16th-note folk and slow 6/8 ballads.",
        style="folk",
        url="https://maprisma.com/chords/rhythms/acoustic-strumming.json",
        preview_presets=(
            RhythmPreset(
                id="web_island_strum",
                name="Island Strum",
                description="Upbeat acoustic island/ukulele groove with airy syncopation on the 2& and 3&.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/acoustic-strumming.json",
                style="folk",
                tags=("4/4", "acoustic", "island", "ukulele"),
                bpm=106,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=2,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D - D U - U D U",
                    kick=[0.82, 0.00, 0.00, 0.55, 0.00, 0.62, 0.00, 0.00],
                    snare=[0.00, 0.00, 0.52, 0.00, 0.00, 0.00, 0.58, 0.00],
                    hat=[0.65, 0.40, 0.60, 0.52, 0.55, 0.52, 0.60, 0.45],
                    click=[1.00, 0.00, 0.55, 0.00, 0.70, 0.00, 0.55, 0.00],
                    accents={0},
                ),
            ),
            RhythmPreset(
                id="web_folk_16th_drive",
                name="Driving Folk 16th",
                description="Crisp sixteenth-note acoustic strumming pattern with subtle muted accents.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/acoustic-strumming.json",
                style="folk",
                tags=("4/4", "folk", "16th", "acoustic"),
                bpm=94,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=4,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D - D U D X D U - U D U D X D U",
                    kick=[0.88, 0.00, 0.00, 0.00, 0.00, 0.00, 0.45, 0.00, 0.78, 0.00, 0.00, 0.00, 0.00, 0.00, 0.45, 0.00],
                    snare=[0.00, 0.00, 0.00, 0.00, 0.72, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.00, 0.76, 0.00, 0.00, 0.00],
                    hat=[0.65, 0.30, 0.50, 0.35, 0.60, 0.30, 0.50, 0.35, 0.62, 0.30, 0.50, 0.35, 0.60, 0.30, 0.52, 0.38],
                    click=[1.00, 0.00, 0.00, 0.00, 0.55, 0.00, 0.00, 0.00, 0.70, 0.00, 0.00, 0.00, 0.55, 0.00, 0.00, 0.00],
                    accents={0},
                ),
            ),
        ),
    ),
    WebRhythmPack(
        id="pack_latin_world",
        name="Latin & World Grooves",
        description="Vibrant percussion-driven grooves: Rumba Flamenca, Tango Habanera, and 12/8 Afrobeat.",
        style="latin",
        url="https://maprisma.com/chords/rhythms/latin-world.json",
        preview_presets=(
            RhythmPreset(
                id="web_rumba_flamenca",
                name="Rumba Flamenca",
                description="Energetic Spanish rumba with golpe accents on beat 2& and beat 4.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/latin-world.json",
                style="flamenco",
                tags=("4/4", "flamenco", "rumba", "latin"),
                bpm=116,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=2,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D U X U - U X U",
                    kick=[0.92, 0.00, 0.00, 0.75, 0.00, 0.00, 0.80, 0.00],
                    snare=[0.00, 0.00, 0.88, 0.00, 0.00, 0.45, 0.90, 0.00],
                    hat=[0.72, 0.50, 0.78, 0.58, 0.62, 0.52, 0.78, 0.55],
                    click=[1.00, 0.00, 0.65, 0.00, 0.75, 0.00, 0.65, 0.00],
                    accents={0, 3},
                ),
            ),
            RhythmPreset(
                id="web_tango_habanera",
                name="Tango Habanera",
                description="Classic habanera dotted-rhythm pulse (1, 2&, 3, 4) with dramatic articulation.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/latin-world.json",
                style="latin",
                tags=("4/4", "latin", "tango", "habanera"),
                bpm=108,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=2,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D - - U D - X -",
                    kick=[1.00, 0.00, 0.00, 0.78, 0.85, 0.00, 0.70, 0.00],
                    snare=[0.00, 0.00, 0.00, 0.62, 0.00, 0.00, 0.88, 0.00],
                    hat=[0.70, 0.35, 0.45, 0.68, 0.65, 0.35, 0.75, 0.40],
                    click=[1.00, 0.00, 0.55, 0.00, 0.75, 0.00, 0.65, 0.00],
                    accents={0, 4},
                ),
            ),
        ),
    ),
    WebRhythmPack(
        id="pack_funk_soul",
        name="Funk & Soul Pocket",
        description="Deep pocket grooves: Motown four-on-the-floor, Neo-Soul swung 16ths, and Gospel 6/8.",
        style="funk",
        url="https://maprisma.com/chords/rhythms/funk-soul.json",
        preview_presets=(
            RhythmPreset(
                id="web_motown_soul",
                name="Motown Four-on-the-Floor",
                description="Joyful 1960s Detroit soul beat with kick on every quarter note and tambourine backbeat.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/funk-soul.json",
                style="soul",
                tags=("4/4", "soul", "motown", "groove"),
                bpm=118,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=2,
                swing=0.0,
                bars=1,
                steps=_build_steps(
                    strums="D - X U D - X U",
                    kick=[0.95, 0.00, 0.82, 0.00, 0.90, 0.00, 0.82, 0.00],
                    snare=[0.00, 0.00, 0.95, 0.00, 0.00, 0.00, 0.98, 0.00],
                    hat=[0.75, 0.55, 0.88, 0.55, 0.75, 0.55, 0.88, 0.60],
                    click=[1.00, 0.00, 0.70, 0.00, 0.75, 0.00, 0.70, 0.00],
                    accents={0},
                ),
            ),
            RhythmPreset(
                id="web_neosoul_16th",
                name="Neo-Soul Swung 16th",
                description="Laid-back swung 16th-note neo-soul pocket with syncopated kick and soft ghosted snare.",
                source=RhythmSource.WEB,
                source_url="https://maprisma.com/chords/rhythms/funk-soul.json",
                style="soul",
                tags=("4/4", "soul", "neo-soul", "16th", "swing"),
                bpm=86,
                beats_per_bar=4,
                beat_unit=4,
                subdivision=4,
                swing=0.24,
                bars=1,
                steps=_build_steps(
                    strums="D - - U X - D - - U X - D - U X",
                    kick=[0.95, 0.00, 0.00, 0.62, 0.00, 0.00, 0.00, 0.52, 0.00, 0.00, 0.85, 0.00, 0.00, 0.00, 0.00, 0.00],
                    snare=[0.00, 0.00, 0.00, 0.00, 0.92, 0.00, 0.00, 0.30, 0.00, 0.00, 0.00, 0.00, 0.95, 0.00, 0.28, 0.00],
                    hat=[0.72, 0.35, 0.58, 0.42, 0.70, 0.35, 0.58, 0.40, 0.72, 0.35, 0.58, 0.42, 0.70, 0.35, 0.62, 0.45],
                    click=[1.00, 0.00, 0.00, 0.00, 0.62, 0.00, 0.00, 0.00, 0.72, 0.00, 0.00, 0.00, 0.62, 0.00, 0.00, 0.00],
                    accents={0},
                ),
            ),
        ),
    ),
)

_BLOCKED_V4_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),     # CGNAT
    ipaddress.ip_network("127.0.0.0/8"),       # loopback
    ipaddress.ip_network("169.254.0.0/16"),    # link-local / cloud metadata
    ipaddress.ip_network("172.16.0.0/12"),     # private
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.88.99.0/24"),    # 6to4 relay anycast (RFC 7526)
    ipaddress.ip_network("192.168.0.0/16"),    # private
    ipaddress.ip_network("198.18.0.0/15"),     # benchmarking
    ipaddress.ip_network("198.51.100.0/24"),   # documentation
    ipaddress.ip_network("203.0.113.0/24"),    # documentation
    ipaddress.ip_network("224.0.0.0/4"),       # multicast
    ipaddress.ip_network("240.0.0.0/4"),       # reserved / broadcast
)

_BLOCKED_V6_NETS = (
    ipaddress.ip_network("::/128"),            # unspecified
    ipaddress.ip_network("::1/128"),           # loopback
    ipaddress.ip_network("64:ff9b::/96"),      # NAT64 well-known prefix (RFC 6052): reaches IPv4 inside
    ipaddress.ip_network("64:ff9b:1::/48"),    # local-use NAT64 (RFC 8215)
    ipaddress.ip_network("100::/64"),          # discard
    ipaddress.ip_network("2001::/23"),         # IETF protocol assignments (incl. Teredo)
    ipaddress.ip_network("2001::/32"),         # Teredo (tunnels to an IPv4 host)
    ipaddress.ip_network("2001:db8::/32"),     # documentation
    ipaddress.ip_network("2002::/16"),         # 6to4 (tunnels to an IPv4 host)
    ipaddress.ip_network("3fff::/20"),         # documentation (RFC 9637)
    ipaddress.ip_network("fc00::/7"),          # ULA
    ipaddress.ip_network("fe80::/10"),         # link-local
    ipaddress.ip_network("fec0::/10"),         # site-local
    ipaddress.ip_network("ff00::/8"),          # multicast
)

#: Longest URL (initial or after a redirect) the rhythm-pack download accepts.
MAX_RHYTHM_URL_CHARS = 2048
#: Cap on the status line + headers (and chunked trailers) of a rhythm-pack answer.
MAX_RHYTHM_HEADER_BYTES = 64 * 1024

# Printable ASCII without space: everything a URL may contain once percent-encoded.
_URL_SAFE_RE = re.compile(r"[\x21-\x7e]+")


def _is_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for every address that is not plainly public: anything not ``is_global``, the private,
    loopback, link-local, multicast, reserved and documentation ranges, and IPv6 addresses that tunnel
    to an IPv4 host (NAT64, 6to4, Teredo — blocked outright); an IPv4-mapped IPv6 address is judged
    by its IPv4 address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        else:
            if any(ip in net for net in _BLOCKED_V6_NETS):
                return True
            if ip.sixtofour is not None or ip.teredo is not None:
                return True
    if (not ip.is_global or ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified):
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _BLOCKED_V4_NETS)
    return any(ip in net for net in _BLOCKED_V6_NETS)


def _check_url_text(url) -> str:
    """The URL stripped of surrounding blanks; a RhythmError for an empty, too long (more than
    ``MAX_RHYTHM_URL_CHARS``) or non-ASCII URL or one with spaces or control characters inside."""
    if not isinstance(url, str):
        raise RhythmError("invalid_url", "URL must be text")
    text = url.strip()
    if not text:
        raise RhythmError("invalid_url", "URL must not be empty")
    if len(text) > MAX_RHYTHM_URL_CHARS:
        raise RhythmError("invalid_url", f"URL is longer than {MAX_RHYTHM_URL_CHARS} characters")
    if not _URL_SAFE_RE.fullmatch(text):
        raise RhythmError("invalid_url", "URL contains spaces, control or non-ASCII characters")
    return text


#: ``getaddrinfo`` cannot be cancelled: a lookup past its deadline keeps its thread until the system
#: resolver gives up. At most this many lookups run at once in the whole process — every Rhythm
#: dialog, download and redirect hop together — and a timed-out one keeps its place until its thread
#: has really ended; a lookup that finds no free place fails at once with RhythmError("busy").
MAX_RHYTHM_DNS_LOOKUPS = 2
_DNS_SLOTS = threading.BoundedSemaphore(MAX_RHYTHM_DNS_LOOKUPS)


def _resolve_host(host: str, port: int, timeout: float) -> list:
    """``getaddrinfo`` bounded by ``timeout`` (it has no timeout of its own): runs on a daemon thread
    holding one of the process-wide ``MAX_RHYTHM_DNS_LOOKUPS`` places until it ends; a lookup still
    running at the deadline is abandoned with a RhythmError("timeout") (its place stays taken until
    the thread ends), and with no free place RhythmError("busy") is raised without a lookup."""
    if not _DNS_SLOTS.acquire(blocking=False):
        raise RhythmError("busy", "Too many DNS lookups are still running; try again in a moment")
    box: dict = {}

    def run():
        try:
            box["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as err:  # noqa: BLE001 - handed to the caller
            box["error"] = err
        finally:
            _DNS_SLOTS.release()           # only now: the lookup has really ended
    t = threading.Thread(target=run, name="rhythm-dns", daemon=True)
    try:
        t.start()
    except BaseException:
        _DNS_SLOTS.release()               # no thread: the place was never used
        raise
    t.join(max(0.0, timeout))
    if t.is_alive():
        raise RhythmError("timeout", f'DNS lookup timed out for "{host}"')
    err = box.get("error")
    if err is not None:
        if isinstance(err, socket.timeout):
            raise RhythmError("timeout", f'DNS lookup timed out for "{host}"') from err
        if isinstance(err, (OSError, UnicodeError, ValueError)):
            raise RhythmError("network", f'Could not resolve "{host}": {err}') from err
        raise err
    return box.get("infos") or []


def _validate_download_url(
    url: str,
    *,
    allow_loopback_for_test: bool,
    resolve_timeout: float = 10.0,
) -> tuple[str, str, int, str, str]:
    """Validates ``url`` for SSRF safety and resolves its host.

    Returns ``(scheme, host, port, pinned_ip, target_path)``.
    """
    text = _check_url_text(url)
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        has_userinfo = parts.username is not None or parts.password is not None
        host = (parts.hostname or "").lower()
    except ValueError as err:
        raise RhythmError("invalid_url", f"Malformed URL: {err}") from err
    if has_userinfo:
        raise RhythmError("invalid_url", "URLs with embedded credentials are not allowed")
    if not host:
        raise RhythmError("invalid_url", "URL must include a hostname")

    allowed_scheme = scheme == "https" or (allow_loopback_for_test and scheme == "http")
    if not allowed_scheme:
        raise RhythmError("invalid_url", f'Only HTTPS URLs are allowed (got "{parts.scheme}")')

    try:
        explicit_port = parts.port
    except ValueError as err:
        raise RhythmError("invalid_url", f"Invalid port in URL: {err}") from err
    if explicit_port == 0:
        raise RhythmError("invalid_url", "Port 0 is not allowed")
    port = explicit_port or (443 if scheme == "https" else 80)

    bare_host = host.rstrip(".")
    if not bare_host or "%" in bare_host:
        raise RhythmError("invalid_url", "URL must include a valid hostname")
    if not allow_loopback_for_test:
        if (bare_host == "localhost"
                or bare_host.endswith(".localhost")
                or bare_host.endswith(".local")
                or bare_host.endswith(".internal")):
            raise RhythmError("blocked_host", f'Local/private host "{host}" is not allowed')

    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        addrs.append(ipaddress.ip_address(bare_host))
    except ValueError:
        infos = _resolve_host(bare_host, port, resolve_timeout)
        seen: set[str] = set()
        for _fam, _type, _proto, _canon, sockaddr in infos:
            ip_str = str(sockaddr[0])
            if "%" in ip_str:
                ip_str = ip_str.split("%", 1)[0]
            if ip_str in seen:
                continue
            seen.add(ip_str)
            try:
                addrs.append(ipaddress.ip_address(ip_str))
            except ValueError as err:
                # an answer we cannot judge is refused, never skipped
                raise RhythmError("blocked_host", f'Unrecognised address for "{host}"') from err

    if not addrs:
        raise RhythmError("network", f'No addresses resolved for "{host}"')

    for ip in addrs:
        if allow_loopback_for_test and _is_loopback_ip(ip):
            continue
        if _is_blocked_ip(ip):
            raise RhythmError("blocked_host", f'Private, loopback, or link-local host "{host}" is blocked')

    if allow_loopback_for_test and scheme == "http" and not all(_is_loopback_ip(ip) for ip in addrs):
        raise RhythmError("invalid_url", "Plain HTTP is only allowed for loopback addresses in tests")

    target_path = parts.path or "/"
    if parts.query:
        target_path = f"{target_path}?{parts.query}"
    return scheme, bare_host, port, str(addrs[0]), target_path


class _DeadlineReader:
    """Reads an HTTP answer from ``sock`` under one overall deadline: before every ``recv`` the socket
    timeout is set to the time left, so a server that drips one byte at a time still ends at the
    deadline. Counts every byte received against ``raw_cap``."""

    def __init__(self, sock, remaining: Callable[[], float], raw_cap: int):
        self.sock = sock
        self.remaining = remaining
        self.raw_cap = raw_cap
        self.raw_total = 0
        self.buf = bytearray()
        self.eof = False

    def _fill(self) -> bool:
        if self.eof:
            return False
        self.sock.settimeout(self.remaining())     # raises RhythmError("timeout") when none left
        try:
            data = self.sock.recv(16384)
        except socket.timeout as err:
            raise RhythmError("timeout", "Download timed out") from err
        except (OSError, ssl.SSLError) as err:
            raise RhythmError("network", f"Read failed: {err}") from err
        if not data:
            self.eof = True
            return False
        self.raw_total += len(data)
        if self.raw_total > self.raw_cap:
            raise RhythmError("response_too_large", "Response is too large")
        self.buf += data
        return True

    def read_line(self, limit: int) -> bytes:
        """One line without its CRLF; a RhythmError when it is longer than ``limit`` or the answer ends."""
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                if i > limit:
                    raise RhythmError("response_too_large", "Response line is too long")
                line = bytes(self.buf[:i])
                del self.buf[:i + 1]
                return line[:-1] if line.endswith(b"\r") else line
            if len(self.buf) > limit:
                raise RhythmError("response_too_large", "Response line is too long")
            if not self._fill():
                raise RhythmError("network", "Connection closed mid-response")

    def read_upto(self, n: int) -> bytes:
        """Up to ``n`` bytes (fewer only at the end of the answer)."""
        while len(self.buf) < n and self._fill():
            pass
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def _read_head(reader: _DeadlineReader) -> tuple[int, dict[str, str]]:
    """Status code and headers (lower-case names, the last of a repeated name wins except that a
    second, different Content-Length is an error), all within ``MAX_RHYTHM_HEADER_BYTES``."""
    used = 0
    status_line = reader.read_line(MAX_RHYTHM_HEADER_BYTES)
    used += len(status_line) + 2
    m = re.fullmatch(rb"HTTP/1\.[01] (\d{3})(?: .*)?", status_line)
    if not m:
        raise RhythmError("http_error", "Malformed HTTP status line")
    headers: dict[str, str] = {}
    while True:
        line = reader.read_line(MAX_RHYTHM_HEADER_BYTES - used)
        used += len(line) + 2
        if used > MAX_RHYTHM_HEADER_BYTES:
            raise RhythmError("response_too_large", "Response headers are too large")
        if not line:
            break
        name, sep, value = line.partition(b":")
        if not sep or not name or name != name.strip():
            raise RhythmError("http_error", "Malformed HTTP header")
        key = name.decode("latin-1").lower()
        val = value.strip().decode("latin-1")
        if key == "content-length" and key in headers and headers[key] != val:
            raise RhythmError("http_error", "Conflicting Content-Length headers")
        if key == "transfer-encoding" and key in headers:
            raise RhythmError("http_error", "Repeated Transfer-Encoding header")
        if key == "content-encoding" and key in headers:
            raise RhythmError("http_error", "Repeated Content-Encoding header")
        headers[key] = val
    return int(m.group(1)), headers


def _read_body(reader: _DeadlineReader, headers: dict[str, str], max_bytes: int) -> bytes:
    te = headers.get("transfer-encoding", "").strip().lower()
    if te:
        if te != "chunked":
            raise RhythmError("http_error", f"Unsupported Transfer-Encoding {te!r}")
        out = bytearray()
        while True:
            size_line = reader.read_line(1024).split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", size_line):
                raise RhythmError("http_error", "Malformed chunk size")
            size = int(size_line, 16)
            if size == 0:
                used = 0
                while True:                      # trailers, bounded like headers
                    line = reader.read_line(MAX_RHYTHM_HEADER_BYTES - used)
                    used += len(line) + 2
                    if used > MAX_RHYTHM_HEADER_BYTES:
                        raise RhythmError("response_too_large", "Response trailers are too large")
                    if not line:
                        return bytes(out)
            if len(out) + size > max_bytes:
                raise RhythmError("response_too_large", f"Response exceeds {max_bytes} bytes")
            data = reader.read_upto(size)
            if len(data) < size:
                raise RhythmError("network", "Connection closed mid-chunk")
            out += data
            if reader.read_line(2):
                raise RhythmError("http_error", "Malformed chunk end")
    raw_len = headers.get("content-length")
    if raw_len is not None:
        if not re.fullmatch(r"\d{1,12}", raw_len):
            raise RhythmError("http_error", "Malformed Content-Length")
        length = int(raw_len)
        if length > max_bytes:
            raise RhythmError("response_too_large", f"Response exceeds {max_bytes} bytes")
        data = reader.read_upto(length)
        if len(data) < length:
            raise RhythmError("network", "Connection closed before the whole response arrived")
        return data
    data = reader.read_upto(max_bytes + 1)               # until the server closes
    if len(data) > max_bytes:
        raise RhythmError("response_too_large", f"Response exceeded {max_bytes} bytes")
    return data


def _decode_content_encoding(payload: bytes, headers: dict[str, str], max_bytes: int) -> bytes:
    """Bounded streaming gzip decompression: both the wire payload and the inflated bytes are
    capped at ``max_bytes`` (512 KiB by default). Unknown ``Content-Encoding`` values are rejected."""
    ce = headers.get("content-encoding", "").strip().lower()
    if ce in ("", "identity"):
        return payload
    if ce not in ("gzip", "x-gzip"):
        raise RhythmError("http_error", f"Unsupported Content-Encoding: {ce!r}")
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    chunk_size = 16 * 1024
    try:
        for i in range(0, len(payload), chunk_size):
            part = payload[i:i + chunk_size]
            budget = max_bytes - len(out)
            piece = dec.decompress(part, budget + 1)
            out += piece
            if len(out) > max_bytes or dec.unconsumed_tail:
                raise RhythmError("response_too_large", f"Decompressed response exceeds {max_bytes} bytes")
        tail = dec.flush(max_bytes - len(out) + 1)
        out += tail
        if len(out) > max_bytes:
            raise RhythmError("response_too_large", f"Decompressed response exceeds {max_bytes} bytes")
        if not dec.eof:
            raise RhythmError("invalid_payload", "Truncated gzip response")
        if dec.unused_data:
            raise RhythmError("invalid_payload", "Unexpected trailing data in gzip response")
    except zlib.error as err:
        raise RhythmError("invalid_payload", f"Corrupt gzip response: {err}") from err
    return bytes(out)


def _open_pinned(scheme: str, host: str, port: int, pinned_ip: str, remaining: Callable[[], float],
                 ssl_context: ssl.SSLContext | None, watchdog: "_DeadlineWatchdog | None" = None):
    """A socket to the already-checked ``pinned_ip`` (never a new DNS lookup); for HTTPS the TLS
    handshake runs with the hostname for SNI and the certificate check. The socket is handed to
    ``watchdog`` at once: a socket timeout alone does not bound a TLS handshake or record that a
    server drips byte by byte (CPython restarts it per byte), the watchdog's shutdown does."""
    try:
        raw = socket.create_connection((pinned_ip, port), timeout=remaining())
    except socket.timeout as err:
        raise RhythmError("timeout", "Connection timed out") from err
    except OSError as err:
        raise RhythmError("network", f"Connection failed: {err}") from err
    if watchdog is not None:
        watchdog.watch(raw)
    if scheme != "https":
        return raw
    sock = None
    try:
        ctx = ssl_context or ssl.create_default_context()
        sock = ctx.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
        if watchdog is not None:
            watchdog.watch(sock)             # wrap_socket took over the descriptor
        sock.settimeout(remaining())
        sock.do_handshake()
        return sock
    except BaseException as err:
        for s_ in (sock, raw):               # a failed handshake must not leak the TCP socket
            if s_ is not None:
                if watchdog is not None:
                    watchdog.unwatch(s_)
                try:
                    s_.close()
                except OSError:
                    pass
        if isinstance(err, RhythmError):
            raise
        if isinstance(err, socket.timeout):
            raise RhythmError("timeout", "TLS handshake timed out") from err
        if isinstance(err, (OSError, ssl.SSLError, ValueError)):
            raise RhythmError("network", f"TLS handshake failed: {err}") from err
        raise


class _DeadlineWatchdog:
    """Ends a download at its deadline whatever call is blocking: a timer shuts the watched socket
    down (``SHUT_RDWR`` on the descriptor, which wakes a blocking ``recv``/``send``/TLS handshake at
    once); the fetch then reports ``timeout``. The socket is closed by the fetch, never here (closing
    a descriptor another thread still uses could hit a reused number)."""

    def __init__(self, seconds: float):
        import threading
        self._lock = threading.Lock()
        self._sock = None
        self.fired = False
        self._timer = threading.Timer(max(0.0, float(seconds)), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, sock) -> None:
        with self._lock:
            self._sock = sock
            if self.fired:
                self._kill(sock)

    def unwatch(self, sock) -> None:
        """Called right before ``sock`` is closed: from here on the timer never touches its number,
        which the system may hand to another socket after the close."""
        with self._lock:
            if self._sock is sock:
                self._sock = None

    def _fire(self) -> None:
        # shutdown inside the lock (it never blocks): a close waits in unwatch() until it is done
        with self._lock:
            self.fired = True
            if self._sock is not None:
                self._kill(self._sock)

    @staticmethod
    def _kill(sock) -> None:
        try:
            # the plain socket method: SSLSocket.shutdown would also drop its SSL object
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except (OSError, ValueError, TypeError):
            pass

    def cancel(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._sock = None


def _host_header(host: str, port: int, scheme: str) -> str:
    h = f"[{host}]" if ":" in host else host
    default = 443 if scheme == "https" else 80
    return h if port == default else f"{h}:{port}"


def fetch_rhythm_presets_from_url(
    url: str,
    *,
    allow_loopback_for_test: bool = False,
    max_bytes: int = MAX_RHYTHM_DOWNLOAD_BYTES,
    timeout: float = 15.0,
    max_redirects: int = 3,
    ssl_context: ssl.SSLContext | None = None,
) -> list[RhythmPreset]:
    """Safely downloads and parses a rhythm preset or pack JSON from ``url``.

    Enforces:
    - HTTPS only (rejects ``http://``, ``file://``, and embedded URL userinfo); at most
      ``MAX_RHYTHM_URL_CHARS`` printable ASCII characters, on the initial URL and every redirect.
    - DNS/IP validation rejecting every non-global address (private, loopback, link-local, reserved,
      unspecified, multicast, documentation, NAT64/6to4/Teredo) on the initial URL AND every
      redirect, with a connection pinned to the checked IP (no DNS rebinding); TLS keeps SNI and
      the system certificate check.
    - One overall ``timeout`` (default 15 s) for DNS, connect, handshake, request, status line,
      headers and body — a server dripping bytes cannot stretch it — and at most
      ``max_redirects`` (default 3) validated hops.
    - Headers (and chunked trailers) capped at ``MAX_RHYTHM_HEADER_BYTES``; the body capped at
      ``max_bytes`` (default 512 KiB), aborting at once without draining.
    - Full schema validation via :func:`parse_rhythm_import_json`.
    """
    if not _is_int(max_bytes) or max_bytes <= 0 or max_bytes > MAX_RHYTHM_DOWNLOAD_BYTES:
        raise ValueError(f"max_bytes must be in 1..{MAX_RHYTHM_DOWNLOAD_BYTES}, got {max_bytes!r}")

    deadline = time.monotonic() + float(timeout)

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise RhythmError("timeout", f"Download timed out after {timeout:.0f}s")
        return left

    current_url = _check_url_text(url)
    watchdog = _DeadlineWatchdog(float(timeout))
    try:
        presets = _fetch_hops(current_url, allow_loopback_for_test=allow_loopback_for_test,
                              max_bytes=max_bytes, max_redirects=max_redirects, ssl_context=ssl_context,
                              remaining=remaining, watchdog=watchdog)
    except (RhythmError, OSError, ssl.SSLError, ValueError) as err:
        # once the watchdog shut the socket down, whatever came of it (an early end of the answer,
        # a cut JSON) is the deadline's doing
        if watchdog.fired:
            raise RhythmError("timeout", f"Download timed out after {timeout:.0f}s") from err
        raise
    finally:
        watchdog.cancel()
    if watchdog.fired:                       # an answer cut at the deadline is never used
        raise RhythmError("timeout", f"Download timed out after {timeout:.0f}s")
    return presets


def _fetch_hops(current_url: str, *, allow_loopback_for_test: bool, max_bytes: int, max_redirects: int,
                ssl_context, remaining: Callable[[], float], watchdog: _DeadlineWatchdog) -> list:
    for hop in range(max_redirects + 1):
        scheme, host, port, pinned_ip, target_path = _validate_download_url(
            current_url,
            allow_loopback_for_test=allow_loopback_for_test,
            resolve_timeout=remaining(),
        )
        request = (
            f"GET {target_path} HTTP/1.1\r\n"
            f"Host: {_host_header(host, port, scheme)}\r\n"
            "Accept: application/json\r\n"
            "Accept-Encoding: gzip, identity\r\n"
            "User-Agent: OmarchyChords/1.4\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")                       # the URL text was checked to be printable ASCII
        sock = _open_pinned(scheme, host, port, pinned_ip, remaining, ssl_context, watchdog)
        try:
            try:
                sock.settimeout(remaining())
                sock.sendall(request)
            except socket.timeout as err:
                raise RhythmError("timeout", "Request timed out") from err
            except (OSError, ssl.SSLError) as err:
                raise RhythmError("network", f"Connection failed: {err}") from err

            reader = _DeadlineReader(sock, remaining,
                                     raw_cap=2 * MAX_RHYTHM_HEADER_BYTES + max_bytes + 64 * 1024)
            status, headers = _read_head(reader)

            if status in (301, 302, 303, 307, 308):
                location = headers.get("location", "").strip()
                if not location:
                    raise RhythmError("http_error", "Redirect missing Location header")
                if hop == max_redirects:
                    raise RhythmError("too_many_redirects", f"Exceeded maximum redirects ({max_redirects})")
                _check_url_text(location)
                try:
                    current_url = _check_url_text(urljoin(current_url, location))
                except ValueError as err:
                    raise RhythmError("invalid_url", f"Malformed redirect: {err}") from err
                continue

            if status != 200:
                raise RhythmError("http_error", f"Server returned HTTP {status}")

            raw_bytes = _read_body(reader, headers, max_bytes)
            payload_bytes = _decode_content_encoding(raw_bytes, headers, max_bytes)
            try:
                text = payload_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError as err:
                raise RhythmError("invalid_payload", "Downloaded rhythm payload is not valid UTF-8") from err

            try:
                return parse_rhythm_import_json(
                    text,
                    default_source=RhythmSource.WEB,
                    source_url=current_url if scheme == "https" else None,
                )
            except ValueError as err:
                raise RhythmError("invalid_payload", f"Invalid rhythm JSON: {err}") from err
        finally:
            watchdog.unwatch(sock)
            try:
                sock.close()
            except OSError:
                pass

    raise RhythmError("too_many_redirects", f"Exceeded maximum redirects ({max_redirects})")
