"""Music theory primitives for guitar chords: notes, keys, chord parsing, spelling,
transposition, reduction and pitch-class computation (port of theory.dart).

Errors: Dart's FormatException / ArgumentError / RangeError are all ``ValueError`` here.
"""

from __future__ import annotations

import enum
import re

__all__ = ["NoteNaming", "Note", "KeyMode", "MusicalKey", "ChordQuality", "Chord"]


class NoteNaming(enum.Enum):
    """Display convention for note names."""
    standard = "standard"   # C D E F G A B
    german = "german"       # C D E F G A B (= Bb) H (= B natural)
    solfege = "solfege"     # Do Re Mi Fa Sol La Si


_SHARP_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_FLAT_NAMES = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"]
_SOLFEGE_SHARP = ["Do", "Do#", "Re", "Re#", "Mi", "Fa", "Fa#", "Sol", "Sol#", "La", "La#", "Si"]
_SOLFEGE_FLAT = ["Do", "Reb", "Re", "Mib", "Mi", "Fa", "Solb", "Sol", "Lab", "La", "Sib", "Si"]
_GERMAN_SHARP = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "H"]
_GERMAN_FLAT = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "B", "H"]

_NATURAL_PITCH_CLASSES = frozenset({0, 2, 4, 5, 7, 9, 11})

_LETTER_PITCH_CLASS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def _mod12(n: int) -> int:
    return n % 12


class Note:
    """A pitch class (0 = C .. 11 = B) with a sharp/flat spelling preference."""

    __slots__ = ("pitch_class", "prefer_flat")

    def __init__(self, pitch_class: int, prefer_flat: bool = False):
        pc = _mod12(int(pitch_class))
        object.__setattr__(self, "pitch_class", pc)
        object.__setattr__(self, "prefer_flat", False if pc in _NATURAL_PITCH_CLASSES else bool(prefer_flat))

    def __setattr__(self, name, value):
        raise AttributeError("Note is immutable")

    @classmethod
    def parse(cls, input: str, naming: NoteNaming = NoteNaming.standard) -> "Note":
        parsed = cls.try_parse(input, naming=naming)
        if parsed is None:
            raise ValueError(f'Invalid note: "{input}"')
        return parsed

    @staticmethod
    def try_parse(input: str, naming: NoteNaming = NoteNaming.standard) -> "Note | None":
        """Parses `C`, `F#`, `Bb`, `F♯`, `B♭`, `Cb`, `E#` or German `H` (B means Bb only in German naming)."""
        if not isinstance(input, str):
            return None
        s = input.strip()
        if not s or len(s) > 3:
            return None
        letter = s[0].upper()
        default_flat = False
        if letter == "H":
            base = 11
        elif letter == "B" and naming == NoteNaming.german:
            base = 10
            default_flat = True
        else:
            base = _LETTER_PITCH_CLASS.get(letter)
        if base is None:
            return None
        if len(s) == 1:
            return Note(base, prefer_flat=default_flat)
        pc = base
        saw_flat = False
        saw_sharp = False
        for ch in s[1:]:
            if ch in ("#", "♯"):
                if saw_flat:
                    return None
                pc += 1
                saw_sharp = True
            elif ch in ("b", "♭"):
                if saw_sharp:
                    return None
                pc -= 1
                saw_flat = True
            else:
                return None
        return Note(pc, prefer_flat=saw_flat or (default_flat and not saw_sharp))

    @property
    def semitone(self) -> int:
        return self.pitch_class

    @property
    def name(self) -> str:
        """Canonical standard spelling (e.g. `F#`, `Bb`, `C`)."""
        return self.spell()

    def spell(self, prefer_flat: bool | None = None, naming: NoteNaming = NoteNaming.standard) -> str:
        flat = self.prefer_flat if prefer_flat is None else prefer_flat
        if naming == NoteNaming.german:
            return _GERMAN_FLAT[self.pitch_class] if flat else _GERMAN_SHARP[self.pitch_class]
        if naming == NoteNaming.solfege:
            return _SOLFEGE_FLAT[self.pitch_class] if flat else _SOLFEGE_SHARP[self.pitch_class]
        return _FLAT_NAMES[self.pitch_class] if flat else _SHARP_NAMES[self.pitch_class]

    def transpose(self, semitones: int, prefer_flat: bool | None = None) -> "Note":
        if semitones == 0 and prefer_flat is None:
            return self
        return Note(self.pitch_class + semitones, prefer_flat=self.prefer_flat if prefer_flat is None else prefer_flat)

    def interval_to(self, other: "Note") -> int:
        return _mod12(other.pitch_class - self.pitch_class)

    def is_enharmonic(self, other: "Note") -> bool:
        return self.pitch_class == other.pitch_class

    def __str__(self) -> str:
        return self.name

    def __repr__(self) -> str:
        return f"Note({self.name!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, Note) and self.pitch_class == other.pitch_class and self.prefer_flat == other.prefer_flat

    def __hash__(self) -> int:
        return hash((self.pitch_class, self.prefer_flat))


