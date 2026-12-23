"""Guitar chord diagrams for standard tuning (E A D G B E): built-in open voicings for the common
beginner chords plus E-shape / A-shape movable barre fallbacks (port of shapes.dart)."""

from __future__ import annotations

from dataclasses import dataclass

from chords.theory import Chord, ChordQuality

__all__ = ["standard_tuning", "Barre", "GuitarShape", "GuitarShapes"]

#: Standard 6-string guitar tuning pitch classes, low E (string 0) to high E (string 5).
standard_tuning = (4, 9, 2, 7, 11, 4)


@dataclass(frozen=True)
class Barre:
    """A barre over strings `from_string`..`to_string_index` (0 = low E, 5 = high E) at `fret`."""
    fret: int
    from_string: int
    to_string_index: int
    finger: int = 1

    def to_json(self) -> dict:
        return {"fret": self.fret, "from_string": self.from_string, "to_string": self.to_string_index,
                "finger": self.finger}

    @classmethod
    def from_json(cls, json: dict) -> "Barre":
        finger = json.get("finger")
        return Barre(fret=int(json["fret"]), from_string=int(json["from_string"]),
                     to_string_index=int(json["to_string"]), finger=1 if finger is None else int(finger))


@dataclass(frozen=True)
class GuitarShape:
    """A playable 6-string voicing. `frets`: -1 mute, 0 open, >0 fret; `fingers`: 0 none, 1..4."""
    frets: tuple
    fingers: tuple
    base_fret: int
    barre: Barre | None = None
    is_open: bool = False
    bass_omitted: bool = False

    def __post_init__(self):
        object.__setattr__(self, "frets", tuple(int(f) for f in self.frets))
        object.__setattr__(self, "fingers", tuple(int(f) for f in self.fingers))
        if len(self.frets) != 6:
            raise ValueError("frets must have 6 entries")
        if len(self.fingers) != 6:
            raise ValueError("fingers must have 6 entries")

    @property
    def sounding_pitch_classes(self) -> set[int]:
        return {(standard_tuning[s] + f) % 12 for s, f in enumerate(self.frets) if f >= 0}

    @property
    def bass_pitch_class(self) -> int | None:
        for s, f in enumerate(self.frets):
            if f >= 0:
                return (standard_tuning[s] + f) % 12
        return None

    def to_json(self) -> dict:
        out: dict = {"frets": list(self.frets), "fingers": list(self.fingers), "base_fret": self.base_fret}
        if self.barre is not None:
            out["barre"] = self.barre.to_json()
        out["is_open"] = self.is_open
        if self.bass_omitted:
            out["bass_omitted"] = True
        return out

    @classmethod
    def from_json(cls, json: dict) -> "GuitarShape":
        barre = json.get("barre")
        return GuitarShape(
            frets=[int(v) for v in json["frets"]],
            fingers=[int(v) for v in json["fingers"]],
            base_fret=int(json["base_fret"]),
            barre=Barre.from_json(dict(barre)) if isinstance(barre, dict) else None,
            is_open=bool(json.get("is_open") or False),
            bass_omitted=bool(json.get("bass_omitted") or False),
        )

    def __str__(self) -> str:
        barre = f", barre: {self.barre.fret}" if self.barre is not None else ""
        omitted = ", bassOmitted: true" if self.bass_omitted else ""
        return f"GuitarShape(frets: {list(self.frets)}, fingers: {list(self.fingers)}, baseFret: {self.base_fret}{barre}{omitted})"


def _voicing_key(chord: Chord) -> str:
    exts = sorted(chord.extensions)
    bass_part = "" if chord.bass is None else f"/{chord.bass.pitch_class}"
    return f"{chord.root.pitch_class}:{chord.quality.value}:{','.join(exts)}{bass_part}"


