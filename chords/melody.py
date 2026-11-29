"""Detected lead melody / solo notes and sections from the audio engine, with strict JSON parsing,
bounded counts and lossless JSON round-trip (port of melody.dart).

Dart's FormatException / ArgumentError / RangeError are ``ValueError`` here.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

__all__ = ["max_melody_notes", "max_melody_sections", "MelodySectionKind", "MelodyNote", "MelodySection",
           "note_capture_levels", "Melody"]

#: Maximum number of melody notes accepted from the engine or `analysis.json`.
max_melody_notes = 20000
#: Maximum number of melody sections accepted from the engine or `analysis.json`.
max_melody_sections = 4096
#: Valid note-capture sensitivity / density levels accepted by the engine.
note_capture_levels = frozenset({"standard", "high", "max"})


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _finite(v: float) -> bool:
    return math.isfinite(v)


class MelodySectionKind(enum.Enum):
    solo = "solo"
    rhythm = "rhythm"
    speech = "speech"  # talking for at least a second; never shown as notes

    @classmethod
    def parse(cls, value: str) -> "MelodySectionKind":
        for k in cls:
            if k.value == value:
                return k
        raise ValueError(f'Invalid melody section kind: "{value}"')


@dataclass(frozen=True)
class MelodyNote:
    """One detected lead note (`[start, end)` seconds, MIDI 0..127, cents -100..100)."""
    start: float
    end: float
    midi: int
    cents: float = 0.0
    velocity: float = 1.0
    confidence: float = 1.0
    instrument: str | None = None

    def __post_init__(self):
        for name in ("start", "end", "cents", "velocity", "confidence"):
            object.__setattr__(self, name, float(getattr(self, name)))
        s, e = self.start, self.end
        if not _finite(s) or s < 0:
            raise ValueError(f"start must be finite and >= 0: {s}")
        if not _finite(e) or e < s:
            raise ValueError(f"end must be finite and >= start: {e}")
        if not _is_int(self.midi) or self.midi < 0 or self.midi > 127:
            raise ValueError(f"midi must be in 0..127: {self.midi}")
        if not _finite(self.cents) or self.cents < -100.0 or self.cents > 100.0:
            raise ValueError(f"cents must be finite and in -100..100: {self.cents}")
        if not _finite(self.velocity) or self.velocity < 0.0 or self.velocity > 1.0:
            raise ValueError(f"velocity must be finite and in 0..1: {self.velocity}")
        if not _finite(self.confidence) or self.confidence < 0.0 or self.confidence > 1.0:
            raise ValueError(f"confidence must be finite and in 0..1: {self.confidence}")

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def exact_midi(self) -> float:
        return self.midi + self.cents / 100.0

    @property
    def pitch_class(self) -> int:
        return self.midi % 12

    def copy_with(self, start=None, end=None, midi=None, cents=None, velocity=None, confidence=None,
                  instrument=None) -> "MelodyNote":
        return MelodyNote(
            start=self.start if start is None else start,
            end=self.end if end is None else end,
            midi=self.midi if midi is None else midi,
            cents=self.cents if cents is None else cents,
            velocity=self.velocity if velocity is None else velocity,
            confidence=self.confidence if confidence is None else confidence,
            instrument=self.instrument if instrument is None else instrument,
        )

    def transpose(self, semitones: int) -> "MelodyNote":
        """A copy shifted by `semitones` (ValueError when outside 0..127)."""
        if semitones == 0:
            return self
        return self.copy_with(midi=self.midi + semitones)

    def to_json(self) -> dict:
        out = {"start": self.start, "end": self.end, "midi": self.midi, "cents": self.cents,
               "velocity": self.velocity, "confidence": self.confidence}
        if self.instrument is not None:
            out["instrument"] = self.instrument
        return out

    @classmethod
    def from_json(cls, json: dict) -> "MelodyNote":
        raw_start = json.get("start")
        raw_end = json.get("end")
        raw_midi = json.get("midi")
        raw_cents = json.get("cents")
        raw_vel = json.get("velocity")
        raw_conf = json.get("confidence")
        raw_inst = json.get("instrument")
        if not _is_num(raw_start) or not _is_num(raw_end) or not _is_int(raw_midi):
            raise ValueError(f"Invalid MelodyNote JSON: {json}")
        if raw_cents is not None and not _is_num(raw_cents):
            raise ValueError(f"Invalid MelodyNote cents: {json}")
        if raw_vel is not None and not _is_num(raw_vel):
            raise ValueError(f"Invalid MelodyNote velocity: {json}")
        if raw_conf is not None and not _is_num(raw_conf):
            raise ValueError(f"Invalid MelodyNote confidence: {json}")
        inst = raw_inst.lower() if isinstance(raw_inst, str) and raw_inst else None
        try:
            return MelodyNote(start=float(raw_start), end=float(raw_end), midi=raw_midi,
                              cents=float(raw_cents) if raw_cents is not None else 0.0,
                              velocity=float(raw_vel) if raw_vel is not None else 1.0,
                              confidence=float(raw_conf) if raw_conf is not None else 1.0,
                              instrument=inst)
        except (ValueError, OverflowError) as error:
            raise ValueError(f"MelodyNote values out of range: {json}") from error

    def __str__(self) -> str:
        inst = "" if self.instrument is None else f", inst: {self.instrument}"
        return (f"MelodyNote({self.start}..{self.end}, midi: {self.midi}, cents: {self.cents}, "
                f"vel: {self.velocity}, conf: {self.confidence}{inst})")


@dataclass(frozen=True)
class MelodySection:
    """One detected melody section (`solo`, `rhythm` or `speech`) over `[start, end)` seconds."""
    start: float
    end: float
    kind: MelodySectionKind
    instrument: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "start", float(self.start))
        object.__setattr__(self, "end", float(self.end))
        if not _finite(self.start) or self.start < 0:
            raise ValueError(f"start must be finite and >= 0: {self.start}")
        if not _finite(self.end) or self.end < self.start:
            raise ValueError(f"end must be finite and >= start: {self.end}")
        if not isinstance(self.kind, MelodySectionKind):
            raise ValueError(f"Invalid melody section kind: {self.kind}")

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def is_solo(self) -> bool:
        return self.kind == MelodySectionKind.solo

    def contains_time(self, time_seconds: float) -> bool:
        return self.start <= time_seconds < self.end

    def to_json(self) -> dict:
        out = {"start": self.start, "end": self.end, "kind": self.kind.value}
        if self.instrument is not None:
            out["instrument"] = self.instrument
        return out

    @classmethod
    def from_json(cls, json: dict) -> "MelodySection":
        raw_start = json.get("start")
        raw_end = json.get("end")
        raw_kind = json.get("kind")
        raw_inst = json.get("instrument")
        if not _is_num(raw_start) or not _is_num(raw_end) or not isinstance(raw_kind, str):
            raise ValueError(f"Invalid MelodySection JSON: {json}")
        start, end = float(raw_start), float(raw_end)
        if not _finite(start) or start < 0 or not _finite(end) or end < start:
            raise ValueError(f"Invalid MelodySection range: {json}")
        kind = MelodySectionKind.parse(raw_kind)
        inst = raw_inst.lower() if isinstance(raw_inst, str) and raw_inst else None
        return MelodySection(start=start, end=end, kind=kind, instrument=inst)

    def __str__(self) -> str:
        inst = "" if self.instrument is None else f", {self.instrument}"
        return f"MelodySection({self.start}..{self.end}, {self.kind.value}{inst})"


@dataclass(frozen=True)
class Melody:
    """Detected melody / solo transcription attached to an analysis result."""
    notes: tuple = ()
    sections: tuple = ()
    instruments: tuple = ()
    version: int = 0
    capture: str | None = None

    def __post_init__(self):
        notes = tuple(self.notes)
        sections = tuple(self.sections)
        if len(notes) > max_melody_notes:
            raise ValueError(f"notes.length {len(notes)} not in 0..{max_melody_notes}")
        if len(sections) > max_melody_sections:
            raise ValueError(f"sections.length {len(sections)} not in 0..{max_melody_sections}")
        object.__setattr__(self, "notes", notes)
        object.__setattr__(self, "sections", sections)
        object.__setattr__(self, "instruments", tuple(self.instruments))
        cap = self.capture
        object.__setattr__(self, "capture",
                           cap.lower() if isinstance(cap, str) and cap.lower() in note_capture_levels else None)

    @property
    def is_empty(self) -> bool:
        return not self.notes and not self.sections

    @property
    def is_not_empty(self) -> bool:
        return not self.is_empty

    @property
    def solo_sections(self) -> list:
        return [s for s in self.sections if s.is_solo]

    @property
    def has_solo(self) -> bool:
        return any(s.is_solo for s in self.sections)

    def notes_in(self, section: MelodySection) -> list:
        return [n for n in self.notes if section.contains_time(n.start)]

    def notes_for_instrument(self, instrument: str | None) -> list:
        """Notes of `instrument` (None or 'all' = all; untagged notes count as 'guitar')."""
        if instrument is None or instrument == "all":
            return list(self.notes)
        return [n for n in self.notes
                if n.instrument == instrument or (n.instrument is None and instrument == "guitar")]

    def to_json(self) -> dict:
        out: dict = {"notes": [n.to_json() for n in self.notes],
                     "sections": [s.to_json() for s in self.sections]}
        if self.instruments:
            out["instruments"] = list(self.instruments)
        if self.version > 0:
            out["version"] = self.version
        if self.capture is not None:
            out["capture"] = self.capture
        return out

    @classmethod
    def from_json(cls, json: dict) -> "Melody":
        raw_notes = json.get("notes")
        raw_sections = json.get("sections")
        raw_instruments = json.get("instruments")
        if not isinstance(raw_notes, list):
            raise ValueError(f"Expected list for melody.notes: {raw_notes}")
        if not isinstance(raw_sections, list):
            raise ValueError(f"Expected list for melody.sections: {raw_sections}")
        if len(raw_notes) > max_melody_notes:
            raise ValueError(f"Too many melody notes: {len(raw_notes)} (max {max_melody_notes})")
        if len(raw_sections) > max_melody_sections:
            raise ValueError(f"Too many melody sections: {len(raw_sections)} (max {max_melody_sections})")
        notes = []
        for item in raw_notes:
            if not isinstance(item, dict):
                raise ValueError(f"Invalid MelodyNote entry: {item}")
            notes.append(MelodyNote.from_json(item))
        sections = []
        for item in raw_sections:
            if not isinstance(item, dict):
                raise ValueError(f"Invalid MelodySection entry: {item}")
            sections.append(MelodySection.from_json(item))
        instruments: list[str] = []
        if isinstance(raw_instruments, list):
            for item in raw_instruments:
                if isinstance(item, str) and item and item.lower() not in instruments:
                    instruments.append(item.lower())
        raw_ver = json.get("version")
        ver = raw_ver if _is_int(raw_ver) and raw_ver >= 0 else 0
        raw_cap = json.get("capture")
        cap = raw_cap.lower() if isinstance(raw_cap, str) and raw_cap.lower() in note_capture_levels else None
        return Melody(notes=notes, sections=sections, instruments=instruments, version=ver, capture=cap)

    def __str__(self) -> str:
        inst = "" if not self.instruments else f", instruments: {list(self.instruments)}"
        return f"Melody(notes: {len(self.notes)}, sections: {len(self.sections)}{inst})"


#: Empty melody with no notes or sections.
Melody.empty = Melody()
