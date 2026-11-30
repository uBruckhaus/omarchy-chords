"""Chord sheet parsers, writers and format detection (port of formats.dart):

- ChordPro (``{title: ...}``, ``{sov}``, ``[G]inline`` chords)
- ChordsOverLyrics (chord line above lyric line, common on guitar sites)
- detect_format / parse_sheet

Chord offsets count user-perceived characters (grapheme clusters), as in the original.
"""

from __future__ import annotations

import enum
import math
import re
from decimal import ROUND_HALF_UP, Decimal

from chords.song import ChordPlacement, SectionKind, Song, SongLine, SongSection, TimeSignature
from chords.theory import Chord, MusicalKey, NoteNaming

__all__ = ["SheetFormat", "detect_format", "parse_sheet", "ChordPro", "ChordsOverLyrics", "split_graphemes",
           "grapheme_count"]


class SheetFormat(enum.Enum):
    """Recognized chord sheet text formats (``value`` = the Dart enum name)."""

    chord_pro = "chordPro"
    chords_over_lyrics = "chordsOverLyrics"
    plain_text = "plainText"


_directive_line = re.compile(r"^\s*\{([a-zA-Z_]+)(?:(?:\s*:\s*|\s+)(.*?))?\s*\}\s*$")
_inline_bracket = re.compile(r"\[([^\[\]]+)\]")
_section_bracket_line = re.compile(r"^\s*\[([^\[\]]+)\]\s*$")
_section_colon_line = re.compile(
    r"^\s*(Intro|Outro|Verse(?:\s+[0-9]+)?|Chorus(?:\s+[0-9]+)?|Pre-?Chorus(?:\s+[0-9]+)?|Bridge(?:\s+[0-9]+)?"
    r"|Solo|Instrumental|Interlude|Refrain|Ending)\s*:?\s*$",
    re.IGNORECASE,
)
_label_attr_double = re.compile(r'(?:^|\s)label\s*=\s*"([^"]*)"', re.IGNORECASE)
_label_attr_single = re.compile(r"(?:^|\s)label\s*=\s*'([^']*)'", re.IGNORECASE)

_known_chord_pro_directives = frozenset({
    "title", "t", "artist", "a", "subtitle", "st", "key", "capo", "tempo", "time", "time_signature",
    "comment", "c", "comment_italic",
    "ci", "comment_box", "cb", "start_of_verse", "sov", "end_of_verse", "eov", "start_of_chorus", "soc",
    "end_of_chorus", "eoc", "start_of_bridge", "sob", "end_of_bridge", "eob", "start_of_tab", "sot",
    "end_of_tab", "eot", "start_of_grid", "sog", "end_of_grid", "eog", "start_of_part", "sop", "end_of_part",
    "eop", "start_of_intro", "end_of_intro", "start_of_outro", "end_of_outro", "start_of_solo", "end_of_solo",
    "start_of_pre_chorus", "end_of_pre_chorus", "define", "chord",
})

_INT_TEXT = re.compile(r"[+-]?[0-9]+")
_DOUBLE_TEXT = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _try_int(text: str) -> int | None:
    """Dart ``int.tryParse`` for decimal text."""
    return int(text) if _INT_TEXT.fullmatch(text) else None


def _try_double(text: str) -> float | None:
    """Dart ``double.tryParse`` (finite decimal numbers only)."""
    if not _DOUBLE_TEXT.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) else None


def _sanitize_directive_value(value: str) -> str:
    """So a directive value cannot break out of ``{...}`` or inject new directive lines."""
    return re.sub(r"[{}]", "", re.sub(r"[\r\n]+", " ", value)).strip()


def _extract_section_label(raw_value: str, fallback: str) -> str:
    """Section label from ChordPro 5 (``Verse 1``) or ChordPro 6 attribute syntax (``label="Verse 1"``)."""
    trimmed = raw_value.strip()
    if not trimmed:
        return fallback
    dq = _label_attr_double.search(trimmed)
    if dq:
        v = dq.group(1).strip()
        return v if v else fallback
    sq = _label_attr_single.search(trimmed)
    if sq:
        v = sq.group(1).strip()
        return v if v else fallback
    return trimmed


