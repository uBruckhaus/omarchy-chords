"""Core song data model: sections, lines, chord placements, engine timelines, and audio analysis
results, with lossless JSON round-trip (port of song.dart).

The JSON keys are exactly the ones of Maprisma Chords (``song.json`` / ``analysis.json`` move
between the apps). Invalid JSON raises ``ValueError`` (Dart's FormatException).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Callable, Iterable

from chords.theory import Chord, MusicalKey

__all__ = [
    "SectionKind", "ChordPlacement", "SongLine", "SongSection", "TimedChord", "DetectedKey",
    "AnalysisResult", "Song",
]


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class SectionKind(enum.Enum):
    """Structural section kind in a Song. ``value`` is the JSON name (Dart enum name)."""

    verse = "verse"
    chorus = "chorus"
    bridge = "bridge"
    intro = "intro"
    outro = "outro"
    pre_chorus = "preChorus"
    solo = "solo"
    tab = "tab"
    grid = "grid"
    other = "other"

    @classmethod
    def from_name(cls, value: str | None) -> "SectionKind":
        if value is None or value == "":
            return cls.other
        for kind in cls:
            if kind.value == value:
                return kind
        lower = value.lower().strip()
        if lower.startswith("verse"):
            return cls.verse
        if lower.startswith("pre-chorus") or lower.startswith("prechorus"):
            return cls.pre_chorus
        if lower.startswith("chorus") or lower.startswith("refrain"):
            return cls.chorus
        if lower.startswith("bridge"):
            return cls.bridge
        if lower.startswith("intro"):
            return cls.intro
        if lower.startswith("outro") or lower.startswith("ending"):
            return cls.outro
        if lower.startswith("solo") or lower.startswith("instrumental"):
            return cls.solo
        if lower.startswith("tab"):
            return cls.tab
        if lower.startswith("grid"):
            return cls.grid
        return cls.other


@dataclass(frozen=True)
class ChordPlacement:
    """A chord placed at character (grapheme) ``offset`` within a SongLine's lyrics."""

    offset: int
    chord: Chord

    def transpose(self, semitones: int, key: MusicalKey | None = None,
                  prefer_flat: bool | None = None) -> "ChordPlacement":
        return ChordPlacement(self.offset, self.chord.transpose(semitones, key=key, prefer_flat=prefer_flat))

    def to_json(self) -> dict:
        return {"offset": self.offset, "chord": str(self.chord)}

    @classmethod
    def from_json(cls, json: dict) -> "ChordPlacement":
        offset = json.get("offset")
        chord = json.get("chord")
        if not _is_int(offset) or offset < 0 or not isinstance(chord, str):
            raise ValueError(f"Invalid ChordPlacement JSON: {json}")
        return cls(offset, Chord.parse(chord))

    def __repr__(self) -> str:
        return f"ChordPlacement({self.offset}, {self.chord})"