def _shape_at(frets, fingers, barre: Barre | None = None) -> GuitarShape:
    fretted = [f for f in frets if f > 0]
    min_fret = min(fretted) if fretted else 1
    max_fret = max(fretted) if fretted else 1
    base_fret = 1 if max_fret <= 4 else min_fret
    return GuitarShape(frets=frets, fingers=fingers, base_fret=base_fret, barre=barre)


def _e_barre(fret: int, rel_frets, fingers) -> GuitarShape:
    frets = [-1 if r < 0 else fret + r for r in rel_frets]
    return _shape_at(frets, fingers, barre=Barre(fret=fret, from_string=0, to_string_index=5))


def _a_barre(fret: int, rel_frets, fingers) -> GuitarShape:
    frets = [-1 if r < 0 else fret + r for r in rel_frets]
    return _shape_at(frets, fingers, barre=Barre(fret=fret, from_string=1, to_string_index=5))


def _build_open_table() -> dict:
    table: dict = {}

    def add(symbol, frets, fingers, base_fret=1, barre=None):
        chord = Chord.parse(symbol)
        table[_voicing_key(chord)] = (chord, GuitarShape(frets=frets, fingers=fingers, base_fret=base_fret,
                                                         barre=barre, is_open=True))

    # Open major triads
    add("C", [-1, 3, 2, 0, 1, 0], [0, 3, 2, 0, 1, 0])
    add("G", [3, 2, 0, 0, 0, 3], [2, 1, 0, 0, 0, 3])
    add("D", [-1, -1, 0, 2, 3, 2], [0, 0, 0, 1, 3, 2])
    add("A", [-1, 0, 2, 2, 2, 0], [0, 0, 1, 2, 3, 0])
    add("E", [0, 2, 2, 1, 0, 0], [0, 2, 3, 1, 0, 0])
    # Open minor triads
    add("Am", [-1, 0, 2, 2, 1, 0], [0, 0, 2, 3, 1, 0])
    add("Em", [0, 2, 2, 0, 0, 0], [0, 2, 3, 0, 0, 0])
    add("Dm", [-1, -1, 0, 2, 3, 1], [0, 0, 0, 2, 3, 1])
    # Open dominant 7ths
    add("C7", [-1, 3, 2, 3, 1, 0], [0, 3, 2, 4, 1, 0])
    add("G7", [3, 2, 0, 0, 0, 1], [3, 2, 0, 0, 0, 1])
    add("D7", [-1, -1, 0, 2, 1, 2], [0, 0, 0, 2, 1, 3])
    add("A7", [-1, 0, 2, 0, 2, 0], [0, 0, 2, 0, 3, 0])
    add("E7", [0, 2, 0, 1, 0, 0], [0, 2, 0, 1, 0, 0])
    add("B7", [-1, 2, 1, 2, 0, 2], [0, 2, 1, 3, 0, 4])
    # Open major 7ths
    add("Cmaj7", [-1, 3, 2, 0, 0, 0], [0, 3, 2, 0, 0, 0])
    add("Gmaj7", [3, 2, 0, 0, 0, 2], [2, 1, 0, 0, 0, 3])
    add("Dmaj7", [-1, -1, 0, 2, 2, 2], [0, 0, 0, 1, 1, 1], barre=Barre(fret=2, from_string=3, to_string_index=5))
    add("Amaj7", [-1, 0, 2, 1, 2, 0], [0, 0, 2, 1, 3, 0])
    add("Emaj7", [0, 2, 1, 1, 0, 0], [0, 3, 1, 2, 0, 0])
    add("Fmaj7", [-1, -1, 3, 2, 1, 0], [0, 0, 3, 2, 1, 0])
    # Open minor 7ths
    add("Am7", [-1, 0, 2, 0, 1, 0], [0, 0, 2, 0, 1, 0])
    add("Em7", [0, 2, 0, 0, 0, 0], [0, 2, 0, 0, 0, 0])
    add("Dm7", [-1, -1, 0, 2, 1, 1], [0, 0, 0, 2, 1, 1], barre=Barre(fret=1, from_string=4, to_string_index=5))
    # Open suspended chords
    add("Dsus2", [-1, -1, 0, 2, 3, 0], [0, 0, 0, 1, 3, 0])
    add("Dsus4", [-1, -1, 0, 2, 3, 3], [0, 0, 0, 1, 3, 4])
    add("Asus2", [-1, 0, 2, 2, 0, 0], [0, 0, 2, 3, 0, 0])
    add("Asus4", [-1, 0, 2, 2, 3, 0], [0, 0, 1, 2, 3, 0])
    add("Esus4", [0, 2, 2, 2, 0, 0], [0, 2, 3, 4, 0, 0])
    add("Gsus4", [3, 3, 0, 0, 1, 3], [2, 3, 0, 0, 1, 4])
    add("Csus4", [-1, 3, 3, 0, 1, 1], [0, 3, 4, 0, 1, 1], barre=Barre(fret=1, from_string=4, to_string_index=5))
    add("Csus2", [-1, 3, 0, 0, 1, 3], [0, 3, 0, 0, 1, 4])
    # Open 7sus4
    add("A7sus4", [-1, 0, 2, 0, 3, 0], [0, 0, 2, 0, 3, 0])
    add("D7sus4", [-1, -1, 0, 2, 1, 3], [0, 0, 0, 2, 1, 4])
    add("E7sus4", [0, 2, 0, 2, 0, 0], [0, 2, 0, 3, 0, 0])
    add("G7sus4", [3, 3, 0, 0, 1, 1], [3, 4, 0, 0, 1, 1], barre=Barre(fret=1, from_string=4, to_string_index=5))
    # Open add9 & 9ths
    add("Cadd9", [-1, 3, 2, 0, 3, 0], [0, 2, 1, 0, 3, 0])
    add("Gadd9", [3, 2, 0, 2, 0, 3], [2, 1, 0, 3, 0, 4])
    add("Aadd9", [-1, 0, 2, 4, 2, 0], [0, 0, 1, 4, 2, 0])
    add("Eadd9", [0, 2, 4, 1, 0, 0], [0, 2, 4, 1, 0, 0])
    add("E9", [0, 2, 0, 1, 0, 2], [0, 2, 0, 1, 0, 3])
    add("A9", [-1, 0, 2, 4, 2, 3], [0, 0, 1, 4, 2, 3])
    # Open 6ths
    add("G6", [3, 2, 0, 0, 0, 0], [2, 1, 0, 0, 0, 0])
    add("D6", [-1, -1, 0, 2, 0, 2], [0, 0, 0, 1, 0, 2])
    add("A6", [-1, 0, 2, 2, 2, 2], [0, 0, 1, 1, 1, 1], barre=Barre(fret=2, from_string=2, to_string_index=5))
    add("E6", [0, 2, 2, 1, 2, 0], [0, 2, 3, 1, 4, 0])
    add("Em6", [0, 2, 2, 0, 2, 0], [0, 1, 2, 0, 3, 0])
    add("Am6", [-1, 0, 2, 2, 1, 2], [0, 0, 2, 3, 1, 4])
    add("Dm6", [-1, -1, 0, 2, 0, 1], [0, 0, 0, 2, 0, 1])
    # Open power, dim, dim7, aug
    add("E5", [0, 2, 2, -1, -1, -1], [0, 1, 2, 0, 0, 0])
    add("A5", [-1, 0, 2, 2, -1, -1], [0, 0, 1, 2, 0, 0])
    add("D5", [-1, -1, 0, 2, 3, -1], [0, 0, 0, 1, 3, 0])
    add("G5", [3, -1, 0, 0, 3, 3], [1, 0, 0, 0, 3, 4])
    add("Ddim", [-1, -1, 0, 1, 3, 1], [0, 0, 0, 1, 4, 2])
    add("Ddim7", [-1, -1, 0, 1, 0, 1], [0, 0, 0, 1, 0, 2])
    add("Caug", [-1, 3, 2, 1, 1, 0], [0, 4, 3, 1, 2, 0])
    add("Eaug", [0, 3, 2, 1, 1, 0], [0, 4, 3, 1, 2, 0])
    add("Gaug", [3, 2, 1, 0, 0, 3], [3, 2, 1, 0, 0, 4])
    add("Daug", [-1, -1, 0, 3, 3, 2], [0, 0, 0, 2, 3, 1])
    add("Aaug", [-1, 0, 3, 2, 2, 1], [0, 0, 4, 2, 3, 1])
    # Common open slash chords
    add("G/B", [-1, 2, 0, 0, 0, 3], [0, 1, 0, 0, 0, 3])
    add("G/F#", [2, 2, 0, 0, 0, 3], [1, 2, 0, 0, 0, 3])
    add("G/D", [-1, -1, 0, 0, 0, 3], [0, 0, 0, 0, 0, 3])
    add("C/G", [3, 3, 2, 0, 1, 0], [3, 4, 2, 0, 1, 0])
    add("C/E", [0, 3, 2, 0, 1, 0], [0, 3, 2, 0, 1, 0])
    add("C/B", [-1, 2, 2, 0, 1, 0], [0, 2, 3, 0, 1, 0])
    add("D/F#", [2, 0, 0, 2, 3, 2], [1, 0, 0, 2, 4, 3])
    add("D/A", [-1, 0, 0, 2, 3, 2], [0, 0, 0, 1, 3, 2])
    add("Am/G", [3, 0, 2, 2, 1, 0], [3, 0, 2, 4, 1, 0])
    add("Am/E", [0, 0, 2, 2, 1, 0], [0, 0, 2, 3, 1, 0])
    add("Em/D", [-1, -1, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0])
    add("Em/B", [-1, 2, 2, 0, 0, 0], [0, 2, 3, 0, 0, 0])
    add("Em/G", [3, 2, 2, 0, 0, 0], [3, 1, 2, 0, 0, 0])
    add("F/C", [-1, 3, 3, 2, 1, 1], [0, 3, 4, 2, 1, 1], barre=Barre(fret=1, from_string=4, to_string_index=5))
    return table