def _is_combining_mark(cp: int) -> bool:
    return (0x0300 <= cp <= 0x036F or 0x1AB0 <= cp <= 0x1AFF or 0x1DC0 <= cp <= 0x1DFF
            or 0x20D0 <= cp <= 0x20FF or 0xFE20 <= cp <= 0xFE2F or 0xFE00 <= cp <= 0xFE0F
            or 0xE0100 <= cp <= 0xE01EF or 0x1F3FB <= cp <= 0x1F3FF or cp == 0x20E3)


def _is_regional_indicator(cp: int) -> bool:
    return 0x1F1E6 <= cp <= 0x1F1FF


def split_graphemes(text: str) -> list[str]:
    """Splits ``text`` into user-perceived characters without splitting combining marks, skin-tone
    modifiers, flags or ZWJ emoji."""
    if not text:
        return []
    clusters = []
    n = len(text)
    i = 0
    while i < n:
        first = text[i]
        buf = [first]
        i += 1
        if _is_regional_indicator(ord(first)) and i < n and _is_regional_indicator(ord(text[i])):
            buf.append(text[i])
            i += 1
        while i < n:
            nxt = ord(text[i])
            if _is_combining_mark(nxt):
                buf.append(text[i])
                i += 1
            elif nxt == 0x200D and i + 1 < n:
                buf.append(text[i])
                buf.append(text[i + 1])
                i += 2
            else:
                break
        clusters.append("".join(buf))
    return clusters


def grapheme_count(text: str) -> int:
    return len(split_graphemes(text))


_split_graphemes = split_graphemes
_grapheme_count = grapheme_count


def _split_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def detect_format(text: str, naming: NoteNaming = NoteNaming.standard) -> SheetFormat:
    """Whether ``text`` is ChordPro, chords-over-lyrics, or plain text."""
    lines = _split_lines(text)
    has_directive = False
    inline_chord_count = 0
    chord_line_count = 0
    for i, line in enumerate(lines):
        dm = _directive_line.match(line)
        if dm and dm.group(1).lower() in _known_chord_pro_directives:
            has_directive = True
            continue
        # Inline `[Chord]` inside a line (exclude standalone `[Chorus]` / `[Verse 1]` headers).
        sm = _section_bracket_line.match(line)
        if not sm:
            for m in _inline_bracket.finditer(line):
                if Chord.try_parse(m.group(1), naming=naming) is not None:
                    inline_chord_count += 1
        else:
            if Chord.try_parse(sm.group(1), naming=naming) is not None:
                inline_chord_count += 1
        next_line = lines[i + 1] if i + 1 < len(lines) else None
        if _is_chord_line(line, next_line=next_line, naming=naming):
            chord_line_count += 1
    if has_directive or inline_chord_count > 0:
        return SheetFormat.chord_pro
    if chord_line_count > 0:
        return SheetFormat.chords_over_lyrics
    return SheetFormat.plain_text


def parse_sheet(text: str, naming: NoteNaming = NoteNaming.standard) -> Song:
    """Parses ``text`` with the format detect_format finds."""
    if detect_format(text, naming=naming) == SheetFormat.chord_pro:
        return ChordPro.parse(text, naming=naming)
    return ChordsOverLyrics.parse(text, naming=naming)


def _standard_tuning() -> list[int]:
    from chords import tab
    return list(getattr(tab, "standard_guitar_tuning", None) or getattr(tab, "STANDARD_GUITAR_TUNING"))