@dataclass(frozen=True, init=False)
class SongLine:
    """One line inside a SongSection: lyrics with inline chord placements, or a comment line."""

    lyrics: str
    chords: tuple
    comment: str | None

    def __init__(self, lyrics: str = "", chords: Iterable[ChordPlacement] = (), comment: str | None = None):
        object.__setattr__(self, "lyrics", lyrics)
        object.__setattr__(self, "chords", tuple(sorted(chords, key=lambda c: c.offset)))
        object.__setattr__(self, "comment", comment)

    @classmethod
    def make_comment(cls, text: str) -> "SongLine":
        """Dart ``SongLine.comment(text)``."""
        return cls(lyrics="", chords=(), comment=text)

    @property
    def is_comment(self) -> bool:
        return self.comment is not None

    @property
    def is_chords_only(self) -> bool:
        return self.comment is None and self.lyrics.strip() == "" and len(self.chords) > 0

    @property
    def is_empty(self) -> bool:
        return self.comment is None and self.lyrics == "" and not self.chords

    def transpose(self, semitones: int, key: MusicalKey | None = None,
                  prefer_flat: bool | None = None) -> "SongLine":
        if not self.chords:
            return self
        return SongLine(self.lyrics, [c.transpose(semitones, key=key, prefer_flat=prefer_flat) for c in self.chords],
                        self.comment)

    def map_chords(self, fn: Callable[[Chord], Chord]) -> "SongLine":
        if not self.chords:
            return self
        return SongLine(self.lyrics, [ChordPlacement(c.offset, fn(c.chord)) for c in self.chords], self.comment)

    def to_json(self) -> dict:
        out: dict = {}
        if self.comment is not None:
            out["comment"] = self.comment
        else:
            out["lyrics"] = self.lyrics
        if self.chords:
            out["chords"] = [c.to_json() for c in self.chords]
        return out

    @classmethod
    def from_json(cls, json: dict) -> "SongLine":
        comment = json.get("comment")
        if comment is not None:
            if not isinstance(comment, str):
                raise ValueError(f"Invalid comment in SongLine JSON: {json}")
            return cls.make_comment(comment)
        raw_lyrics = json.get("lyrics")
        if raw_lyrics is not None and not isinstance(raw_lyrics, str):
            raise ValueError(f"Invalid lyrics in SongLine JSON: {json}")
        lyrics = raw_lyrics or ""
        raw_chords = json.get("chords")
        chords = []
        if raw_chords is not None:
            if not isinstance(raw_chords, list):
                raise ValueError(f"Invalid chords list in SongLine JSON: {json}")
            for item in raw_chords:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid chord placement: {item}")
                chords.append(ChordPlacement.from_json(item))
        return cls(lyrics=lyrics, chords=chords)


@dataclass(frozen=True, init=False)
class SongSection:
    """A named section (Verse, Chorus, Bridge, ...) in a Song."""

    name: str
    kind: SectionKind
    lines: tuple

    def __init__(self, name: str = "", kind: SectionKind = SectionKind.other, lines: Iterable[SongLine] = ()):
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "lines", tuple(lines))

    def transpose(self, semitones: int, key: MusicalKey | None = None,
                  prefer_flat: bool | None = None) -> "SongSection":
        return SongSection(self.name, self.kind,
                           [l.transpose(semitones, key=key, prefer_flat=prefer_flat) for l in self.lines])

    def map_chords(self, fn: Callable[[Chord], Chord]) -> "SongSection":
        return SongSection(self.name, self.kind, [l.map_chords(fn) for l in self.lines])

    def to_json(self) -> dict:
        return {"name": self.name, "kind": self.kind.value, "lines": [l.to_json() for l in self.lines]}

    @classmethod
    def from_json(cls, json: dict) -> "SongSection":
        raw_name = json.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError(f"Invalid section name JSON: {json}")
        name = raw_name or ""
        raw_kind = json.get("kind")
        if raw_kind is not None and not isinstance(raw_kind, str):
            raise ValueError(f"Invalid section kind JSON: {json}")
        kind = SectionKind.from_name(raw_kind if raw_kind is not None else name)
        raw_lines = json.get("lines")
        lines = []
        if raw_lines is not None:
            if not isinstance(raw_lines, list):
                raise ValueError(f"Invalid lines list JSON: {json}")
            for item in raw_lines:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid line JSON: {item}")
                lines.append(SongLine.from_json(item))
        return cls(name=name, kind=kind, lines=lines)


def _is_no_chord_label(label: str) -> bool:
    upper = label.strip().upper()
    return upper in ("", "N", "NC", "N.C.")


def _finite(value: float) -> bool:
    return not (math.isnan(value) or math.isinf(value))


