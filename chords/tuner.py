"""Instrument tuner definitions, tuning presets, pitch math, chromatic matching, and string matching
for Guitar, Violin, Bass, and Ukulele (1:1 port of packages/maprisma_chords_core/lib/src/tuner.dart).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

from chords.theory import Note, NoteNaming

__all__ = [
    "MIN_TUNER_A4_HZ",
    "MAX_TUNER_A4_HZ",
    "DEFAULT_TUNER_A4_HZ",
    "IN_TUNE_TOLERANCE_CENTS",
    "TunerInstrument",
    "TunerDirection",
    "TunerString",
    "TuningPreset",
    "TUNER_PRESETS",
    "presets_for_instrument",
    "default_preset_for",
    "preset_by_id",
    "midi_to_hz",
    "hz_to_midi_float",
    "cents_between",
    "format_midi_note",
    "TunerMatch",
    "match_preset_string",
    "match_chromatic",
]

MIN_TUNER_A4_HZ: float = 430.0
MAX_TUNER_A4_HZ: float = 450.0
DEFAULT_TUNER_A4_HZ: float = 440.0
IN_TUNE_TOLERANCE_CENTS: float = 4.0


class TunerInstrument(enum.Enum):
    guitar = "guitar"
    violin = "violin"
    bass = "bass"
    ukulele = "ukulele"

    @property
    def id(self) -> str:
        return self.value

    @classmethod
    def parse(cls, raw: object) -> "TunerInstrument":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            for v in cls:
                if v.value == raw:
                    return v
        return cls.guitar


class TunerDirection(enum.Enum):
    flat = "flat"
    in_tune = "in_tune"
    sharp = "sharp"


@dataclass(frozen=True)
class TunerString:
    index: int
    string_number: int
    midi: int
    prefer_flat: bool = False

    @property
    def pitch_class(self) -> int:
        return self.midi % 12

    @property
    def octave(self) -> int:
        return (self.midi // 12) - 1

    def hz(self, a4_hz: float = DEFAULT_TUNER_A4_HZ) -> float:
        return midi_to_hz(self.midi, a4_hz=a4_hz)

    def note_name(self, naming: NoteNaming = NoteNaming.standard) -> str:
        return Note(self.pitch_class, prefer_flat=self.prefer_flat).spell(
            prefer_flat=self.prefer_flat, naming=naming
        )

    def label(self, naming: NoteNaming = NoteNaming.standard) -> str:
        return f"{self.note_name(naming=naming)}{self.octave}"


@dataclass(frozen=True)
class TuningPreset:
    id: str
    instrument: TunerInstrument
    name: str
    strings: tuple[TunerString, ...]
    prefer_flat: bool = False

    @classmethod
    def make(
        cls,
        id: str,
        instrument: TunerInstrument,
        name: str,
        midi_notes: tuple[int, ...],
        *,
        prefer_flat: bool = False,
    ) -> "TuningPreset":
        n = len(midi_notes)
        strings = tuple(
            TunerString(index=i, string_number=n - i, midi=m, prefer_flat=prefer_flat)
            for i, m in enumerate(midi_notes)
        )
        return cls(id=id, instrument=instrument, name=name, strings=strings, prefer_flat=prefer_flat)

    def summary(self, naming: NoteNaming = NoteNaming.standard) -> str:
        return " ".join(s.note_name(naming=naming) for s in self.strings)


TUNER_PRESETS: tuple[TuningPreset, ...] = (
    # Guitar (6-string)
    TuningPreset.make("guitar_standard", TunerInstrument.guitar, "Standard", (40, 45, 50, 55, 59, 64)),
    TuningPreset.make("guitar_drop_d", TunerInstrument.guitar, "Drop D", (38, 45, 50, 55, 59, 64)),
    TuningPreset.make(
        "guitar_eb", TunerInstrument.guitar, "Half-step down (Eb)", (39, 44, 49, 54, 58, 63), prefer_flat=True
    ),
    TuningPreset.make("guitar_open_g", TunerInstrument.guitar, "Open G", (38, 43, 50, 55, 59, 62)),
    TuningPreset.make("guitar_dadgad", TunerInstrument.guitar, "DADGAD", (38, 45, 50, 55, 57, 62)),
    # Violin (4-string)
    TuningPreset.make("violin_standard", TunerInstrument.violin, "Standard", (55, 62, 69, 76)),
    TuningPreset.make("violin_cross_a", TunerInstrument.violin, "Cross A (AEAE)", (57, 64, 69, 76)),
    TuningPreset.make("violin_gdad", TunerInstrument.violin, "GDAD", (55, 62, 69, 74)),
    # Bass (4-string & 5-string)
    TuningPreset.make("bass_standard_4", TunerInstrument.bass, "Standard (4-string)", (28, 33, 38, 43)),
    TuningPreset.make("bass_drop_d_4", TunerInstrument.bass, "Drop D (4-string)", (26, 33, 38, 43)),
    TuningPreset.make(
        "bass_eb_4", TunerInstrument.bass, "Half-step down (4-string)", (27, 32, 37, 42), prefer_flat=True
    ),
    TuningPreset.make("bass_standard_5", TunerInstrument.bass, "Standard (5-string)", (23, 28, 33, 38, 43)),
    # Ukulele (4-string: re-entrant High-G + Low-G)
    TuningPreset.make("ukulele_standard", TunerInstrument.ukulele, "Standard (GCEA)", (67, 60, 64, 69)),
    TuningPreset.make("ukulele_low_g", TunerInstrument.ukulele, "Low-G", (55, 60, 64, 69)),
)


def presets_for_instrument(instrument: TunerInstrument) -> list[TuningPreset]:
    return [p for p in TUNER_PRESETS if p.instrument == instrument]


def default_preset_for(instrument: TunerInstrument) -> TuningPreset:
    for p in TUNER_PRESETS:
        if p.instrument == instrument:
            return p
    return TUNER_PRESETS[0]


def preset_by_id(preset_id: str | None, *, fallback_instrument: TunerInstrument = TunerInstrument.guitar) -> TuningPreset:
    if isinstance(preset_id, str):
        for p in TUNER_PRESETS:
            if p.id == preset_id:
                return p
    return default_preset_for(fallback_instrument)


def midi_to_hz(midi: int, *, a4_hz: float = DEFAULT_TUNER_A4_HZ) -> float:
    return a4_hz * (2.0 ** ((midi - 69) / 12.0))


def hz_to_midi_float(hz: float, *, a4_hz: float = DEFAULT_TUNER_A4_HZ) -> float:
    if not (isinstance(hz, (int, float)) and not isinstance(hz, bool) and math.isfinite(hz) and hz > 0):
        raise ValueError("hz must be finite and positive")
    if not (isinstance(a4_hz, (int, float)) and not isinstance(a4_hz, bool) and math.isfinite(a4_hz) and a4_hz > 0):
        raise ValueError("a4_hz must be finite and positive")
    return 69.0 + 12.0 * math.log2(hz / a4_hz)


def cents_between(hz: float, target_hz: float) -> float:
    if not (math.isfinite(hz) and hz > 0 and math.isfinite(target_hz) and target_hz > 0):
        return 0.0
    return 1200.0 * math.log2(hz / target_hz)


def format_midi_note(
    midi: int,
    *,
    naming: NoteNaming = NoteNaming.standard,
    prefer_flat: bool = False,
) -> str:
    pc = midi % 12
    octv = (midi // 12) - 1
    name = Note(pc, prefer_flat=prefer_flat).spell(prefer_flat=prefer_flat, naming=naming)
    return f"{name}{octv}"


@dataclass(frozen=True)
class TunerMatch:
    string: TunerString
    hz: float
    target_hz: float
    cents: float
    gauge_cents: float
    detected_midi: int
    direction: TunerDirection

    @property
    def in_tune(self) -> bool:
        return self.direction == TunerDirection.in_tune


def match_preset_string(
    *,
    hz: float,
    preset: TuningPreset,
    a4_hz: float = DEFAULT_TUNER_A4_HZ,
    locked_index: int | None = None,
) -> TunerMatch | None:
    if (
        not isinstance(hz, (int, float))
        or isinstance(hz, bool)
        or not math.isfinite(hz)
        or hz <= 0
        or not math.isfinite(a4_hz)
        or a4_hz <= 0
        or not preset.strings
    ):
        return None
    if locked_index is not None and 0 <= locked_index < len(preset.strings):
        target = preset.strings[locked_index]
    else:
        target = min(preset.strings, key=lambda s: abs(cents_between(hz, s.hz(a4_hz=a4_hz))))
    target_hz = target.hz(a4_hz=a4_hz)
    cents = cents_between(hz, target_hz)
    gauge_cents = max(-50.0, min(50.0, cents))
    detected_midi = round(hz_to_midi_float(hz, a4_hz=a4_hz))
    if abs(cents) <= IN_TUNE_TOLERANCE_CENTS:
        direction = TunerDirection.in_tune
    elif cents < 0:
        direction = TunerDirection.flat
    else:
        direction = TunerDirection.sharp
    return TunerMatch(
        string=target,
        hz=float(hz),
        target_hz=target_hz,
        cents=cents,
        gauge_cents=gauge_cents,
        detected_midi=detected_midi,
        direction=direction,
    )


def match_chromatic(
    *,
    hz: float,
    a4_hz: float = DEFAULT_TUNER_A4_HZ,
    prefer_flat: bool = False,
) -> TunerMatch | None:
    """Chromatic pitch match against the nearest equal-temperament semitone across the full range."""
    if (
        not isinstance(hz, (int, float))
        or isinstance(hz, bool)
        or not math.isfinite(hz)
        or not 1.0 <= hz <= 100000.0
        or not math.isfinite(a4_hz)
        or not 1.0 <= a4_hz <= 100000.0
    ):
        return None
    detected_midi = round(hz_to_midi_float(hz, a4_hz=a4_hz))
    target_hz = midi_to_hz(detected_midi, a4_hz=a4_hz)
    cents = cents_between(hz, target_hz)
    gauge_cents = max(-50.0, min(50.0, cents))
    if abs(cents) <= IN_TUNE_TOLERANCE_CENTS:
        direction = TunerDirection.in_tune
    elif cents < 0:
        direction = TunerDirection.flat
    else:
        direction = TunerDirection.sharp
    synthetic = TunerString(index=-1, string_number=0, midi=detected_midi, prefer_flat=prefer_flat)
    return TunerMatch(
        string=synthetic,
        hz=float(hz),
        target_hz=target_hz,
        cents=cents,
        gauge_cents=gauge_cents,
        detected_midi=detected_midi,
        direction=direction,
    )