def _dart_fixed1(t: float) -> str:
    """Dart ``toStringAsFixed(1)`` (half away from zero on the exact value)."""
    return str(Decimal(t).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


_START_TAGS = {
    "start_of_verse": (SectionKind.verse, "Verse"), "sov": (SectionKind.verse, "Verse"),
    "start_of_chorus": (SectionKind.chorus, "Chorus"), "soc": (SectionKind.chorus, "Chorus"),
    "start_of_bridge": (SectionKind.bridge, "Bridge"), "sob": (SectionKind.bridge, "Bridge"),
    "start_of_tab": (SectionKind.tab, "Tab"), "sot": (SectionKind.tab, "Tab"),
    "start_of_grid": (SectionKind.grid, "Grid"), "sog": (SectionKind.grid, "Grid"),
    "start_of_intro": (SectionKind.intro, "Intro"),
    "start_of_outro": (SectionKind.outro, "Outro"),
    "start_of_solo": (SectionKind.solo, "Solo"),
    "start_of_pre_chorus": (SectionKind.pre_chorus, "Pre-Chorus"),
}

_END_TAGS = frozenset({
    "end_of_verse", "eov", "end_of_chorus", "eoc", "end_of_bridge", "eob", "end_of_tab", "eot", "end_of_grid",
    "eog", "end_of_part", "eop", "end_of_intro", "end_of_outro", "end_of_solo", "end_of_pre_chorus",
})

_SECTION_TAGS = {
    SectionKind.verse: ("start_of_verse", "end_of_verse", "Verse", False),
    SectionKind.chorus: ("start_of_chorus", "end_of_chorus", "Chorus", False),
    SectionKind.bridge: ("start_of_bridge", "end_of_bridge", "Bridge", False),
    SectionKind.tab: ("start_of_tab", "end_of_tab", "Tab", False),
    SectionKind.grid: ("start_of_grid", "end_of_grid", "Grid", False),
    SectionKind.intro: ("start_of_part", "end_of_part", "Intro", True),
    SectionKind.outro: ("start_of_part", "end_of_part", "Outro", True),
    SectionKind.solo: ("start_of_part", "end_of_part", "Solo", True),
    SectionKind.pre_chorus: ("start_of_part", "end_of_part", "Pre-Chorus", True),
}


class ChordPro:
    """ChordPro format parser and writer (static methods only)."""

    @staticmethod
    def parse(text: str, naming: NoteNaming = NoteNaming.standard) -> Song:
        """Parses ChordPro ``text`` into a Song."""
        raw_lines = _split_lines(text)
        title = ""
        artist = ""
        subtitle_fallback = None
        key = None
        capo = 0
        tempo = None
        time_signature = None

        sections: list = []
        state = {"name": None, "kind": None, "lines": [], "explicit": False}

        def flush_section() -> None:
            lines = state["lines"]
            if not lines and not state["explicit"]:
                return
            # Trim trailing blank lines (e.g. final EOF newline in an unclosed section).
            while lines and lines[-1].is_empty:
                lines.pop()
            if not lines and not state["explicit"]:
                return
            sections.append(SongSection(name=state["name"] or "", kind=state["kind"] or SectionKind.other,
                                        lines=lines))
            state.update(name=None, kind=None, lines=[], explicit=False)

        for raw in raw_lines:
            trimmed = raw.strip()
            if trimmed.startswith("#"):
                continue
            dm = _directive_line.match(raw)
            if dm:
                name = dm.group(1).lower()
                value = (dm.group(2) or "").strip()
                if name in ("title", "t"):
                    title = value
                elif name in ("artist", "a"):
                    artist = value
                elif name in ("subtitle", "st"):
                    if subtitle_fallback is None:
                        subtitle_fallback = value
                elif name == "key":
                    parsed_key = MusicalKey.try_parse(value, naming=naming)
                    if parsed_key is not None:
                        key = parsed_key
                elif name == "capo":
                    parsed_capo = _try_int(value)
                    if parsed_capo is not None and 0 <= parsed_capo <= 12:
                        capo = parsed_capo
                elif name == "tempo":
                    parsed_tempo = _try_double(value)
                    if parsed_tempo is not None and parsed_tempo > 0:
                        tempo = parsed_tempo
                elif name in ("time", "time_signature"):
                    parsed_time = TimeSignature.try_parse(value)
                    if parsed_time is not None:
                        time_signature = parsed_time
                elif name in _START_TAGS:
                    flush_section()
                    kind, fallback = _START_TAGS[name]
                    state.update(explicit=True, kind=kind, name=_extract_section_label(value, fallback))
                elif name in ("start_of_part", "sop"):
                    flush_section()
                    label = _extract_section_label(value, "")
                    state.update(explicit=True, name=label, kind=SectionKind.from_name(label))
                elif name in _END_TAGS:
                    flush_section()
                elif name in ("comment", "c", "comment_italic", "ci", "comment_box", "cb"):
                    state["lines"].append(SongLine.make_comment(value))
                # unknown directives are ignored cleanly
                continue

            if not trimmed:
                if state["explicit"]:
                    if state["lines"]:
                        state["lines"].append(SongLine())
                elif state["lines"]:
                    flush_section()
                continue

            if state["kind"] == SectionKind.tab:
                state["lines"].append(SongLine(lyrics=raw))
            else:
                state["lines"].append(ChordPro._parse_chord_pro_line(raw, naming=naming))

        flush_section()
        if not artist and subtitle_fallback is not None:
            artist = subtitle_fallback
        return Song(title=title, artist=artist, key=key, capo=capo, tempo=tempo, sections=sections,
                    time_signature=time_signature)

    @staticmethod
    def _parse_chord_pro_line(raw: str, naming: NoteNaming = NoteNaming.standard) -> SongLine:
        lyrics: list[str] = []
        placements = []
        pos = 0
        column = 0
        for m in _inline_bracket.finditer(raw):
            if m.start() > pos:
                seg = raw[pos:m.start()]
                lyrics.append(seg)
                column += grapheme_count(seg)
            chord = Chord.try_parse(m.group(1), naming=naming)
            if chord is not None:
                placements.append(ChordPlacement(offset=column, chord=chord))
            else:
                raw_tok = m.group(0)
                lyrics.append(raw_tok)
                column += grapheme_count(raw_tok)
            pos = m.end()
        if pos < len(raw):
            lyrics.append(raw[pos:])
        lyric_str = "".join(lyrics)
        clean = "" if (not lyric_str.strip() and placements) else lyric_str
        return SongLine(lyrics=clean, chords=placements)

    @staticmethod
    def tab_section(notes, name: str = "Solo", tuning=None, bar_starts=(), max_line_width: int = 72) -> SongSection:
        """Formats ``notes`` (TabNote list) as a 6-string ASCII guitar tab section (SectionKind.tab).
        Out-of-range notes are skipped; no playable notes → a tab section with no lines."""
        tab_lines = ChordPro._format_tab_lines(notes, tuning=tuning if tuning is not None else _standard_tuning(),
                                               bar_starts=bar_starts, max_line_width=max_line_width)
        return SongSection(name=name, kind=SectionKind.tab, lines=[SongLine(lyrics=l) for l in tab_lines])

    @staticmethod
    def format_tab(notes, label: str = "Solo", tuning=None, bar_starts=(), max_line_width: int = 72) -> str:
        """``notes`` as a ChordPro ``{start_of_tab}…{end_of_tab}`` block, or '' without playable notes."""
        section = ChordPro.tab_section(notes, name=label, tuning=tuning, bar_starts=bar_starts,
                                       max_line_width=max_line_width)
        if not section.lines:
            return ""
        return ChordPro.write(Song(sections=[section]))

    @staticmethod
    def solo_tab_sections(melody, tuning=None, capo: int = 0, max_fret: int = 15, beginner: bool = True,
                          transpose: int = 0, simplify_tempo_bpm: float | None = None, bar_starts=(),
                          max_line_width: int = 72) -> list:
        """One SectionKind.tab section per non-empty solo section of ``melody`` (``transpose`` shifts the
        sounding pitches, -24..24; ``simplify_tempo_bpm`` runs TabMapper.simplify first)."""
        from chords.tab import TabMapper

        tuning = tuning if tuning is not None else _standard_tuning()
        mapped_sections = []
        for section in melody.solo_sections:
            section_notes = melody.notes_in(section)
            if not section_notes:
                continue
            if simplify_tempo_bpm is not None:
                section_notes = TabMapper.simplify(section_notes, tempo_bpm=simplify_tempo_bpm)
            if not section_notes:
                continue
            tab_notes = TabMapper.map(section_notes, tuning=tuning, capo=capo, max_fret=max_fret, beginner=beginner,
                                      transpose=transpose, drop_out_of_range=True)
            if tab_notes:
                mapped_sections.append(tab_notes)
        if not mapped_sections:
            return []
        single = len(mapped_sections) == 1
        return [
            ChordPro.tab_section(notes, name="Solo" if single else f"Solo {i + 1}", tuning=tuning,
                                 bar_starts=bar_starts, max_line_width=max_line_width)
            for i, notes in enumerate(mapped_sections)
        ]

    @staticmethod
    def write_solo_tabs(melody, tuning=None, capo: int = 0, max_fret: int = 15, beginner: bool = True,
                        transpose: int = 0, simplify_tempo_bpm: float | None = None, bar_starts=(),
                        max_line_width: int = 72) -> str:
        """All solo sections of ``melody`` as ChordPro tab blocks ('' when no solo has playable notes)."""
        sections = ChordPro.solo_tab_sections(melody, tuning=tuning, capo=capo, max_fret=max_fret, beginner=beginner,
                                              transpose=transpose, simplify_tempo_bpm=simplify_tempo_bpm,
                                              bar_starts=bar_starts, max_line_width=max_line_width)
        if not sections:
            return ""
        return ChordPro.write(Song(sections=sections))

    @staticmethod
    def write(song: Song, melody=None, melody_transpose: int | None = None, tuning=None, capo: int | None = None,
              max_fret: int = 15, beginner: bool = True, simplify_tempo_bpm: float | None = None, bar_starts=(),
              max_line_width: int = 72) -> str:
        """Serializes ``song`` to ChordPro.

        With ``melody``, appends one tab block per solo section; ``melody_transpose`` (the sheet's
        transpose offset relative to the melody, -24..24, or 0) is then required (ValueError otherwise).
        """
        if melody is not None and melody_transpose is None:
            raise ValueError("melody_transpose must be provided when melody is non-null (pass the sheet transpose "
                             "semitone offset relative to melody, or 0 if song is untransposed)")
        if melody_transpose is not None and (melody_transpose < -24 or melody_transpose > 24):
            raise ValueError(f"melody_transpose must be in -24..24: {melody_transpose}")
        extra = [] if melody is None else ChordPro.solo_tab_sections(
            melody, tuning=tuning, capo=capo if capo is not None else song.capo, max_fret=max_fret, beginner=beginner,
            transpose=melody_transpose, simplify_tempo_bpm=simplify_tempo_bpm, bar_starts=bar_starts,
            max_line_width=max_line_width)
        all_sections = list(song.sections) + list(extra)

        out: list[str] = []
        wrote_header = False

        def header(name: str, value: str) -> None:
            nonlocal wrote_header
            clean = _sanitize_directive_value(value)
            if not clean:
                return
            out.append(f"{{{name}: {clean}}}\n")
            wrote_header = True

        if song.title:
            header("title", song.title)
        if song.artist:
            header("artist", song.artist)
        if song.key is not None:
            header("key", str(song.key))
        if song.capo > 0:
            header("capo", f"{song.capo}")
        if song.tempo is not None and math.isfinite(song.tempo):
            t = song.tempo
            header("tempo", f"{int(t)}" if t == round(t) else _dart_fixed1(t))
        if song.time_signature is not None:
            header("time", song.time_signature.label)

        for s_idx, section in enumerate(all_sections):
            if wrote_header or s_idx > 0:
                out.append("\n")
            clean_name = _sanitize_directive_value(section.name)
            tags = _SECTION_TAGS.get(section.kind)
            if tags is not None:
                start_tag, end_tag, default_name, always_emit_label = tags
                label = clean_name if clean_name else default_name
                if always_emit_label or (clean_name and clean_name != default_name):
                    out.append(f"{{{start_tag}: {label}}}\n")
                else:
                    out.append(f"{{{start_tag}}}\n")
                for line in section.lines:
                    out.append(ChordPro._write_line(line) + "\n")
                out.append(f"{{{end_tag}}}\n")
            elif clean_name:
                out.append(f"{{start_of_part: {clean_name}}}\n")
                for line in section.lines:
                    out.append(ChordPro._write_line(line) + "\n")
                out.append("{end_of_part}\n")
            else:
                for line in section.lines:
                    out.append(ChordPro._write_line(line) + "\n")
        return "".join(out)

    @staticmethod
    def _format_tab_lines(notes, tuning, bar_starts, max_line_width: int) -> list[str]:
        from chords.tab import TabMapper

        labels = TabMapper.string_labels(tuning=tuning)
        if max_line_width < 16:
            raise ValueError(f"max_line_width must be >= 16: {max_line_width}")
        playable = [n for n in notes if n.is_playable]
        if not playable:
            return []
        playable.sort(key=lambda n: (n.start, n.end))

        sorted_bars = sorted(b for b in bar_starts if math.isfinite(b) and b >= 0)

        def bar_index_for(t: float) -> int:
            lo, hi = 0, len(sorted_bars)
            limit = t + 1e-6
            while lo < hi:
                mid = (lo + hi) >> 1
                if sorted_bars[mid] <= limit:
                    lo = mid + 1
                else:
                    hi = mid
            return lo

        # Chronological tokens: a bar line (string == -1) or a note column.
        tokens: list[tuple[int, str]] = []
        prev_bar = None
        for note in playable:
            if sorted_bars:
                bar = bar_index_for(note.start)
                if prev_bar is not None and bar > prev_bar:
                    tokens.append((-1, "|-"))
                prev_bar = bar
            tokens.append((note.string, f"{note.fret}-"))

        label_width = max(len(l) for l in labels)
        prefixes = [f"{labels[s].ljust(label_width)}|-" for s in range(6)]
        prefix_len = len(prefixes[0])
        suffix_len = 1  # trailing '|'

        staves: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        width = prefix_len + suffix_len

        def flush_stave(stave) -> None:
            start, end = 0, len(stave)
            while start < end and stave[start][0] < 0:
                start += 1
            while end > start and stave[end - 1][0] < 0:
                end -= 1
            if start < end:
                staves.append(stave[start:end])

        for tok in tokens:
            tok_len = len(tok[1])
            if not current and tok[0] < 0:
                continue
            if width + tok_len > max_line_width and any(t[0] >= 0 for t in current):
                # Prefer breaking at the last bar line in the current stave.
                last_bar = -1
                for i in range(len(current) - 1, -1, -1):
                    if current[i][0] < 0:
                        last_bar = i
                        break
                if last_bar > 0:
                    flush_stave(current[:last_bar])
                    current = current[last_bar + 1:]
                    width = prefix_len + suffix_len + sum(len(t[1]) for t in current)
                    if tok[0] < 0 and not current:
                        continue
                else:
                    flush_stave(current)
                    current = []
                    width = prefix_len + suffix_len
                    if tok[0] < 0:
                        continue
            current.append(tok)
            width += tok_len
        flush_stave(current)

        out: list[str] = []
        for stave_idx, stave in enumerate(staves):
            if stave_idx > 0:
                out.append("")
            # High string (5 = e) on top down to low string (0 = E) on bottom.
            for s in range(5, -1, -1):
                parts = [prefixes[s]]
                for string, text in stave:
                    if string < 0:
                        parts.append("|-")
                    elif string == s:
                        parts.append(text)
                    else:
                        parts.append("-" * len(text))
                parts.append("|")
                out.append("".join(parts))
        return out

    @staticmethod
    def _write_line(line: SongLine) -> str:
        if line.comment is not None:
            return f"{{comment: {_sanitize_directive_value(line.comment)}}}"
        if not line.chords:
            return line.lyrics
        out: list[str] = []
        clusters = split_graphemes(line.lyrics)
        cursor = 0
        for p in line.chords:
            target = p.offset
            if target > cursor:
                if cursor < len(clusters):
                    end = min(target, len(clusters))
                    out.extend(clusters[cursor:end])
                    cursor = end
                if target > cursor:
                    out.append(" " * (target - cursor))
                    cursor = target
            out.append(f"[{p.chord}]")
        out.extend(clusters[cursor:])
        return "".join(out)


class ChordsOverLyrics:
    """Parser for the "chords line above lyrics line" format found on chord websites."""

    _meta_line = re.compile(
        r"^\s*(Title|Artist|Key|Capo|Tempo|BPM|Time(?:[_\s]?Signature)?)\s*:\s*(.+?)\s*$",
        re.IGNORECASE,
    )

    @staticmethod
    def parse(text: str, naming: NoteNaming = NoteNaming.standard) -> Song:
        """Parses chords-over-lyrics ``text`` into a Song."""
        raw_lines = [_expand_tabs(l) for l in _split_lines(text)]
        title = ""
        artist = ""
        key = None
        capo = 0
        tempo = None
        time_signature = None

        # Optional top metadata lines until the first non-metadata content.
        start_index = 0
        while start_index < len(raw_lines):
            line = raw_lines[start_index]
            if not line.strip():
                start_index += 1
                continue
            mm = ChordsOverLyrics._meta_line.match(line)
            if not mm:
                break
            field = mm.group(1).lower()
            value = mm.group(2).strip()
            if field == "title":
                title = value
            elif field == "artist":
                artist = value
            elif field == "key":
                key = MusicalKey.try_parse(value, naming=naming) or key
            elif field == "capo":
                found = re.search(r"[0-9]+", value)
                c = _try_int(found.group(0)) if found else None
                if c is not None and 0 <= c <= 12:
                    capo = c
            elif field in ("tempo", "bpm"):
                found = re.search(r"[0-9]+(?:\.[0-9]+)?", value)
                t = _try_double(found.group(0)) if found else None
                if t is not None and t > 0:
                    tempo = t
            elif field in ("time", "time_signature", "time signature"):
                time_signature = TimeSignature.try_parse(value) or time_signature
            start_index += 1

        sections: list = []
        state = {"name": None, "kind": None, "lines": []}

        def flush_section() -> None:
            lines = state["lines"]
            while lines and lines[-1].is_empty:
                lines.pop()
            if not lines and state["name"] is None:
                return
            sections.append(SongSection(name=state["name"] or "", kind=state["kind"] or SectionKind.other,
                                        lines=lines))
            state.update(name=None, kind=None, lines=[])

        i = start_index
        while i < len(raw_lines):
            line = raw_lines[i]
            trimmed = line.strip()
            current = state["lines"]
            if not trimmed:
                if current and state["name"] is None:
                    flush_section()
                elif current and not current[-1].is_empty:
                    current.append(SongLine())
                i += 1
                continue

            # Section headers: `[Verse 1]`, `[Chorus]`, `Verse 1:`, `Chorus:`
            bracket = _section_bracket_line.match(line)
            if bracket and Chord.try_parse(bracket.group(1), naming=naming) is None:
                flush_section()
                name = bracket.group(1).strip()
                state.update(name=name, kind=SectionKind.from_name(name))
                i += 1
                continue
            colon = _section_colon_line.match(line)
            if colon:
                flush_section()
                name = colon.group(1).strip()
                state.update(name=name, kind=SectionKind.from_name(name))
                i += 1
                continue

            next_line = raw_lines[i + 1] if i + 1 < len(raw_lines) else None
            if _is_chord_line(line, next_line=next_line, naming=naming):
                placements = _extract_chord_line_placements(line, naming=naming)
                # Pair with the next line if it is a lyric line.
                if (next_line is not None and next_line.strip()
                        and not _is_header_line(next_line, naming=naming)
                        and not _is_chord_line(next_line,
                                               next_line=raw_lines[i + 2] if i + 2 < len(raw_lines) else None,
                                               naming=naming)):
                    state["lines"].append(SongLine(lyrics=next_line, chords=placements))
                    i += 2
                else:
                    state["lines"].append(SongLine(lyrics="", chords=placements))
                    i += 1
                continue

            state["lines"].append(SongLine(lyrics=line))
            i += 1

        flush_section()
        return Song(title=title, artist=artist, key=key, capo=capo, tempo=tempo, sections=sections,
                    time_signature=time_signature)


def _expand_tabs(line: str) -> str:
    if "\t" not in line:
        return line
    out: list[str] = []
    col = 0
    for cluster in split_graphemes(line):
        if cluster == "\t":
            spaces = 4 - (col % 4)
            out.append(" " * spaces)
            col += spaces
        else:
            out.append(cluster)
            col += 1
    return "".join(out)


def _is_header_line(line: str, naming: NoteNaming = NoteNaming.standard) -> bool:
    bm = _section_bracket_line.match(line)
    if bm and Chord.try_parse(bm.group(1), naming=naming) is None:
        return True
    return _section_colon_line.match(line) is not None


_chord_separator_token = re.compile(r"(:|/|-|x[0-9]+|\([0-9]+x\)|[0-9]+x|\.{2,})", re.IGNORECASE)
_bar_delimiter = re.compile(r"\|{1,2}:?|:\|{1,2}")
_non_space = re.compile(r"\S+")


def _is_no_chord_token(tok: str) -> bool:
    return tok.upper() == "N.C." or tok == "NC"


def _is_repeat_token(tok: str) -> bool:
    return tok == "%"


def _tokenize_chord_line(line: str) -> list[tuple[str, int, bool]]:
    """(text, start index, is_bar) tokens of a chord line."""
    out = []
    for m in _non_space.finditer(line):
        chunk = m.group(0)
        base = m.start()
        pos = 0
        for bm in _bar_delimiter.finditer(chunk):
            if bm.start() > pos:
                out.append((chunk[pos:bm.start()], base + pos, False))
            out.append((bm.group(0), base + bm.start(), True))
            pos = bm.end()
        if pos < len(chunk):
            out.append((chunk[pos:], base + pos, False))
    return out


def _is_chord_line(line: str, next_line: str | None = None, naming: NoteNaming = NoteNaming.standard) -> bool:
    """Whether ``line`` looks like a chord-only line in chords-over-lyrics format."""
    if not line.strip():
        return False
    if _is_header_line(line, naming=naming):
        return False
    chord_count = 0
    no_chord_count = 0
    repeat_count = 0
    bar_count = 0
    first_chord_token = ""
    for text, _start, is_bar in _tokenize_chord_line(line):
        if is_bar:
            bar_count += 1
            continue
        if _chord_separator_token.fullmatch(text):
            continue
        tok = text
        if tok.startswith("(") and tok.endswith(")") and len(tok) > 2:
            tok = tok[1:-1]
        if tok.endswith(",") and len(tok) > 1:
            tok = tok[:-1]
        if _is_no_chord_token(tok):
            no_chord_count += 1
            continue
        if _is_repeat_token(tok):
            repeat_count += 1
            continue
        if Chord.try_parse(tok, naming=naming) is None:
            return False
        if chord_count == 0:
            first_chord_token = tok
        chord_count += 1

    if chord_count == 0 and no_chord_count == 0:
        return False
    if chord_count + no_chord_count + repeat_count >= 2:
        return True
    if no_chord_count >= 1:
        return True
    if bar_count > 0:
        return True
    # Single-token chord line: tell `G` or `Am` above lyrics from a one-word lyric like `A`.
    if len(first_chord_token) >= 2:
        return True
    if line.startswith(" "):
        return True
    if next_line is not None and next_line.strip() and not _is_header_line(next_line, naming=naming):
        return True
    return False


def _extract_chord_line_placements(line: str, naming: NoteNaming = NoteNaming.standard) -> list:
    placements = []
    last_chord = None
    current_bar: list = []
    last_bar: list = []
    saw_bar = False
    for text, start, is_bar in _tokenize_chord_line(line):
        if is_bar:
            saw_bar = True
            if current_bar:
                last_bar = current_bar
                current_bar = []
            continue
        tok = text
        if _chord_separator_token.fullmatch(tok):
            continue
        if tok.startswith("(") and tok.endswith(")") and len(tok) > 2:
            tok = tok[1:-1]
            start += 1
        if tok.endswith(",") and len(tok) > 1:
            tok = tok[:-1]
        if _is_no_chord_token(tok):
            last_chord = None
            current_bar = []
            last_bar = []
            continue
        offset = grapheme_count(line[:start])
        if _is_repeat_token(tok):
            if saw_bar and last_bar:
                for c in last_bar:
                    placements.append(ChordPlacement(offset=offset, chord=c))
                current_bar = list(last_bar)
                last_chord = last_bar[-1]
            elif last_chord is not None:
                placements.append(ChordPlacement(offset=offset, chord=last_chord))
                current_bar.append(last_chord)
            continue
        chord = Chord.try_parse(tok, naming=naming)
        if chord is not None:
            placements.append(ChordPlacement(offset=offset, chord=chord))
            last_chord = chord
            current_bar.append(chord)
    return placements