@dataclass(frozen=True, init=False)
class TimedChord:
    """One timed chord interval from the audio engine (``[start, end)`` in seconds).

    For "no chord" intervals (``"N"`` / ``"N.C."``) ``chord`` is None and ``label`` is ``"N"``.
    """

    start: float
    end: float
    label: str
    chord: Chord | None
    confidence: float

    def __init__(self, start: float, end: float, chord: Chord | None = None, label: str | None = None,
                 confidence: float = 1.0):
        start = float(start)
        end = float(end)
        if not _finite(start) or start < 0:
            raise ValueError(f"start must be finite and >= 0: {start}")
        if not _finite(end) or end < start:
            raise ValueError(f"end must be finite and >= start: {end}")
        resolved_label = label if label is not None else (str(chord) if chord is not None else "N")
        resolved_chord = chord
        if resolved_chord is None and not _is_no_chord_label(resolved_label):
            resolved_chord = Chord.try_parse(resolved_label)
        if resolved_chord is not None:
            final_label = str(resolved_chord)
        else:
            final_label = "N" if _is_no_chord_label(resolved_label) else resolved_label
        confidence = float(confidence)
        confidence = min(1.0, max(0.0, confidence))
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "label", final_label)
        object.__setattr__(self, "chord", resolved_chord)
        object.__setattr__(self, "confidence", confidence)

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def is_no_chord(self) -> bool:
        return self.chord is None

    def transpose(self, semitones: int, key: MusicalKey | None = None,
                  prefer_flat: bool | None = None) -> "TimedChord":
        if self.chord is None:
            return self
        return TimedChord(self.start, self.end,
                          chord=self.chord.transpose(semitones, key=key, prefer_flat=prefer_flat),
                          confidence=self.confidence)

    def map_chord(self, fn: Callable[[Chord], Chord]) -> "TimedChord":
        if self.chord is None:
            return self
        return TimedChord(self.start, self.end, chord=fn(self.chord), confidence=self.confidence)

    def to_json(self) -> dict:
        return {"start": self.start, "end": self.end, "label": self.label, "confidence": self.confidence}

    @classmethod
    def from_json(cls, json: dict) -> "TimedChord":
        raw_start = json.get("start")
        raw_end = json.get("end")
        raw_label = json.get("label")
        if raw_label is None:
            raw_label = json.get("chord")
        raw_conf = json.get("confidence")
        if not _is_num(raw_start) or not _is_num(raw_end) or not isinstance(raw_label, str):
            raise ValueError(f"Invalid TimedChord JSON: {json}")
        if raw_conf is not None and not _is_num(raw_conf):
            raise ValueError(f"Invalid TimedChord confidence: {json}")
        try:
            start = float(raw_start)
            end = float(raw_end)
            confidence = float(raw_conf) if raw_conf is not None else 1.0
        except OverflowError as error:
            raise ValueError(f"Invalid TimedChord range/confidence: {json}") from error
        if (not _finite(start) or start < 0 or not _finite(end) or end < start or not _finite(confidence)):
            raise ValueError(f"Invalid TimedChord range/confidence: {json}")
        return cls(start, end, label=raw_label, confidence=confidence)

    def __repr__(self) -> str:
        return f"TimedChord({self.start}..{self.end}, {self.label})"


@dataclass(frozen=True)
class DetectedKey:
    """Detected musical key + confidence from the engine's ``analyse`` command."""

    key: MusicalKey
    confidence: float

    def to_json(self) -> dict:
        return {"root": self.key.root.name, "mode": self.key.mode.name, "confidence": self.confidence}

    @classmethod
    def from_json(cls, json: dict) -> "DetectedKey":
        key = MusicalKey.from_json(json)
        raw_conf = json.get("confidence")
        if raw_conf is not None and not _is_num(raw_conf):
            raise ValueError(f"Invalid DetectedKey confidence: {json}")
        confidence = float(raw_conf) if raw_conf is not None else 0.0
        if not _finite(confidence):
            raise ValueError(f"Non-finite DetectedKey confidence: {json}")
        return cls(key, min(1.0, max(0.0, confidence)))


