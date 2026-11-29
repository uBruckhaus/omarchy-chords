"""Band & per-instrument separation results from the audio engine: bass notes, drum hits, active
instruments, 4-string bass tab and violin string mapping (port of band.dart).

Dart's FormatException / ArgumentError / RangeError are ``ValueError`` here.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

__all__ = ["max_bass_notes", "max_drum_hits", "standard_bass_tuning", "BassNote", "BassTabNote", "map_bass_tab",
           "standard_violin_tuning", "ViolinNote", "map_violin_notes", "DrumKind", "DrumHit", "BandAnalysis"]

#: Maximum number of bass notes accepted from the engine or `analysis.json`.
max_bass_notes = 20000
#: Maximum number of drum hits accepted from the engine or `analysis.json`.
max_drum_hits = 40000
#: Standard 4-string bass open strings: E1 (28), A1 (33), D2 (38), G2 (43).
standard_bass_tuning = (28, 33, 38, 43)
#: Standard violin open strings: G3 (55), D4 (62), A4 (69), E5 (76).
standard_violin_tuning = (55, 62, 69, 76)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _in01(v: float) -> bool:
    return math.isfinite(v) and 0.0 <= v <= 1.0


@dataclass(frozen=True)
class BassNote:
    """One detected bass note (`[start, end)` seconds, MIDI)."""
    start: float
    end: float
    midi: int
    velocity: float = 1.0
    confidence: float = 1.0

    def __post_init__(self):
        for name in ("start", "end", "velocity", "confidence"):
            object.__setattr__(self, name, float(getattr(self, name)))
        if not math.isfinite(self.start) or self.start < 0:
            raise ValueError(f"start must be finite and >= 0: {self.start}")
        if not math.isfinite(self.end) or self.end < self.start:
            raise ValueError(f"end must be finite and >= start: {self.end}")
        if not _is_int(self.midi) or self.midi < 0 or self.midi > 127:
            raise ValueError(f"midi must be in 0..127: {self.midi}")
        if not _in01(self.velocity):
            raise ValueError(f"velocity must be finite and in 0..1: {self.velocity}")
        if not _in01(self.confidence):
            raise ValueError(f"confidence must be finite and in 0..1: {self.confidence}")

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_json(self) -> dict:
        return {"start": self.start, "end": self.end, "midi": self.midi, "velocity": self.velocity,
                "confidence": self.confidence}

    @classmethod
    def from_json(cls, json: dict) -> "BassNote":
        raw_start, raw_end, raw_midi = json.get("start"), json.get("end"), json.get("midi")
        raw_vel, raw_conf = json.get("velocity"), json.get("confidence")
        if not _is_num(raw_start) or not _is_num(raw_end) or not _is_int(raw_midi):
            raise ValueError(f"Invalid BassNote JSON: {json}")
        try:
            return BassNote(start=float(raw_start), end=float(raw_end), midi=raw_midi,
                            velocity=float(raw_vel) if _is_num(raw_vel) else 1.0,
                            confidence=float(raw_conf) if _is_num(raw_conf) else 1.0)
        except (ValueError, OverflowError) as error:
            raise ValueError(f"BassNote values out of range: {json}") from error


@dataclass(frozen=True)
class BassTabNote:
    """One bass note on a 4-string bass (`string` 0..3: E, A, D, G; `fret` 0..20)."""
    start: float
    end: float
    string: int
    fret: int
    midi: int
    velocity: float


def _attr(n, name):
    return n[name] if isinstance(n, dict) else getattr(n, name)


def map_bass_tab(notes, transpose: int = 0, max_fret: int = 15) -> list[BassTabNote]:
    """Maps bass notes onto a 4-string bass, preferring low frets and small fret jumps."""
    out: list[BassTabNote] = []
    last_fret = None
    last_string = None
    for n in notes:
        target = n.midi + transpose
        best_str = best_fret = None
        best_cost = math.inf
        for s in range(4):
            f = target - standard_bass_tuning[s]
            if f < 0 or f > max_fret:
                continue
            cost = 0.0 if f == 0 else (0.5 + f * 0.25)
            if last_fret is not None and last_string is not None:
                cost += abs(f - last_fret) * 0.45 + abs(s - last_string) * 0.2
            if cost < best_cost:
                best_cost = cost
                best_str = s
                best_fret = f
        if best_str is not None and best_fret is not None:
            out.append(BassTabNote(start=n.start, end=n.end, string=best_str, fret=best_fret, midi=target,
                                   velocity=n.velocity))
            last_fret = best_fret
            last_string = best_str
    return out


@dataclass(frozen=True)
class ViolinNote:
    """One violin note on a 4-string violin (`string` 0..3: G, D, A, E)."""
    start: float
    end: float
    string: int
    semitones: int  # above the open string (0 = open)
    midi: int
    velocity: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def position(self) -> int:
        """Approximate hand position (0 = open, 1st, 3rd, 5th, 7th)."""
        if self.semitones == 0:
            return 0
        if self.semitones <= 7:
            return 1
        if self.semitones <= 11:
            return 3
        if self.semitones <= 15:
            return 5
        return 7


def map_violin_notes(notes, transpose: int = 0) -> list[ViolinNote]:
    """Maps melodic notes (objects or dicts with start/end/midi/velocity) onto a violin,
    preferring first position and smooth string continuity."""
    out: list[ViolinNote] = []
    last_semi = None
    last_string = None
    for n in notes:
        target = _attr(n, "midi") + transpose
        best_str = best_semi = None
        best_cost = math.inf
        for s in range(4):
            semi = target - standard_violin_tuning[s]
            if semi < 0 or semi > 24:
                continue
            cost = 0.0 if semi == 0 else (0.5 + semi * 0.15 if semi <= 7 else 2.5 + (semi - 7) * 0.45)
            if last_semi is not None and last_string is not None:
                cost += abs(semi - last_semi) * 0.28 + abs(s - last_string) * 0.25
            if cost < best_cost:
                best_cost = cost
                best_str = s
                best_semi = semi
        if best_str is not None and best_semi is not None:
            out.append(ViolinNote(start=_attr(n, "start"), end=_attr(n, "end"), string=best_str, semitones=best_semi,
                                  midi=target, velocity=_attr(n, "velocity")))
            last_semi = best_semi
            last_string = best_str
    return out


class DrumKind(enum.Enum):
    kick = "kick"
    snare = "snare"
    hat = "hat"

    @classmethod
    def parse(cls, value: str) -> "DrumKind":
        for k in cls:
            if k.value == value:
                return k
        raise ValueError(f'Invalid drum kind: "{value}"')


@dataclass(frozen=True)
class DrumHit:
    """One drum hit (`time` seconds, kick/snare/hat, velocity 0..1)."""
    time: float
    kind: DrumKind
    velocity: float = 1.0

    def __post_init__(self):
        object.__setattr__(self, "time", float(self.time))
        object.__setattr__(self, "velocity", float(self.velocity))
        if not math.isfinite(self.time) or self.time < 0:
            raise ValueError(f"time must be finite and >= 0: {self.time}")
        if not _in01(self.velocity):
            raise ValueError(f"velocity must be finite and in 0..1: {self.velocity}")

    def to_json(self) -> dict:
        return {"time": self.time, "kind": self.kind.value, "velocity": self.velocity}

    @classmethod
    def from_json(cls, json: dict) -> "DrumHit":
        raw_time, raw_kind, raw_vel = json.get("time"), json.get("kind"), json.get("velocity")
        if not _is_num(raw_time) or not isinstance(raw_kind, str):
            raise ValueError(f"Invalid DrumHit JSON: {json}")
        time = float(raw_time)
        velocity = float(raw_vel) if _is_num(raw_vel) else 1.0
        if not math.isfinite(time) or time < 0 or not _in01(velocity):
            raise ValueError(f"DrumHit values out of range: {json}")
        return DrumHit(time=time, kind=DrumKind.parse(raw_kind), velocity=velocity)


@dataclass(frozen=True)
class BandAnalysis:
    """Band & per-instrument analysis attached to an analysis result."""
    is_band: bool = False
    instruments: tuple = ()
    bass: tuple = ()
    drums: tuple = ()

    def __post_init__(self):
        bass = tuple(self.bass)
        drums = tuple(self.drums)
        if len(bass) > max_bass_notes:
            raise ValueError(f"bass.length {len(bass)} not in 0..{max_bass_notes}")
        if len(drums) > max_drum_hits:
            raise ValueError(f"drums.length {len(drums)} not in 0..{max_drum_hits}")
        object.__setattr__(self, "instruments", tuple(self.instruments))
        object.__setattr__(self, "bass", bass)
        object.__setattr__(self, "drums", drums)

    @property
    def has_bass(self) -> bool:
        return bool(self.bass)

    @property
    def has_drums(self) -> bool:
        return bool(self.drums)

    def to_json(self) -> dict:
        return {"is_band": self.is_band, "instruments": list(self.instruments),
                "bass": [n.to_json() for n in self.bass], "drums": [h.to_json() for h in self.drums]}

    @classmethod
    def from_json(cls, json: dict) -> "BandAnalysis":
        raw_band = json.get("is_band")
        raw_inst = json.get("instruments")
        raw_bass = json.get("bass")
        raw_drums = json.get("drums")
        if raw_band is not None and not isinstance(raw_band, bool):
            raise ValueError(f"Invalid band.is_band: {raw_band}")
        if raw_inst is not None and not isinstance(raw_inst, list):
            raise ValueError(f"Invalid band.instruments: {raw_inst}")
        if raw_bass is not None and not isinstance(raw_bass, list):
            raise ValueError(f"Invalid band.bass: {raw_bass}")
        if raw_drums is not None and not isinstance(raw_drums, list):
            raise ValueError(f"Invalid band.drums: {raw_drums}")
        insts = []
        for x in raw_inst or []:
            if not isinstance(x, str):
                raise ValueError(f"Invalid band instrument: {x}")
            insts.append(x)
        bass = []
        if isinstance(raw_bass, list):
            if len(raw_bass) > max_bass_notes:
                raise ValueError(f"Too many bass notes: {len(raw_bass)}")
            for x in raw_bass:
                if not isinstance(x, dict):
                    raise ValueError(f"Invalid BassNote entry: {x}")
                bass.append(BassNote.from_json(x))
        drums = []
        if isinstance(raw_drums, list):
            if len(raw_drums) > max_drum_hits:
                raise ValueError(f"Too many drum hits: {len(raw_drums)}")
            for x in raw_drums:
                if not isinstance(x, dict):
                    raise ValueError(f"Invalid DrumHit entry: {x}")
                drums.append(DrumHit.from_json(x))
        return BandAnalysis(is_band=raw_band if raw_band is not None else False, instruments=insts, bass=bass,
                            drums=drums)


BandAnalysis.empty = BandAnalysis()