class KeyMode(enum.Enum):
    major = "major"
    minor = "minor"


def _canonical_key_prefers_flats(pc: int, mode: KeyMode) -> bool:
    if mode == KeyMode.major:
        return pc in (1, 3, 5, 8, 10)
    return pc in (0, 2, 3, 5, 7, 10)


_KEY_PATTERN = re.compile(r"([A-Ha-h][#♯b♭]?)\s*(major|maj|minor|min|m)?", re.IGNORECASE)


class MusicalKey:
    """A key (root note + major/minor mode) used for key signatures and spelling."""

    __slots__ = ("root", "mode")

    def __init__(self, root: Note, mode: KeyMode = KeyMode.major):
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "mode", mode)

    def __setattr__(self, name, value):
        raise AttributeError("MusicalKey is immutable")

    @classmethod
    def canonical(cls, pitch_class: int, mode: KeyMode = KeyMode.major) -> "MusicalKey":
        pc = _mod12(pitch_class)
        return MusicalKey(Note(pc, prefer_flat=_canonical_key_prefers_flats(pc, mode)), mode)

    @classmethod
    def parse(cls, input: str, naming: NoteNaming = NoteNaming.standard) -> "MusicalKey":
        parsed = cls.try_parse(input, naming=naming)
        if parsed is None:
            raise ValueError(f'Invalid musical key: "{input}"')
        return parsed

    @staticmethod
    def try_parse(input: str, naming: NoteNaming = NoteNaming.standard) -> "MusicalKey | None":
        """Parses `G`, `Em`, `F#m`, `Bb major`, `D minor`, `C# min`, `CM`."""
        if not isinstance(input, str):
            return None
        s = input.strip()
        if not s:
            return None
        m = _KEY_PATTERN.fullmatch(s)
        if m is None:
            return None
        root = Note.try_parse(m.group(1), naming=naming)
        if root is None:
            return None
        mode_raw = m.group(2)
        if mode_raw in (None, "", "M"):
            mode = KeyMode.major
        elif mode_raw == "m":
            mode = KeyMode.minor
        else:
            low = mode_raw.lower()
            if low in ("major", "maj"):
                mode = KeyMode.major
            elif low in ("minor", "min"):
                mode = KeyMode.minor
            else:
                return None
        return MusicalKey(root, mode)

    @property
    def prefers_flats(self) -> bool:
        root = self.root
        if self.mode == KeyMode.major:
            if root.pitch_class == 6:
                return root.prefer_flat
            return root.prefer_flat or root.pitch_class == 5
        if root.pitch_class in (3, 8):
            return root.prefer_flat
        return root.prefer_flat or root.pitch_class in (0, 2, 5, 7)

    def transpose(self, semitones: int) -> "MusicalKey":
        if semitones == 0:
            return self
        return MusicalKey.canonical(self.root.pitch_class + semitones, self.mode)

    def spell(self, naming: NoteNaming = NoteNaming.standard) -> str:
        return f"{self.root.spell(naming=naming)}{'m' if self.mode == KeyMode.minor else ''}"

    def to_json(self) -> dict:
        return {"root": self.root.name, "mode": self.mode.value}

    @classmethod
    def from_json(cls, json) -> "MusicalKey":
        if isinstance(json, str):
            return MusicalKey.parse(json)
        if isinstance(json, dict):
            root_str = json.get("root")
            mode_str = json.get("mode")
            if not isinstance(root_str, str):
                raise ValueError('Key JSON missing "root"')
            root = Note.parse(root_str)
            if mode_str is None or mode_str == "major":
                mode = KeyMode.major
            elif mode_str == "minor":
                mode = KeyMode.minor
            else:
                raise ValueError(f"Invalid key mode: {mode_str}")
            return MusicalKey(root, mode)
        raise ValueError(f"Invalid key JSON: {json}")

    def __str__(self) -> str:
        return f"{self.root.name}{'m' if self.mode == KeyMode.minor else ''}"

    def __repr__(self) -> str:
        return f"MusicalKey({str(self)!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, MusicalKey) and self.root == other.root and self.mode == other.mode

    def __hash__(self) -> int:
        return hash((self.root, self.mode))