def _read_doubles(raw, field_name: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"Expected list for {field_name}: {raw}")
    out = []
    for v in raw:
        if not _is_num(v):
            raise ValueError(f"Expected number in {field_name}: {v}")
        try:
            d = float(v)
        except OverflowError as error:
            raise ValueError(f"Non-finite number in {field_name}: {v}") from error
        if not _finite(d):
            raise ValueError(f"Non-finite number in {field_name}: {v}")
        out.append(d)
    return out


@dataclass(frozen=True, init=False)
class AnalysisResult:
    """Complete result of the engine's ``analyse`` command (also cached in ``analysis.json``)."""

    key: DetectedKey | None
    tempo_bpm: float
    beats: tuple
    downbeats: tuple
    chords: tuple
    # other readings of the tempo ([half, double], each within 40–240 BPM)
    tempo_alternatives: tuple
    melody: object | None      # chords.melody.Melody
    band: object | None        # chords.band.BandAnalysis

    def __init__(self, tempo_bpm: float, key: DetectedKey | None = None, beats: Iterable[float] = (),
                 downbeats: Iterable[float] = (), chords: Iterable[TimedChord] = (),
                 tempo_alternatives: Iterable[float] = (), melody=None, band=None):
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "tempo_bpm", float(tempo_bpm))
        object.__setattr__(self, "beats", tuple(beats))
        object.__setattr__(self, "downbeats", tuple(downbeats))
        object.__setattr__(self, "chords", tuple(chords))
        object.__setattr__(self, "tempo_alternatives", tuple(tempo_alternatives))
        object.__setattr__(self, "melody", melody)
        object.__setattr__(self, "band", band)

    def copy_with(self, key: DetectedKey | None = None, clear_key: bool = False, tempo_bpm: float | None = None,
                  beats=None, downbeats=None, chords=None, tempo_alternatives=None, melody=None,
                  clear_melody: bool = False, band=None, clear_band: bool = False) -> "AnalysisResult":
        return AnalysisResult(
            key=None if clear_key else (key if key is not None else self.key),
            tempo_bpm=tempo_bpm if tempo_bpm is not None else self.tempo_bpm,
            beats=beats if beats is not None else self.beats,
            downbeats=downbeats if downbeats is not None else self.downbeats,
            chords=chords if chords is not None else self.chords,
            tempo_alternatives=tempo_alternatives if tempo_alternatives is not None else self.tempo_alternatives,
            melody=None if clear_melody else (melody if melody is not None else self.melody),
            band=None if clear_band else (band if band is not None else self.band),
        )

    def to_json(self) -> dict:
        out: dict = {}
        if self.key is not None:
            out["key"] = self.key.to_json()
        out["tempo_bpm"] = self.tempo_bpm
        out["beats"] = list(self.beats)
        out["downbeats"] = list(self.downbeats)
        out["chords"] = [c.to_json() for c in self.chords]
        if self.tempo_alternatives:
            out["tempo_alternatives"] = list(self.tempo_alternatives)
        if self.melody is not None:
            out["melody"] = self.melody.to_json()
        if self.band is not None:
            out["band"] = self.band.to_json()
        return out

    @classmethod
    def from_json(cls, json: dict) -> "AnalysisResult":
        from chords.band import BandAnalysis
        from chords.melody import Melody

        raw_key = json.get("key")
        key = None
        if raw_key is not None:
            if not isinstance(raw_key, dict):
                raise ValueError(f"Invalid key in AnalysisResult: {json}")
            key = DetectedKey.from_json(raw_key)
        raw_tempo = json.get("tempo_bpm")
        if not _is_num(raw_tempo):
            raise ValueError(f"Invalid tempo_bpm in AnalysisResult: {json}")
        try:
            tempo_bpm = float(raw_tempo)
        except OverflowError as error:
            raise ValueError(f"Invalid tempo_bpm in AnalysisResult: {json}") from error
        if not _finite(tempo_bpm) or tempo_bpm < 0:
            raise ValueError(f"Invalid tempo_bpm in AnalysisResult: {json}")

        raw_chords = json.get("chords")
        chords = []
        if raw_chords is not None:
            if not isinstance(raw_chords, list):
                raise ValueError(f"Expected list for chords: {raw_chords}")
            for item in raw_chords:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid TimedChord entry: {item}")
                chords.append(TimedChord.from_json(item))

        raw_melody = json.get("melody")
        melody = None
        if raw_melody is not None:
            if not isinstance(raw_melody, dict):
                raise ValueError(f"Invalid melody in AnalysisResult: {raw_melody}")
            melody = Melody.from_json(raw_melody)
        raw_band = json.get("band")
        band = None
        if isinstance(raw_band, dict):
            # Band is an optional extra: a malformed or oversized band block must not fail chord loading.
            try:
                band = BandAnalysis.from_json(raw_band)
            except (ValueError, TypeError):
                band = None

        alternatives = []
        raw_alts = json.get("tempo_alternatives")
        if isinstance(raw_alts, list):
            for v in raw_alts[:8]:
                if _is_num(v):
                    try:
                        d = float(v)
                    except OverflowError:
                        continue
                    if _finite(d) and 40 <= d <= 240:
                        alternatives.append(d)

        return cls(
            key=key,
            tempo_bpm=tempo_bpm,
            beats=_read_doubles(json.get("beats"), "beats"),
            downbeats=_read_doubles(json.get("downbeats"), "downbeats"),
            chords=chords,
            tempo_alternatives=alternatives,
            melody=melody,
            band=band,
        )


