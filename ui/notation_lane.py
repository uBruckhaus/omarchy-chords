"""Standard musical notation lane for Practice's Timeline (port of notation_lane.dart).

A 5-line staff supporting guitar treble 8vb, concert treble (violin/keys) and bass guitar F-clef
8vb, with vector clefs, the key signature from the song's sounding key, diatonic noteheads with
ledger lines, bar-scoped accidentals, stems, flags, 8va/8vb brackets and sustain guides,
scrolling in lockstep with the chords and solo lanes.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass

import cairo

from ui.chord_diagram import circle, draw_text, line, rgba, set_color, sprite
from ui.timeline_view import LanePainter, TimelineGeometry, beats_per_bar, paint_play_line, paint_timeline_grid


class NotationClef(enum.Enum):
    """Clef used to render the notation lane for the chosen instrument."""
    treble8vb = "treble8vb"
    treble = "treble"
    bass8vb = "bass8vb"


def clef_for_instrument(instrument: str) -> NotationClef:
    """``guitar``/``guitar1``/``guitar2``/``all`` → treble 8vb; ``violin``/``saxophone``/``trumpet``/
    ``flute``/``keys``/``lead`` → concert treble; ``bass`` → bass F-clef 8vb."""
    if instrument in ("violin", "saxophone", "trumpet", "flute", "keys", "lead"):
        return NotationClef.treble
    if instrument == "bass":
        return NotationClef.bass8vb
    return NotationClef.treble8vb


class NoteDurationKind(enum.Enum):
    """Standard rhythm duration class for one notehead."""
    whole = "whole"
    half = "half"
    quarter = "quarter"
    eighth = "eighth"
    sixteenth = "sixteenth"


class KeySignature:
    """Key signature: positive = sharps (1..7), negative = flats (-1..-7)."""

    #: order of sharp letters (F, C, G, D, A, E, B) as C=0..B=6
    SHARP_LETTERS = [3, 0, 4, 1, 5, 2, 6]
    #: order of flat letters (B, E, A, D, G, C, F) as C=0..B=6
    FLAT_LETTERS = [6, 2, 5, 1, 4, 0, 3]
    #: treble-clef staff steps (E4 = 0, F5 = 8) where each sharp sits
    SHARP_STEPS = [8, 5, 9, 6, 3, 7, 4]
    #: treble-clef staff steps where each flat sits
    FLAT_STEPS = [4, 7, 3, 6, 2, 5, 1]
    #: bass-clef staff steps (G2 = 0, A3 = 8) where each sharp sits
    BASS_SHARP_STEPS = [6, 3, 7, 4, 1, 5, 2]
    #: bass-clef staff steps where each flat sits
    BASS_FLAT_STEPS = [2, 5, 1, 4, 0, 3, -1]

    def __init__(self, fifths: int):
        self.fifths = fifths

    def __eq__(self, other):
        return isinstance(other, KeySignature) and other.fifths == self.fifths

    def __hash__(self):
        return hash(self.fifths)

    def __repr__(self):
        return f"KeySignature({self.fifths})"

    def alteration_for_letter(self, letter: int) -> int:
        """Alteration (-1, 0, +1) this signature applies to diatonic letter 0..6 (C..B)."""
        if self.fifths > 0:
            for i in range(min(self.fifths, 7)):
                if self.SHARP_LETTERS[i] == letter:
                    return 1
        elif self.fifths < 0:
            for i in range(min(-self.fifths, 7)):
                if self.FLAT_LETTERS[i] == letter:
                    return -1
        return 0

    @staticmethod
    def for_key(key) -> "KeySignature":
        """The signature for ``key`` (None → C major / no accidentals)."""
        if key is None:
            return KeySignature(0)
        minor = _is_minor(key)
        major_pc = (key.root.pitch_class + 3) % 12 if minor else key.root.pitch_class
        flat = bool(getattr(key.root, "prefer_flat", False))
        fifths = {0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: (-6 if flat else 6),
                  1: -5, 8: -4, 3: -3, 10: -2, 5: -1}.get(major_pc, 0)
        return KeySignature(fifths)


def _is_minor(key) -> bool:
    mode = getattr(key, "mode", None)
    name = getattr(mode, "name", mode)
    return f"{name}".lower().endswith("minor")


@dataclass(frozen=True)
class StaffNote:
    """Diatonic placement of one written pitch on the staff."""
    #: diatonic step relative to the bottom line (treble: E4 = 0, G4 = 2, B4 = 4, D5 = 6, F5 = 8)
    step: int
    #: accidental to print relative to the key signature alone: -1 ♭, 0 ♮, +1 ♯, None covered
    accidental: int | None
    #: the spelled note's absolute alteration (-1 flat, 0 natural, +1 sharp)
    alteration: int = 0


def diatonic_letter_of_step(step: int) -> int:
    """Diatonic letter (C=0..B=6) for a treble-staff ``step`` relative to E4."""
    return ((step + 2) % 7 + 7) % 7


def diatonic_letter_of_bass_step(step: int) -> int:
    """Diatonic letter (C=0..B=6) for a bass-staff ``step`` relative to G2."""
    return ((step + 4) % 7 + 7) % 7


def _letter_of_pitch_name(name: str) -> int | None:
    if not name:
        return None
    return {"C": 0, "D": 1, "E": 2, "F": 3, "G": 4, "A": 5, "B": 6}.get(name[0].upper())


_NATURAL_PC = [0, 2, 4, 5, 7, 9, 11]


def _staff_note_for_written_midi(written: int, sig: KeySignature, *, ref_octave: int, ref_letter: int,
                                 key=None) -> StaffNote:
    pc = ((written % 12) + 12) % 12
    octave = (written // 12) - 1
    # 1. a letter whose key-signature pitch is exactly this pitch class (no accidental)
    for letter in range(7):
        sig_alt = sig.alteration_for_letter(letter)
        if (_NATURAL_PC[letter] + sig_alt + 12) % 12 == pc:
            octv = octave
            if letter == 0 and sig_alt == -1 and pc == 11:
                octv += 1  # Cb in the next octave
            if letter == 6 and sig_alt == 1 and pc == 0:
                octv -= 1  # B# in the octave before
            return StaffNote(step=(octv - ref_octave) * 7 + letter - ref_letter, accidental=None, alteration=sig_alt)
    # 2. the raised leading tone in a minor key (harmonic minor V): spelled on the 7th degree
    if key is not None and _is_minor(key) and pc == (key.root.pitch_class + 11) % 12:
        tonic_letter = _letter_of_pitch_name(_root_name(key.root))
        if tonic_letter is not None:
            letter = (tonic_letter + 6) % 7
            diff = (pc - _NATURAL_PC[letter] + 12) % 12
            if diff in (0, 1, 11):
                alt = -1 if diff == 11 else diff
                octv = octave
                if letter == 6 and alt == 1 and pc == 0:
                    octv -= 1
                if letter == 0 and alt == -1 and pc == 11:
                    octv += 1
                step = (octv - ref_octave) * 7 + letter - ref_letter
                sig_alt = sig.alteration_for_letter(letter)
                return StaffNote(step=step, accidental=None if alt == sig_alt else alt, alteration=alt)
    # 3. a natural pitch class whose letter the signature altered → print a natural
    for letter in range(7):
        if _NATURAL_PC[letter] == pc:
            return StaffNote(step=(octave - ref_octave) * 7 + letter - ref_letter, accidental=0, alteration=0)
    # 4. chromatic: flats in flat keys, sharps otherwise
    use_flat = sig.fifths < 0
    sharp_map = {1: 0, 3: 1, 6: 3, 8: 4, 10: 5}
    flat_map = {1: 1, 3: 2, 6: 4, 8: 5, 10: 6}
    letter = (flat_map if use_flat else sharp_map)[pc]
    alt = -1 if use_flat else 1
    return StaffNote(step=(octave - ref_octave) * 7 + letter - ref_letter, accidental=alt, alteration=alt)


def _root_name(note) -> str:
    name = getattr(note, "name", None)
    if isinstance(name, str):
        return name
    try:
        return note.spell()
    except Exception:
        return f"{note}"


def staff_note_for_guitar_midi(sounding_midi: int, sig: KeySignature, key=None) -> StaffNote:
    """Guitar concert pitch, written an octave higher on treble 8vb (E4 = step 0)."""
    return _staff_note_for_written_midi(sounding_midi + 12, sig, ref_octave=4, ref_letter=2, key=key)


def staff_note_for_concert_midi(sounding_midi: int, sig: KeySignature, key=None) -> StaffNote:
    """Violin / keys concert pitch on the standard treble clef (E4 = step 0)."""
    return _staff_note_for_written_midi(sounding_midi, sig, ref_octave=4, ref_letter=2, key=key)


def staff_note_for_bass_midi(sounding_midi: int, sig: KeySignature, key=None) -> StaffNote:
    """Bass guitar concert pitch, written an octave higher on the F-clef 8vb (G2 = step 0)."""
    return _staff_note_for_written_midi(sounding_midi + 12, sig, ref_octave=2, ref_letter=4, key=key)


def staff_note_for_clef(sounding_midi: int, clef: NotationClef, sig: KeySignature, key=None) -> StaffNote:
    if clef == NotationClef.treble:
        return staff_note_for_concert_midi(sounding_midi, sig, key=key)
    if clef == NotationClef.bass8vb:
        return staff_note_for_bass_midi(sounding_midi, sig, key=key)
    return staff_note_for_guitar_midi(sounding_midi, sig, key=key)


def resolve_bar_accidentals(notes: list[StaffNote], bars: list[int], sig: KeySignature) -> list[int | None]:
    """Which accidental (-1, 0, +1 or None) each note prints, with bar-scoped persistence and
    cancellation across ``bars``."""
    out: list[int | None] = [None] * len(notes)
    bar_alts: dict[int, int] = {}
    cur_bar = None
    for i, sn in enumerate(notes):
        if cur_bar != bars[i]:
            bar_alts.clear()
            cur_bar = bars[i]
        active = bar_alts.get(sn.step, sig.alteration_for_letter(diatonic_letter_of_step(sn.step)))
        if active != sn.alteration:
            out[i] = sn.alteration
            bar_alts[sn.step] = sn.alteration
    return out


def note_duration_kind(duration_seconds: float, beat_length: float) -> NoteDurationKind:
    """Rhythm class of a note lasting ``duration_seconds`` at ``beat_length`` seconds per beat."""
    beats = duration_seconds / beat_length if beat_length > 0 else duration_seconds * 2
    if beats >= 3.0:
        return NoteDurationKind.whole
    if beats >= 1.5:
        return NoteDurationKind.half
    if beats >= 0.75:
        return NoteDurationKind.quarter
    if beats >= 0.375:
        return NoteDurationKind.eighth
    return NoteDurationKind.sixteenth


GUITARS = ("guitar", "guitar1", "guitar2", "guitar3")


class NotationLanePainter(LanePainter):
    """Real notation (treble 8vb, concert treble or bass F-clef 8vb): key signature, noteheads,
    stems, flags, ledgers and 8va/8vb brackets."""

    def __init__(self, clock, seconds: float, scheme: dict, *, radius: float = 0, scale: float = 1.0,
                 label_size: float = 11, talking: str = "Talking", instrument: str = "all"):
        super().__init__(clock, seconds, scheme, radius=radius, scale=scale)
        self.label_size = label_size
        self.talking = talking
        self.instrument = instrument

    @property
    def clef(self) -> NotationClef:
        return clef_for_instrument(self.instrument)

    @property
    def current(self) -> int:
        """The note lit (sounding under the play line), -1 when none."""
        p, t, inst = self.p, self.clock.highlight, self.instrument
        if inst == "all":
            return p.note_at(t)
        if inst in GUITARS:
            return p.tab_note_at(p.tab_for(inst), p.in_talk_for(inst), t)
        if inst == "violin":
            return p.violin_note_at(t)
        if inst == "bass":
            return p.bass_note_at(t)
        return p.melody_note_at(p.melody_for(inst), t)

    @staticmethod
    def min_height(scale: float = 1.0) -> float:
        """Least height where the 5-line staff and ledger lines stay crisp and readable."""
        return max(112.0, 12 * scale * 8.5)

    @staticmethod
    def _line_gap(height: float) -> float:
        """Distance between two staff lines (2 diatonic steps), so E3 (step -7) … C6 (12) fit."""
        return max(6.0, min(12.2, height / 12.2))

    def step_y(self, step: int, height: float) -> float:
        """y of diatonic ``step`` (0 = bottom line, 4 = middle line, 8 = top line)."""
        gap = self._line_gap(height)
        center = height * (0.45 if self.clef == NotationClef.treble8vb else 0.50)
        return center - (step - 4) * (gap / 2)

    def gutter_width(self, height: float, sig: KeySignature, meter: tuple[int, int] | None = None) -> float:
        gap = self._line_gap(height)
        acc = abs(sig.fifths)
        w = gap * 3.1 + (acc * gap * 0.85 + gap * 0.5 if acc > 0 else 0)
        if meter is not None:
            w += gap * (2.2 if max(meter) >= 10 else 1.7)
        return w

    def meter(self) -> tuple[int, int]:
        """The song's time signature as (beats per bar, beat unit), e.g. (6, 8)."""
        p = self.p
        ts = getattr(p, "effective_time_signature", None)
        if ts is not None and hasattr(ts, "beats_per_bar"):
            return int(ts.beats_per_bar), int(ts.beat_unit)
        unit = getattr(p, "beat_unit", 4)
        unit = unit if isinstance(unit, int) and not isinstance(unit, bool) and unit in (4, 8) else 4
        return beats_per_bar(p), unit

    def _notes(self):
        """The instrument's notes as (start, end, midi, playable, talk) tuples; built once per
        note list (not per frame) and kept until the player's notes change."""
        p, inst = self.p, self.instrument
        src = self._sources()
        key = (inst,) + tuple((id(x), len(x)) for x in src)
        cached = getattr(self, "_notes_cache", None)
        if cached is not None and cached[0] == key and all(a is b for a, b in zip(cached[1], src)):
            return cached[2]
        out = self._build_notes()
        self._notes_cache = (key, src, out)
        return out

    def _sources(self) -> tuple:
        p, inst = self.p, self.instrument
        if inst == "all":
            return (p.tab, p.in_talk)
        if inst in GUITARS:
            return (p.tab_for(inst), p.in_talk_for(inst))
        if inst == "violin":
            return (p.violin_notes, p.violin_in_talk)
        if inst == "bass":
            return (p.bass_tab,)
        return (p.melody_for(inst), p.talks)

    def _staff_note(self, midi: int, clef, sig, key):
        cache = getattr(self, "_staff_cache", None)
        ck = (clef, sig.fifths, f"{key}")
        if cache is None or cache[0] != ck:
            cache = self._staff_cache = (ck, {})
        hit = cache[1].get(midi)
        if hit is None:
            hit = cache[1][midi] = staff_note_for_clef(midi, clef, sig, key=key)
        return hit

    def _build_notes(self):
        p, inst = self.p, self.instrument
        out = []
        if inst == "all":
            flags = p.in_talk
            for i, n in enumerate(p.tab):
                out.append((n.start, n.end, n.midi, n.is_playable, i < len(flags) and flags[i]))
        elif inst in GUITARS:
            flags = p.in_talk_for(inst)
            for i, n in enumerate(p.tab_for(inst)):
                out.append((n.start, n.end, n.midi, n.is_playable, i < len(flags) and flags[i]))
        elif inst == "violin":
            flags = p.violin_in_talk
            for i, n in enumerate(p.violin_notes):
                out.append((n.start, n.end, n.midi, True, i < len(flags) and flags[i]))
        elif inst == "bass":
            for n in p.bass_tab:
                out.append((n.start, n.end, n.midi, True, False))
        else:
            talks = p.talks
            for n in p.melody_for(inst):
                out.append((n.start, n.end, n.midi, True, any(x.start <= n.start < x.end for x in talks)))
        return out

    def paint(self, cr, width: float, height: float) -> None:
        p, s = self.p, self.scheme
        g = TimelineGeometry(width, self.seconds, self.clock.t)
        sig = KeySignature.for_key(p.sounding_key)
        gap = self._line_gap(height)
        meter = self.meter()
        gutter = self.gutter_width(height, sig, meter)
        self.background(cr, width, height)
        cr.save()
        self.clip(cr, width, height)
        # solo sections shaded (this instrument's when tagged), talking marked
        for sec in p.solos:
            inst = getattr(sec, "instrument", None)
            if self.instrument not in ("all", "bass") and inst is not None and inst != self.instrument:
                continue
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["primary"], .09)
            cr.fill()
        for sec in p.talks:
            x1, x2 = g.x_of(sec.start), g.x_of(sec.end)
            if x2 < 0 or x1 > width:
                continue
            cr.rectangle(x1, 0, x2 - x1, height)
            set_color(cr, s["on_surface_variant"], .08)
            cr.fill()
            self.talk_label(cr, self.talking, x1, x2, gutter)
        paint_timeline_grid(cr, width, height, g, p, s, preview=self.preview)
        staff_col = rgba(s["on_surface_variant"], .48)

        def staff(c, w, h):
            for ln in range(5):
                y = self.step_y(ln * 2, h)
                line(c, 0, y, w, y, staff_col, 1.0)
        self.layer(cr, "staff", width, height, staff, self.clef)

        notes = self._notes()
        lit = self.current
        beat_len = p.beat_length
        rx, ry = gap * 0.62, gap * 0.45
        is_bass = self.clef == NotationClef.bass8vb
        bpb = beats_per_bar(p)
        bar_number = getattr(p, "bar_number", None)
        beat_in_bar = getattr(p, "beat_in_bar", None)

        def bar_of(t: float) -> int:
            # bars follow the song's meter and Beat 1 (`beat_phase`), as the Beat lane draws them
            if p.beats:
                b = p.beat_at(t)
                if b < 0:
                    return -1
                return int(bar_number(b)) - 1 if callable(bar_number) else b // bpb
            return int(math.floor(t / max(0.25, beat_len * bpb)))

        # scan from the start of the bar holding g.from so its accidentals are active
        scan_from = g.from_ - max(4.0, beat_len * bpb * 2)
        if p.beats:
            b0 = p.beat_at(g.from_)
            if b0 >= 0:
                start = max(0, b0 - (int(beat_in_bar(b0)) - 1)) if callable(beat_in_bar) else (b0 // bpb) * bpb
                scan_from = min(scan_from, p.beats[min(start, len(p.beats) - 1)] - 0.01)
        bar_alts: dict[int, int] = {}
        cur_bar = None
        oct_spans: list[list] = []  # [shift, x1, x2]
        lo, hi = 0, len(notes)
        while lo < hi:
            mid = (lo + hi) >> 1
            if notes[mid][0] < scan_from:
                lo = mid + 1
            else:
                hi = mid
        key = p.sounding_key
        clef = self.clef
        for i in range(lo, len(notes)):
            start, end, midi, playable, talk = notes[i]
            if start > g.to:
                break
            if not playable:
                continue
            sn = self._staff_note(midi, clef, sig, key)
            bar = bar_of(start)
            if cur_bar != bar:
                bar_alts.clear()
                cur_bar = bar
            letter = diatonic_letter_of_bass_step(sn.step) if is_bass else diatonic_letter_of_step(sn.step)
            active = bar_alts.get(sn.step, sig.alteration_for_letter(letter))
            print_acc = None if active == sn.alteration else sn.alteration
            if print_acc is not None:
                bar_alts[sn.step] = sn.alteration
            x1, x2 = g.x_of(start), g.x_of(end)
            if x2 < -40:
                continue
            # extreme notes shift by whole octaves under an 8va/8vb bracket (the pitch stays true)
            draw_step, shift = sn.step, 0
            while draw_step > 12:
                draw_step -= 7
                shift += 1
            while draw_step < -7:
                draw_step += 7
                shift -= 1
            if shift != 0:
                sx1, sx2 = x1 - rx, max(x2, x1 + rx * 2.2)
                if oct_spans and oct_spans[-1][0] == shift and sx1 <= oct_spans[-1][2] + gap * 3.5:
                    oct_spans[-1][2] = max(oct_spans[-1][2], sx2)
                else:
                    oct_spans.append([shift, sx1, sx2])
            y = self.step_y(draw_step, height)
            on = i == lit
            past = end <= self.clock.highlight
            color = (s["primary"] if on else rgba(s["on_surface_variant"], .42) if talk
                     else rgba(s["on_surface_variant"], .72) if past else s["on_surface"])
            # sustain bar behind long notes
            if x2 - x1 > rx * 2.6:
                from ui.chord_diagram import fill_rrect
                fill_rrect(cr, x1 + rx * .6, y - ry * .42, x2 - (x1 + rx * .6), ry * .84, ry * .42,
                           rgba(s["primary"], .38 if on else .08 if talk else .11 if past else .20))
            kind = note_duration_kind(end - start, beat_len)
            self._paint_glyph(cr, x1, draw_step, kind, color, on, print_acc, height, gap, rx, ry)
        # dashed 8va / 8vb brackets over/under octave-shifted runs
        for shift, sx1, sx2 in oct_spans:
            above = shift > 0
            label = "15ma" if shift >= 2 else "15mb" if shift <= -2 else "8va" if above else "8vb"
            fs = max(8.5, gap * 0.85)
            from ui.chord_diagram import measure_text
            tw, th = measure_text(label, fs, weight=700, italic=True)
            by = (max(2.0, self.step_y(12, height) - th - 2) if above
                  else min(height - th - 2, self.step_y(-7, height) + 2))
            lx = max(gutter + 4, sx1)
            if lx > sx2:
                continue
            draw_text(cr, label, lx, by, fs, s["on_surface_variant"], weight=700, italic=True)
            line_y = by + th * 0.55
            bcol = rgba(s["on_surface_variant"], .82)
            dx = lx + tw + 4
            while dx < sx2:
                line(cr, dx, line_y, min(dx + 4, sx2), line_y, bcol, 1.0)
                dx += 7
            line(cr, sx2, line_y, sx2, line_y + (4 if above else -4), bcol, 1.0)
        # the gutter: backdrop, staff stubs, clef and key signature (one cached image)
        def gutter_art(c, _w, h):
            c.rectangle(0, 0, gutter, h)
            set_color(c, s["surface_container_low"], .94)
            c.fill()
            for ln in range(5):
                y = self.step_y(ln * 2, h)
                line(c, 4, y, gutter, y, staff_col, 1.0)
            if is_bass:
                self.draw_bass_clef(c, h, gap, s["on_surface_variant"])
            else:
                self.draw_treble_clef(c, h, gap, s["on_surface_variant"], show_eight=self.clef == NotationClef.treble8vb)
            if sig.fifths != 0:
                count = abs(sig.fifths)
                if is_bass:
                    steps = KeySignature.BASS_SHARP_STEPS if sig.fifths > 0 else KeySignature.BASS_FLAT_STEPS
                else:
                    steps = KeySignature.SHARP_STEPS if sig.fifths > 0 else KeySignature.FLAT_STEPS
                acc = 1 if sig.fifths > 0 else -1
                for k in range(min(count, 7)):
                    self.draw_accidental(c, acc, gap * 2.9 + k * gap * 0.85, self.step_y(steps[k], h), gap * 0.92,
                                         s["on_surface_variant"])
            # the time signature, stacked on the staff (beats over unit) right of the key signature
            mx = gutter - gap * (1.1 if max(meter) >= 10 else 0.85)
            size = gap * 1.55
            for num, step in ((meter[0], 6), (meter[1], 2)):
                draw_text(c, str(num), mx, self.step_y(step, h), size, s["on_surface_variant"], center=True,
                          weight=800)
        self.layer(cr, "gutter", gutter, height, gutter_art, self.clef, sig.fifths, round(gutter, 2), meter)
        cr.restore()
        paint_play_line(cr, width, height, g, s)

    def _paint_glyph(self, cr, x: float, draw_step: int, kind, color, on: bool, print_acc, height: float, gap: float,
                     rx: float, ry: float) -> None:
        """Ledgers, halo, accidental, notehead, stem and flags of one note at ``x`` (one cached
        image per look; the lanes draw the same few glyphs all the time)."""
        left = rx * 2.0 + gap * 1.1 + 2
        right = max(rx * 1.9, rx * 0.88 + gap * 0.9) + 3
        img = sprite((type(self).__name__, "glyph", self.scheme_key, self.clef, draw_step, kind, color, on, print_acc,
                      round(height, 2)), left + right, height,
                     lambda c, _w, h: self._draw_glyph(c, left, draw_step, kind, color, on, print_acc, h, gap, rx, ry),
                     self.device_scale)
        if img is None:
            self._draw_glyph(cr, x, draw_step, kind, color, on, print_acc, height, gap, rx, ry)
            return
        from ui.chord_diagram import snap
        ox = snap(x - left, self.device_scale)
        cr.set_source_surface(img, ox, 0)
        cr.rectangle(ox, 0, left + right + 1, height)
        cr.fill()

    def _draw_glyph(self, cr, x1: float, draw_step: int, kind, color, on: bool, print_acc, height: float, gap: float,
                    rx: float, ry: float) -> None:
        s = self.scheme
        y = self.step_y(draw_step, height)
        ledger = rgba(color, .85 if on else .55)
        if draw_step <= -2:
            st = -2
            while st >= draw_step:
                ly = self.step_y(st, height)
                line(cr, x1 - rx * 1.45, ly, x1 + rx * 1.45, ly, ledger, 1.05)
                st -= 2
        elif draw_step >= 10:
            st = 10
            while st <= draw_step:
                ly = self.step_y(st, height)
                line(cr, x1 - rx * 1.45, ly, x1 + rx * 1.45, ly, ledger, 1.05)
                st += 2
        if on:
            circle(cr, x1, y, rx * 1.9, rgba(s["primary"], .20))
        if print_acc is not None:
            self.draw_accidental(cr, print_acc, x1 - rx * 2.0, y, gap, color)
        hollow = kind in (NoteDurationKind.whole, NoteDurationKind.half)
        cr.save()
        cr.translate(x1, y)
        cr.rotate(-0.30)
        cr.scale(rx, ry)
        cr.new_path()
        cr.arc(0, 0, 1, 0, 2 * math.pi)
        cr.restore()
        if hollow:
            set_color(cr, s["surface_container_low"])
            cr.fill_preserve()
            set_color(cr, color)
            cr.set_line_width(max(1.5, gap * 0.17))
            cr.stroke()
        else:
            set_color(cr, color)
            cr.fill()
        if kind != NoteDurationKind.whole:
            stem_up = draw_step < 4
            stem_x = x1 + rx * 0.88 if stem_up else x1 - rx * 0.88
            stem_len = gap * 3.1
            mid_y = self.step_y(4, height)
            raw_end = min(y - stem_len, mid_y) if stem_up else max(y + stem_len, mid_y)
            stem_end = max(3.0, min(height - 3.0, raw_end))
            line(cr, stem_x, y, stem_x, stem_end, color, max(1.25, gap * 0.13), cairo.LINE_CAP_ROUND)
            flags = 1 if kind == NoteDurationKind.eighth else 2 if kind == NoteDurationKind.sixteenth else 0
            for f in range(flags):
                fy = stem_end + f * gap * 0.55 if stem_up else stem_end - f * gap * 0.55
                d = 1.0 if stem_up else -1.0
                cr.new_path()
                cr.move_to(stem_x, fy)
                cr.curve_to(stem_x + gap * 0.65, fy + d * gap * 0.35, stem_x + gap * 0.85, fy + d * gap * 0.95,
                            stem_x + gap * 0.25, fy + d * gap * 1.45)
                set_color(cr, color)
                cr.set_line_width(max(1.4, gap * 0.16))
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.stroke()

    def draw_treble_clef(self, cr, height: float, gap: float, color, *, show_eight: bool) -> None:
        """A vector G clef around G4 (step 2), with an 8 below for guitar 8vb."""
        cx = gap * 1.35
        y_g4, y_e4, y_f5 = self.step_y(2, height), self.step_y(0, height), self.step_y(8, height)
        cr.new_path()
        cr.move_to(cx + gap * 0.15, y_g4 + gap * 0.48)
        cr.curve_to(cx - gap * 0.65, y_g4 + gap * 0.42, cx - gap * 0.72, y_g4 - gap * 0.55, cx + gap * 0.05, y_g4 - gap * 0.52)
        cr.curve_to(cx + gap * 0.78, y_g4 - gap * 0.48, cx + gap * 0.82, y_e4 + gap * 0.12, cx + gap * 0.08, y_e4 + gap * 0.22)
        cr.curve_to(cx - gap * 0.82, y_e4 + gap * 0.32, cx - gap * 0.92, y_g4 - gap * 1.05, cx + gap * 0.05, y_f5 + gap * 0.45)
        cr.curve_to(cx + gap * 0.62, y_f5 - gap * 0.15, cx + gap * 0.42, y_f5 - gap * 1.25, cx + gap * 0.04, y_f5 - gap * 1.22)
        cr.curve_to(cx - gap * 0.28, y_f5 - gap * 1.18, cx - gap * 0.22, y_f5 - gap * 0.10, cx + gap * 0.02, y_e4 + gap * 1.08)
        cr.curve_to(cx + gap * 0.10, y_e4 + gap * 1.55, cx - gap * 0.42, y_e4 + gap * 1.62, cx - gap * 0.46, y_e4 + gap * 1.28)
        set_color(cr, color)
        cr.set_line_width(max(1.45, gap * 0.17))
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
        circle(cr, cx - gap * 0.46, y_e4 + gap * 1.24, max(1.3, gap * 0.14), color)
        eight_y = y_e4 + gap * 1.72
        if show_eight and eight_y + 8 < height:
            fs = max(8.0, gap * 0.78)
            draw_text(cr, "8", cx, eight_y + fs * .6, fs, color, center=True, weight=700, italic=True)

    def draw_bass_clef(self, cr, height: float, gap: float, color) -> None:
        """A vector F clef on F3 (step 6) with its two dots and an 8 below."""
        cx = gap * 1.05
        y_f3, y_a3, y_g2 = self.step_y(6, height), self.step_y(8, height), self.step_y(0, height)
        circle(cr, cx - gap * 0.20, y_f3, max(2.1, gap * 0.26), color)
        cr.new_path()
        cr.move_to(cx - gap * 0.20, y_f3)
        cr.curve_to(cx - gap * 0.15, y_a3 - gap * 0.15, cx + gap * 0.95, y_a3 - gap * 0.12, cx + gap * 0.92, y_f3 + gap * 0.35)
        cr.curve_to(cx + gap * 0.88, y_f3 + gap * 1.45, cx + gap * 0.22, y_g2 - gap * 0.15, cx - gap * 0.38, y_g2 + gap * 0.18)
        set_color(cr, color)
        cr.set_line_width(max(1.65, gap * 0.20))
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
        dot_r = max(1.45, gap * 0.16)
        circle(cr, cx + gap * 1.32, self.step_y(7, height), dot_r, color)
        circle(cr, cx + gap * 1.32, self.step_y(5, height), dot_r, color)
        eight_y = y_g2 + gap * 0.55
        if eight_y + 8 < height:
            fs = max(8.0, gap * 0.78)
            draw_text(cr, "8", cx + gap * 0.30, eight_y + fs * .6, fs, color, center=True, weight=700, italic=True)

    @staticmethod
    def draw_accidental(cr, kind: int, cx: float, cy: float, gap: float, color) -> None:
        """A vector accidental (+1 sharp, -1 flat, 0 natural) centred at (cx, cy)."""
        sz = gap * 0.46
        thin = max(1.05, gap * 0.115)
        if kind > 0:
            line(cr, cx - sz * .36, cy - sz * 1.25, cx - sz * .36, cy + sz * 1.25, color, thin, cairo.LINE_CAP_ROUND)
            line(cr, cx + sz * .36, cy - sz * 1.35, cx + sz * .36, cy + sz * 1.15, color, thin, cairo.LINE_CAP_ROUND)
            bar = max(1.4, gap * 0.16)
            line(cr, cx - sz * .85, cy - sz * .25, cx + sz * .85, cy - sz * .55, color, bar, cairo.LINE_CAP_ROUND)
            line(cr, cx - sz * .85, cy + sz * .55, cx + sz * .85, cy + sz * .25, color, bar, cairo.LINE_CAP_ROUND)
        elif kind < 0:
            line(cr, cx - sz * .35, cy - sz * 1.55, cx - sz * .35, cy + sz * .72, color, thin, cairo.LINE_CAP_ROUND)
            cr.new_path()
            cr.move_to(cx - sz * .35, cy - sz * .05)
            cr.curve_to(cx + sz * .75, cy - sz * .42, cx + sz * .78, cy + sz * .42, cx - sz * .35, cy + sz * .72)
            set_color(cr, color)
            cr.set_line_width(thin)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.stroke()
        else:
            line(cr, cx - sz * .35, cy - sz * 1.35, cx - sz * .35, cy + sz * .48, color, thin, cairo.LINE_CAP_ROUND)
            line(cr, cx + sz * .35, cy - sz * .48, cx + sz * .35, cy + sz * 1.35, color, thin, cairo.LINE_CAP_ROUND)
            bar = max(1.3, gap * 0.15)
            line(cr, cx - sz * .35, cy - sz * .32, cx + sz * .35, cy - sz * .52, color, bar)
            line(cr, cx - sz * .35, cy + sz * .52, cx + sz * .35, cy + sz * .32, color, bar)