class ChordQuality(enum.Enum):
    major = "major"
    minor = "minor"
    diminished = "diminished"
    augmented = "augmented"
    suspended2 = "suspended2"
    suspended4 = "suspended4"
    power = "power"


_NUM_EXT = re.compile(r"(7|9|11|13)")
_MAJ_EXT = re.compile(r"(?:maj|Maj|MAJ|M|Δ)(7|9|11|13)")
_ADD_EXT = re.compile(r"add(2|4|6|9|11|13)")
_SUS_EXT = re.compile(r"sus(2|4)?")
_ALT_EXT = re.compile(r"([b♭\-+#♯])(5|9|11|13)")
_DEG_EXT = re.compile(r"(13|11|9|7|6|2|4)")


def _add_name(deg: str) -> str:
    return "add9" if deg == "2" else ("add11" if deg == "4" else f"add{deg}")


def _alt_name(acc: str, deg: str) -> str:
    return f"{'#' if acc in ('#', '♯', '+') else 'b'}{deg}"


class Chord:
    """Canonical chord: `root`, `quality`, `extensions` (tuple), optional slash `bass`."""

    __slots__ = ("root", "quality", "extensions", "bass")

    def __init__(self, root: Note, quality: ChordQuality = ChordQuality.major, extensions=(), bass: Note | None = None):
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "quality", quality)
        object.__setattr__(self, "extensions", tuple(extensions))
        object.__setattr__(self, "bass", bass)

    def __setattr__(self, name, value):
        raise AttributeError("Chord is immutable")

    @classmethod
    def parse(cls, input: str, naming: NoteNaming = NoteNaming.standard) -> "Chord":
        parsed = cls.try_parse(input, naming=naming)
        if parsed is None:
            raise ValueError(f'Invalid chord: "{input}"')
        return parsed

    @staticmethod
    def try_parse(input: str, naming: NoteNaming = NoteNaming.standard) -> "Chord | None":
        """Parses `C`, `Am`, `F#m7/C#`, `Cmaj7`, `G7sus4`, `Bbm7b5`, `Dadd9`, `E5`, `C6/9`, `C°7`, `D/F#`, `CmMaj7`, `C7-5`, `Hm`."""
        if not isinstance(input, str):
            return None
        raw = input.strip()
        if not raw or len(raw) > 24:
            return None

        body = raw
        bass = None
        slash = raw.rfind("/")
        if 0 < slash < len(raw) - 1:
            bass_note = Note.try_parse(raw[slash + 1:], naming=naming)
            if bass_note is not None:
                bass = bass_note
                body = raw[:slash]

        if not body:
            return None
        first = body[0]
        if first not in _LETTER_PITCH_CLASS and first != "H":
            return None
        pos = 1
        if pos < len(body) and body[pos] in ("#", "♯", "b", "♭"):
            pos += 1
        root = Note.try_parse(body[:pos], naming=naming)
        if root is None:
            return None
        rest = body[pos:]
        if not rest:
            return Chord(root=root, bass=bass)

        quality = ChordQuality.major
        exts: list[str] = []
        i = 0

        def eat(lit: str) -> bool:
            nonlocal i
            if i + len(lit) > len(rest):
                return False
            if rest[i:i + len(lit)] == lit:
                i += len(lit)
                return True
            return False

        if eat("dim") or eat("°") or eat("o"):
            quality = ChordQuality.diminished
        elif eat("ø"):
            quality = ChordQuality.minor
            exts.extend(["7", "b5"])
            eat("7")
        elif eat("aug") or eat("+"):
            quality = ChordQuality.augmented
        elif eat("maj") or eat("Maj") or eat("MAJ") or eat("Δ"):
            num = _NUM_EXT.match(rest, i)
            if num is not None:
                exts.append(f"maj{num.group(1)}")
                i += len(num.group(1))
            elif rest[i - 1:i] == "Δ":
                exts.append("maj7")
        elif rest.startswith("M", i):
            i += 1
            num = _NUM_EXT.match(rest, i)
            if num is not None:
                exts.append(f"maj{num.group(1)}")
                i += len(num.group(1))
        elif eat("min") or eat("m") or eat("-"):
            quality = ChordQuality.minor
        elif eat("sus2"):
            quality = ChordQuality.suspended2
        elif eat("sus4"):
            quality = ChordQuality.suspended4
        elif eat("sus"):
            quality = ChordQuality.suspended4
        elif rest == "5":
            quality = ChordQuality.power
            i = 1

        while i < len(rest):
            sub = rest[i:]
            if sub.startswith("("):
                close = sub.find(")")
                if close <= 1:
                    return None
                parsed_inner = Chord._parse_extension_token(sub[1:close], quality, exts)
                if parsed_inner is None:
                    return None
                quality = parsed_inner
                i += close + 1
                continue
            if sub.startswith("6/9"):
                exts.append("6/9")
                i += 3
                continue
            m = _MAJ_EXT.match(sub)
            if m is not None:
                exts.append(f"maj{m.group(1)}")
                i += len(m.group(0))
                continue
            m = _ADD_EXT.match(sub)
            if m is not None:
                exts.append(_add_name(m.group(1)))
                i += len(m.group(0))
                continue
            m = _SUS_EXT.match(sub)
            if m is not None:
                which = m.group(1) or "4"
                if quality == ChordQuality.major and not exts:
                    quality = ChordQuality.suspended2 if which == "2" else ChordQuality.suspended4
                else:
                    exts.append(f"sus{which}")
                i += len(m.group(0))
                continue
            m = _ALT_EXT.match(sub)
            if m is not None:
                exts.append(_alt_name(m.group(1), m.group(2)))
                i += len(m.group(0))
                continue
            m = _DEG_EXT.match(sub)
            if m is not None:
                d = m.group(1)
                if d == "2":
                    exts.append("add9")
                elif d == "4":
                    exts.append("add11")
                else:
                    exts.append(d)
                i += len(d)
                continue
            if sub.startswith("+"):
                exts.append("#5")
                i += 1
                continue
            return None

        unique: list[str] = []
        for e in exts:
            if e not in unique:
                unique.append(e)
        return Chord(root=root, quality=quality, extensions=unique, bass=bass)

    @staticmethod
    def _parse_extension_token(inner: str, quality: ChordQuality, exts: list) -> ChordQuality | None:
        m = _MAJ_EXT.fullmatch(inner)
        if m is not None:
            exts.append(f"maj{m.group(1)}")
            return quality
        m = _ADD_EXT.fullmatch(inner)
        if m is not None:
            exts.append(_add_name(m.group(1)))
            return quality
        m = _ALT_EXT.fullmatch(inner)
        if m is not None:
            exts.append(_alt_name(m.group(1), m.group(2)))
            return quality
        m = _SUS_EXT.fullmatch(inner)
        if m is not None:
            exts.append(f"sus{m.group(1) or '4'}")
            return quality
        return None

    @property
    def pitch_classes(self) -> set[int]:
        """All pitch classes of this chord (including a slash bass)."""
        q = self.quality
        base = {
            ChordQuality.major: [0, 4, 7],
            ChordQuality.minor: [0, 3, 7],
            ChordQuality.diminished: [0, 3, 6],
            ChordQuality.augmented: [0, 4, 8],
            ChordQuality.suspended2: [0, 2, 7],
            ChordQuality.suspended4: [0, 5, 7],
            ChordQuality.power: [0, 7],
        }[q]
        iv: set[int] = set(base)
        for ext in self.extensions:
            if ext in ("6", "add6"):
                iv.add(9)
            elif ext == "6/9":
                iv.update((9, 2))
            elif ext == "7":
                iv.add(9 if q == ChordQuality.diminished else 10)
            elif ext == "maj7":
                iv.add(11)
            elif ext == "9":
                if 11 not in iv:
                    iv.add(10)
                iv.add(2)
            elif ext == "maj9":
                iv.update((11, 2))
            elif ext == "11":
                if 11 not in iv:
                    iv.add(10)
                iv.update((2, 5))
            elif ext == "maj11":
                iv.update((11, 2, 5))
            elif ext == "13":
                if 11 not in iv:
                    iv.add(10)
                iv.update((2, 5, 9))
            elif ext == "maj13":
                iv.update((11, 2, 5, 9))
            elif ext == "add9":
                iv.add(2)
            elif ext == "add11":
                iv.add(5)
            elif ext == "add13":
                iv.add(9)
            elif ext == "b5":
                iv.discard(7)
                iv.add(6)
            elif ext == "#5":
                iv.discard(7)
                iv.add(8)
            elif ext == "b9":
                iv.add(1)
            elif ext == "#9":
                iv.add(3)
            elif ext == "#11":
                iv.add(6)
            elif ext == "b13":
                iv.add(8)
            elif ext == "sus4":
                iv.discard(4)
                iv.discard(3)
                iv.add(5)
            elif ext == "sus2":
                iv.discard(4)
                iv.discard(3)
                iv.add(2)
        pcs = {_mod12(self.root.pitch_class + x) for x in iv}
        if self.bass is not None:
            pcs.add(self.bass.pitch_class)
        return pcs

    @property
    def essential_pitch_classes(self) -> set[int]:
        """Pitch classes that define the chord (an unaltered 5th of a 4+ tone chord is optional)."""
        all_pcs = self.pitch_classes
        fifth = _mod12(self.root.pitch_class + 7)
        has_unaltered_fifth = (
            len(all_pcs) >= 4
            and fifth in all_pcs
            and self.quality != ChordQuality.power
            and "b5" not in self.extensions
            and "#5" not in self.extensions
            and (self.bass.pitch_class if self.bass is not None else None) != fifth
        )
        if not has_unaltered_fifth:
            return all_pcs
        return all_pcs - {fifth}

    def transpose(self, semitones: int, key: MusicalKey | None = None, prefer_flat: bool | None = None) -> "Chord":
        if semitones == 0 and key is None and prefer_flat is None:
            return self
        new_root_pc = _mod12(self.root.pitch_class + semitones)
        if prefer_flat is not None:
            use_flat_root = prefer_flat
        elif key is not None:
            use_flat_root = Chord._prefer_flat_for_root_in_key(new_root_pc, self.quality, self.extensions, key)
        else:
            mode = KeyMode.minor if self.quality in (ChordQuality.minor, ChordQuality.diminished) else KeyMode.major
            use_flat_root = _canonical_key_prefers_flats(new_root_pc, mode)
        new_root = Note(new_root_pc, prefer_flat=use_flat_root)
        new_bass = None
        if self.bass is not None:
            new_bass_pc = _mod12(self.bass.pitch_class + semitones)
            use_flat_bass = prefer_flat if prefer_flat is not None else Chord._prefer_flat_for_bass(
                new_bass_pc, new_root, self.quality, self.extensions, key)
            new_bass = Note(new_bass_pc, prefer_flat=use_flat_bass)
        return Chord(root=new_root, quality=self.quality, extensions=self.extensions, bass=new_bass)

    @staticmethod
    def _prefer_flat_for_root_in_key(root_pc: int, quality: ChordQuality, extensions, key: MusicalKey) -> bool:
        if root_pc in _NATURAL_PITCH_CLASSES:
            return False
        interval = _mod12(root_pc - key.root.pitch_class)
        is_dim_or_half_dim = quality == ChordQuality.diminished or (quality == ChordQuality.minor and "b5" in extensions)
        if key.mode == KeyMode.major:
            if interval in (0, 2, 4, 5, 7, 9, 11):
                return key.prefers_flats
            if interval in (1, 3, 8):
                return not is_dim_or_half_dim
            if interval == 6:
                return False
            if interval == 10:
                return True
            return key.prefers_flats
        if interval in (0, 2, 3, 5, 7, 8, 10):
            return key.prefers_flats
        if interval in (11, 9, 4):
            return False
        if interval == 6:
            return False if is_dim_or_half_dim else key.prefers_flats
        if interval == 1:
            return not is_dim_or_half_dim
        return key.prefers_flats

    @staticmethod
    def _prefer_flat_for_bass(bass_pc: int, spelled_root: Note, quality: ChordQuality, extensions,
                              key: MusicalKey | None) -> bool:
        if bass_pc in _NATURAL_PITCH_CLASSES:
            return False
        bass_interval = _mod12(bass_pc - spelled_root.pitch_class)
        root_is_sharp_accidental = spelled_root.pitch_class not in _NATURAL_PITCH_CLASSES and not spelled_root.prefer_flat
        if bass_interval == 4:
            return spelled_root.prefer_flat
        if bass_interval == 3:
            return not root_is_sharp_accidental
        if bass_interval == 7:
            return spelled_root.prefer_flat
        if bass_interval == 5:
            return not root_is_sharp_accidental
        if bass_interval == 10:
            return not root_is_sharp_accidental
        if bass_interval == 11:
            return False
        if bass_interval == 2:
            return spelled_root.prefer_flat
        if bass_interval == 6:
            if quality == ChordQuality.diminished or "b5" in extensions:
                return not root_is_sharp_accidental
            return Chord._prefer_flat_for_root_in_key(bass_pc, ChordQuality.major, (), key) if key is not None else False
        if key is not None:
            return Chord._prefer_flat_for_root_in_key(bass_pc, ChordQuality.major, (), key)
        if bass_interval == 8:
            return quality != ChordQuality.augmented
        if bass_interval == 1:
            return True
        return spelled_root.prefer_flat

    def reduce(self) -> "Chord":
        """Beginner reduction (Cmaj7→C, Gsus4→G, Em7→Em, Cm7b5→Cdim, D/F#→D, G9→G7)."""
        q = self.quality
        if q in (ChordQuality.suspended2, ChordQuality.suspended4):
            q = ChordQuality.major
        elif q == ChordQuality.minor and "b5" in self.extensions:
            q = ChordQuality.diminished
        reduced: list[str] = []
        if q == ChordQuality.major and any(e in self.extensions for e in ("7", "9", "11", "13")):
            reduced.append("7")
        return Chord(root=self.root, quality=q, extensions=reduced)

    def spell(self, naming: NoteNaming = NoteNaming.standard) -> str:
        parts = [self.root.spell(naming=naming)]
        parts.append({
            ChordQuality.major: "",
            ChordQuality.minor: "m",
            ChordQuality.diminished: "dim",
            ChordQuality.augmented: "aug",
            ChordQuality.suspended2: "sus2",
            ChordQuality.suspended4: "sus4",
            ChordQuality.power: "5",
        }[self.quality])
        parts.extend(self.extensions)
        if self.bass is not None:
            parts.append("/")
            parts.append(self.bass.spell(naming=naming))
        return "".join(parts)

    def __str__(self) -> str:
        return self.spell()

    def __repr__(self) -> str:
        return f"Chord({self.spell()!r})"

    def __eq__(self, other) -> bool:
        if self is other:
            return True
        if not isinstance(other, Chord):
            return False
        return (self.root == other.root and self.quality == other.quality and self.bass == other.bass
                and self.extensions == other.extensions)

    def __hash__(self) -> int:
        return hash((self.root, self.quality, self.extensions, self.bass))