@dataclass(frozen=True, init=False)
class Song:
    """A chord sheet song with metadata, structured sections, and an optional audio timeline.

    ``key`` is the sounding (concert) key, independent of ``capo``.
    """

    title: str
    artist: str
    key: MusicalKey | None
    capo: int
    tempo: float | None
    sections: tuple
    timeline: tuple | None

    def __init__(self, title: str = "", artist: str = "", key: MusicalKey | None = None, capo: int = 0,
                 tempo: float | None = None, sections: Iterable[SongSection] = (),
                 timeline: Iterable[TimedChord] | None = None):
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "artist", artist)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "capo", capo)
        object.__setattr__(self, "tempo", None if tempo is None else float(tempo))
        object.__setattr__(self, "sections", tuple(sections))
        object.__setattr__(self, "timeline", None if timeline is None else tuple(timeline))

    @property
    def played_key(self) -> MusicalKey | None:
        """The played key of the written chord shapes (``key − capo``) for display."""
        return None if self.key is None else self.key.transpose(-self.capo)

    @property
    def all_chords(self) -> list:
        """Every chord occurrence across all sections (or the timeline if sections have none)."""
        out = [p.chord for s in self.sections for l in s.lines for p in l.chords]
        if not out and self.timeline is not None:
            out = [t.chord for t in self.timeline if t.chord is not None]
        return out

    @property
    def distinct_chords(self) -> list:
        """Distinct chords in order of first appearance."""
        seen = set()
        out = []
        for c in self.all_chords:
            if c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def copy_with(self, title: str | None = None, artist: str | None = None, key: MusicalKey | None = None,
                  clear_key: bool = False, capo: int | None = None, tempo: float | None = None,
                  clear_tempo: bool = False, sections=None, timeline=None,
                  clear_timeline: bool = False) -> "Song":
        return Song(
            title=title if title is not None else self.title,
            artist=artist if artist is not None else self.artist,
            key=None if clear_key else (key if key is not None else self.key),
            capo=capo if capo is not None else self.capo,
            tempo=None if clear_tempo else (tempo if tempo is not None else self.tempo),
            sections=sections if sections is not None else self.sections,
            timeline=None if clear_timeline else (timeline if timeline is not None else self.timeline),
        )

    def transpose(self, semitones: int, target_key: MusicalKey | None = None,
                  prefer_flat: bool | None = None) -> "Song":
        """Transposes sounding key, section chords, and timeline chords by ``semitones``.

        Written chords are spelled in the resulting played key (``next_key - capo``), the sounding
        timeline chords in ``next_key``."""
        if semitones == 0 and target_key is None and prefer_flat is None:
            return self
        next_key = target_key if target_key is not None else (
            None if self.key is None else self.key.transpose(semitones))
        chord_key = None if next_key is None else next_key.transpose(-self.capo)
        return Song(
            title=self.title, artist=self.artist, key=next_key, capo=self.capo, tempo=self.tempo,
            sections=[s.transpose(semitones, key=chord_key, prefer_flat=prefer_flat) for s in self.sections],
            timeline=None if self.timeline is None else
            [t.transpose(semitones, key=next_key, prefer_flat=prefer_flat) for t in self.timeline],
        )

    def map_chords(self, fn: Callable[[Chord], Chord]) -> "Song":
        """Transforms every chord in sections and timeline using ``fn``."""
        return Song(
            title=self.title, artist=self.artist, key=self.key, capo=self.capo, tempo=self.tempo,
            sections=[s.map_chords(fn) for s in self.sections],
            timeline=None if self.timeline is None else [t.map_chord(fn) for t in self.timeline],
        )

    def to_json(self) -> dict:
        out: dict = {"title": self.title, "artist": self.artist}
        if self.key is not None:
            out["key"] = self.key.to_json()
        out["capo"] = self.capo
        if self.tempo is not None:
            out["tempo"] = self.tempo
        out["sections"] = [s.to_json() for s in self.sections]
        if self.timeline is not None:
            out["timeline"] = [t.to_json() for t in self.timeline]
        return out

    @classmethod
    def from_json(cls, json: dict) -> "Song":
        raw_title = json.get("title")
        raw_artist = json.get("artist")
        if raw_title is not None and not isinstance(raw_title, str):
            raise ValueError(f"Invalid title in Song JSON: {json}")
        if raw_artist is not None and not isinstance(raw_artist, str):
            raise ValueError(f"Invalid artist in Song JSON: {json}")
        title = raw_title or ""
        artist = raw_artist or ""
        key = None if json.get("key") is None else MusicalKey.from_json(json.get("key"))
        raw_capo = json.get("capo")
        if raw_capo is not None and not _is_num(raw_capo):
            raise ValueError(f"Invalid capo in Song JSON: {json}")
        try:
            capo = int(raw_capo) if raw_capo is not None else 0
        except (OverflowError, ValueError) as error:
            raise ValueError(f"Invalid capo in Song JSON: {json}") from error
        raw_tempo = json.get("tempo")
        if raw_tempo is not None and not _is_num(raw_tempo):
            raise ValueError(f"Invalid tempo in Song JSON: {json}")
        try:
            tempo = float(raw_tempo) if raw_tempo is not None else None
        except OverflowError as error:
            raise ValueError(f"Invalid tempo in Song JSON: {json}") from error
        if tempo is not None and not _finite(tempo):  # NaN/Infinity (Python's json accepts them)
            raise ValueError(f"Invalid tempo in Song JSON: {json}")

        raw_sections = json.get("sections")
        sections = []
        if raw_sections is not None:
            if not isinstance(raw_sections, list):
                raise ValueError(f"Invalid sections list JSON: {json}")
            for item in raw_sections:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid section JSON: {item}")
                sections.append(SongSection.from_json(item))

        timeline = None
        raw_timeline = json.get("timeline")
        if raw_timeline is not None:
            if not isinstance(raw_timeline, list):
                raise ValueError(f"Invalid timeline list JSON: {json}")
            timeline = []
            for item in raw_timeline:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid timeline entry JSON: {item}")
                timeline.append(TimedChord.from_json(item))

        return cls(title=title, artist=artist, key=key, capo=capo, tempo=tempo, sections=sections,
                   timeline=timeline)