class GuitarShapes:
    """Built-in guitar voicing table and E/A-shape barre generator."""

    _open_table: dict = {}

    @staticmethod
    def all_open_chords() -> list:
        """Every (Chord, GuitarShape) entry of the built-in open-position table."""
        return list(GuitarShapes._open_table.values())

    @staticmethod
    def shape_for(chord: Chord, prefer_open: bool = True) -> GuitarShape | None:
        """A shape for `chord`: the open voicing when `prefer_open` and known, else the lowest E/A-shape
        movable voicing; None only for unsupported exotic chords."""
        key = _voicing_key(chord)
        if prefer_open:
            found = GuitarShapes._open_table.get(key)
            if found is not None:
                return found[1]
        if chord.bass is not None:
            slash = GuitarShapes._slash_fallback(chord, prefer_open=prefer_open)
            if slash is not None:
                return slash
            base = Chord(root=chord.root, quality=chord.quality, extensions=chord.extensions)
            plain = GuitarShapes.shape_for(base, prefer_open=prefer_open)
            if plain is None:
                return None
            if plain.bass_pitch_class == chord.bass.pitch_class:
                return plain
            return GuitarShape(frets=plain.frets, fingers=plain.fingers, base_fret=plain.base_fret,
                               barre=plain.barre, is_open=plain.is_open, bass_omitted=True)
        movable = GuitarShapes._movable_shape(chord)
        if movable is not None:
            return movable
        found = GuitarShapes._open_table.get(key)
        if found is not None:
            return found[1]
        return None

    @staticmethod
    def voicings_for(chord: Chord) -> list[tuple[str, GuitarShape]]:
        """Distinct playable guitar voicings for `chord` (Open + Barre), deduplicated by frets."""
        out: list[tuple[str, GuitarShape]] = []
        seen: set[tuple[int, ...]] = set()
        for label, prefer_open in (("Open", True), ("Barre", False)):
            shape = GuitarShapes.shape_for(chord, prefer_open=prefer_open)
            if shape is None:
                continue
            sig = tuple(shape.frets)
            if sig not in seen:
                seen.add(sig)
                out.append((label, shape))
        return out

    @staticmethod
    def _movable_shape(chord: Chord) -> GuitarShape | None:
        pc = chord.root.pitch_class
        fE = (pc - 4) % 12
        if fE <= 0:
            fE += 12
        fA = (pc - 9) % 12
        if fA <= 0:
            fA += 12
        exts = set(chord.extensions)
        q = chord.quality

        is_7sus4 = ((q == ChordQuality.suspended4 and len(exts) == 1 and "7" in exts)
                    or (q == ChordQuality.major and len(exts) == 2 and "7" in exts and "sus4" in exts))
        if is_7sus4:
            return (_e_barre(fE, [0, 2, 0, 2, 0, 0], [1, 3, 1, 4, 1, 1]) if fE <= fA
                    else _a_barre(fA, [-1, 0, 2, 0, 3, 0], [0, 1, 3, 1, 4, 1]))

        if q == ChordQuality.minor and len(exts) == 2 and "7" in exts and "b5" in exts:
            return _shape_at([-1, fA, fA + 1, fA, fA + 1, -1], [0, 1, 3, 2, 4, 0], barre=None)

        if q == ChordQuality.major and len(exts) == 2 and "7" in exts:
            if "b5" in exts:
                if fA <= fE:
                    return _shape_at([-1, fA, fA + 1, fA, fA + 2, -1], [0, 1, 3, 2, 4, 0])
                return _shape_at([fE, -1, fE, fE + 1, fE - 1, -1],
                                 [1, 0, 2, 3, 0, 0] if fE == 1 else [2, 0, 3, 4, 1, 0])
            if "#5" in exts:
                return _shape_at([fE, -1, fE, fE + 1, fE + 1, -1], [1, 0, 2, 3, 4, 0])

        if not exts:
            if q == ChordQuality.major:
                return (_e_barre(fE, [0, 2, 2, 1, 0, 0], [1, 3, 4, 2, 1, 1]) if fE <= fA
                        else _a_barre(fA, [-1, 0, 2, 2, 2, 0], [0, 1, 3, 3, 3, 1]))
            if q == ChordQuality.minor:
                return (_e_barre(fE, [0, 2, 2, 0, 0, 0], [1, 3, 4, 1, 1, 1]) if fE <= fA
                        else _a_barre(fA, [-1, 0, 2, 2, 1, 0], [0, 1, 3, 4, 2, 1]))
            if q == ChordQuality.suspended4:
                return (_e_barre(fE, [0, 2, 2, 2, 0, 0], [1, 2, 3, 4, 1, 1]) if fE <= fA
                        else _a_barre(fA, [-1, 0, 2, 2, 3, 0], [0, 1, 2, 3, 4, 1]))
            if q == ChordQuality.suspended2:
                return _a_barre(fA, [-1, 0, 2, 2, 0, 0], [0, 1, 3, 4, 1, 1])
            if q == ChordQuality.diminished:
                return (_shape_at([-1, fA, fA + 1, fA + 2, fA + 1, -1], [0, 1, 2, 4, 3, 0]) if fA <= fE
                        else _shape_at([fE, fE + 1, fE + 2, fE, -1, -1], [1, 2, 4, 1, 0, 0]))
            if q == ChordQuality.augmented:
                return (_shape_at([fE, fE + 3, fE + 2, fE + 1, fE + 1, -1], [1, 4, 3, 2, 2, 0]) if fE <= fA
                        else _shape_at([-1, fA, fA + 3, fA + 2, fA + 2, -1], [0, 1, 4, 2, 3, 0]))
            # power
            return (_shape_at([fE, fE + 2, fE + 2, -1, -1, -1], [1, 3, 4, 0, 0, 0]) if fE <= fA
                    else _shape_at([-1, fA, fA + 2, fA + 2, -1, -1], [0, 1, 3, 4, 0, 0]))

        if len(exts) == 1:
            ext = next(iter(exts))
            if ext == "7":
                if q == ChordQuality.major:
                    return (_e_barre(fE, [0, 2, 0, 1, 0, 0], [1, 3, 1, 2, 1, 1]) if fE <= fA
                            else _a_barre(fA, [-1, 0, 2, 0, 2, 0], [0, 1, 3, 1, 4, 1]))
                if q == ChordQuality.minor:
                    return (_e_barre(fE, [0, 2, 0, 0, 0, 0], [1, 3, 1, 1, 1, 1]) if fE <= fA
                            else _a_barre(fA, [-1, 0, 2, 0, 1, 0], [0, 1, 3, 1, 2, 1]))
                if q == ChordQuality.diminished:
                    fD = (pc - 2) % 12
                    return _shape_at([-1, -1, fD, fD + 1, fD, fD + 1], [0, 0, 1, 3, 2, 4])
            if ext == "maj7":
                if q == ChordQuality.major:
                    if fA <= 7:
                        return _a_barre(fA, [-1, 0, 2, 1, 2, 0], [0, 1, 3, 2, 4, 1])
                    return _shape_at([fE, fE + 2, fE + 1, fE + 1, fE, -1], [1, 4, 2, 3, 1, 0],
                                     barre=Barre(fret=fE, from_string=0, to_string_index=4))
                if q == ChordQuality.minor:
                    return _a_barre(fA, [-1, 0, 2, 1, 1, 0], [0, 1, 4, 2, 3, 1])
            if ext == "6":
                if q == ChordQuality.major:
                    return _e_barre(fE, [0, 2, 2, 1, 2, 0], [1, 2, 3, 1, 4, 1])
                if q == ChordQuality.minor:
                    return _e_barre(fE, [0, 2, 2, 0, 2, 0], [1, 2, 3, 1, 4, 1])
            if ext == "9":
                if q == ChordQuality.major:
                    return _shape_at([-1, fA, fA - 1, fA, fA, fA], [0, 2, 1, 3, 3, 3],
                                     barre=Barre(fret=fA, from_string=3, to_string_index=5, finger=3))
                if q == ChordQuality.minor:
                    f = fA if fA >= 2 else fA + 12
                    return _shape_at([-1, f, f - 2, f, f, f], [0, 2, 1, 3, 3, 3],
                                     barre=Barre(fret=f, from_string=3, to_string_index=5, finger=3))
            if ext == "add9" and q == ChordQuality.major:
                return (_e_barre(fE, [0, 2, 4, 1, 0, 0], [1, 3, 4, 2, 1, 1]) if fE <= fA
                        else _a_barre(fA, [-1, 0, 2, 4, 2, 0], [0, 1, 2, 4, 3, 1]))

        reduced = chord.reduce()
        if reduced != chord:
            return GuitarShapes.shape_for(reduced, prefer_open=False)
        return None

    @staticmethod
    def _slash_fallback(chord: Chord, prefer_open: bool) -> GuitarShape | None:
        base = Chord(root=chord.root, quality=chord.quality, extensions=chord.extensions)
        want_bass = chord.bass.pitch_class
        base_shapes: list[GuitarShape] = []
        primary = GuitarShapes.shape_for(base, prefer_open=prefer_open)
        if primary is not None:
            base_shapes.append(primary)
        if prefer_open:
            movable = GuitarShapes._movable_shape(base)
            if movable is not None and movable not in base_shapes:
                base_shapes.append(movable)

        best = None
        best_rank = None
        essential = chord.essential_pitch_classes
        allowed = chord.pitch_classes
        for base_shape in base_shapes:
            if base_shape.bass_pitch_class == want_bass:
                return base_shape
            for s in (0, 1, 2):
                raw_f = (want_bass - standard_tuning[s]) % 12
                fret_options = [raw_f] + ([raw_f + 12] if raw_f > 0 and raw_f + 12 <= 15 else [])
                for f in fret_options:
                    frets = list(base_shape.frets)
                    for k in range(s):
                        frets[k] = -1
                    frets[s] = f
                    pos = [x for x in frets if x > 0]
                    next_min = min(pos) if pos else 0
                    next_max = max(pos) if pos else 0
                    span = next_max - next_min if pos else 0
                    if span > 3:
                        continue
                    sounding: set[int] = set()
                    actual_bass = None
                    for i in range(6):
                        if frets[i] >= 0:
                            p = (standard_tuning[i] + frets[i]) % 12
                            sounding.add(p)
                            if actual_bass is None:
                                actual_bass = p
                    if actual_bass != want_bass:
                        continue
                    if not essential <= sounding:
                        continue
                    if sounding - allowed:
                        continue
                    fingered = GuitarShapes._fingers_for_slash(base_shape, frets, bass_string=s)
                    if fingered is None:
                        continue
                    cand_fingers, cand_barre = fingered
                    candidate = _shape_at(frets, cand_fingers, barre=cand_barre)
                    unchanged_or_open = 0 if (f == 0 or f == base_shape.frets[s]) else 1
                    rank = (unchanged_or_open, span, next_max, s)
                    if best_rank is None or rank < best_rank:
                        best_rank = rank
                        best = candidate
            if best is not None:
                return best
        return None

    @staticmethod
    def _fingers_for_slash(base_shape: GuitarShape, frets: list, bass_string: int):
        f = frets[bass_string]
        if f == 0 or f == base_shape.frets[bass_string]:
            fingers = list(base_shape.fingers)
            for k in range(bass_string):
                fingers[k] = 0
            if f == 0:
                fingers[bass_string] = 0
            valid = True
            for i in range(6):
                if frets[i] > 0 and (fingers[i] < 1 or fingers[i] > 4):
                    valid = False
                    break
                if frets[i] <= 0 and fingers[i] != 0:
                    fingers[i] = 0
            if valid:
                barre = base_shape.barre
                if barre is not None:
                    frm = bass_string if barre.from_string < bass_string else barre.from_string
                    while frm <= barre.to_string_index and frets[frm] != barre.fret:
                        frm += 1
                    to = barre.to_string_index
                    while to >= frm and frets[to] != barre.fret:
                        to -= 1
                    blocked = False
                    for k in range(frm, to + 1):
                        if 0 <= frets[k] < barre.fret:
                            blocked = True
                            break
                    if not blocked and to > frm:
                        barre = Barre(fret=barre.fret, from_string=frm, to_string_index=to, finger=barre.finger)
                    else:
                        barre = None
                return fingers, barre
        return GuitarShapes._assign_fingers(frets)

    @staticmethod
    def _assign_fingers(frets: list):
        fretted = [(s, frets[s]) for s in range(6) if frets[s] > 0]
        fingers = [0] * 6
        if not fretted:
            return fingers, None
        if len(fretted) <= 4:
            fretted.sort(key=lambda e: (e[1], e[0]))
            for i, (s, _) in enumerate(fretted):
                fingers[s] = i + 1
            return fingers, None
        min_fret = min(e[1] for e in fretted)
        at_min = [e[0] for e in fretted if e[1] == min_fret]
        above_min = [e for e in fretted if e[1] > min_fret]
        if len(at_min) < 2 or len(above_min) > 3:
            return None
        first_min, last_min = at_min[0], at_min[-1]
        for s in range(first_min, last_min + 1):
            if frets[s] == 0:
                return None
        for s in at_min:
            fingers[s] = 1
        above_min.sort(key=lambda e: (e[1], e[0]))
        for i, (s, _) in enumerate(above_min):
            fingers[s] = i + 2
        return fingers, Barre(fret=min_fret, from_string=first_min, to_string_index=last_min)


GuitarShapes._open_table = _build_open_table()
