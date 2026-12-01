"""Notes PDF: one instrument's detected notes as written music (staff + tab), on A4 or Letter.

What the page shows (the plan for Maprisma Chords too; the rhythm logic is in
:mod:`ui.notes_quantise`, this module only collects the notes and draws them):

- **Which notes** (:func:`notes_instruments`, :func:`notes_source`): the melody notes of one
  solo instrument as the analysis tagged them (Guitar, Guitar 1/2/3, Violin, Saxophone, Trumpet,
  Flute, Keys; untagged notes are "Guitar", as in Practice), the bass line (``bass``) when the
  band analysis has one, or the **lead line** (``lead``: every melody note, one line). Only
  instruments with notes are offered. Easy mode thins the melody the way Practice does.
- **As played**: the sheet's Transpose moves every note (concert pitch: nothing is written
  for a transposing instrument); guitar tab frets count from the sheet's capo. Chord names over
  the bars are the timeline's as shown (the capo shapes) for guitar; the sounding chords for the
  other instruments (they play in concert pitch).
- **Staff**: the clef Practice's notation lane uses (:func:`ui.notation_lane.clef_for_instrument`:
  guitar treble 8vb, bass F clef 8vb, the others treble; the lead line treble 8vb when it lies
  mostly below middle C), the key signature of the sounding key, the time signature
  ``beats_per_bar``/``beat_unit`` (the song's effective meter: its override, else the detected
  one) on the first system, bar lines from the downbeats, ledger lines, bar-wise
  accidentals (a tied-over note prints none), stems, flags, beams inside a beat, dots, ties,
  rests; a tab staff (6 strings guitar with ``TabMapper``, 4 strings bass with
  ``map_bass_tab``) under the staff of a guitar or bass.
- **Systems** of up to 4 bars, fewer when the bars are dense or the paper is narrow; a system
  never splits over two pages; page numbers and "Made with Chords" in the footer.
- **File**: ``<export folder>/<title> – <instrument>.pdf`` (``model.export_notes`` when the model
  has it, else written here, never over an existing file).
"""

from __future__ import annotations

import functools
import io
import math
import os
import re
from dataclasses import dataclass, field

import cairo
import gi

gi.require_version("PangoCairo", "1.0")
from gi.repository import PangoCairo  # noqa: E402

from ui.chord_diagram import chord_name, circle, key_name, layout_size, line, set_color, text_layout, tr, trf  # noqa: E402
from ui.notation_lane import (KeySignature, NotationClef, NotationLanePainter, clef_for_instrument,  # noqa: E402
                              diatonic_letter_of_bass_step, diatonic_letter_of_step, staff_note_for_clef)
from ui.notes_quantise import (MAX_GRID_SECONDS, BeatGrid, Event, bars_of, beam_groups,  # noqa: E402
                               chord_marks, quantise)
from ui.pdf_export import ACCENT, INK, MARGIN_X, MARGIN_Y, PAPER, SANS, SOFT, home_short  # noqa: E402

GUITARS = ("guitar", "guitar1", "guitar2", "guitar3")
#: The order instruments are offered in.
ORDER = ("guitar", "guitar1", "guitar2", "guitar3", "violin", "saxophone", "trumpet", "flute", "keys", "bass", "lead")
#: Staff space (pt) and tab line distance.
GAP = 6.4
TAB_GAP = 6.6
MAX_BARS = 4


def instrument_label(inst: str) -> str:
    if inst == "lead":
        return tr("Lead line")
    from ui.timeline_view import instrument_display_name
    return instrument_display_name(inst)


# --- the notes ---------------------------------------------------------------------------------

@dataclass
class _Note:
    start: float
    end: float
    midi: int
    velocity: float = 1.0
    confidence: float = 1.0


@dataclass(frozen=True)
class _Mark:
    start: float
    chord: object


def _melody_by_instrument(melody) -> dict:
    """Melody notes per instrument id, as Practice finds the instruments (tags, then untagged =
    guitar)."""
    out: dict = {}
    if melody is None:
        return out
    found = [i for i in (getattr(melody, "instruments", None) or ()) if i]
    for n in melody.notes:
        inst = getattr(n, "instrument", None) or "guitar"
        if inst not in found:
            found.append(inst)
    for inst in found:
        notes = [n for n in melody.notes if (getattr(n, "instrument", None) or "guitar") == inst]
        if notes:
            out[inst] = notes
    return out


def notes_instruments(model) -> list[tuple[str, str]]:
    """(id, name) of every instrument with notes in the open song, then the lead line."""
    a = getattr(model, "analysis", None)
    if a is None or getattr(model, "sheet", None) is None:
        return []
    melody = getattr(a, "melody", None)
    by = _melody_by_instrument(melody)
    ids = [i for i in ORDER if i in by] + [i for i in by if i not in ORDER and i != "lead"]
    band = getattr(a, "band", None)
    if band is not None and getattr(band, "bass", None):
        ids.append("bass")
    if melody is not None and melody.notes:
        ids.append("lead")
    return [(i, instrument_label(i)) for i in ids]


@dataclass
class NotesSource:
    """Everything the PDF needs, already as played."""
    title: str
    artist: str | None
    instrument: str
    instrument_name: str
    notes: list
    beats: list
    first_downbeat: float | None
    tempo: float | None
    key: object
    beats_per_bar: int = 4
    #: the time signature's lower number (4 or 8): the meter is ``beats_per_bar/beat_unit``
    beat_unit: int = 4
    timeline: list = field(default_factory=list)
    chord_shift: int = 0
    transpose: int = 0
    capo: int = 0
    tab: str | None = None  # "guitar" | "bass" | None
    naming: object = None
    duration: float = 0.0


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _meter_of(model) -> tuple[int, int]:
    """(beats per bar, beat unit) of the open song: `effective_time_signature`, else the player's
    `BEATS_PER_BAR` over 4."""
    ts = getattr(model, "effective_time_signature", None)
    if ts is not None and hasattr(ts, "beats_per_bar"):
        try:
            return int(ts.beats_per_bar), int(ts.beat_unit) if int(ts.beat_unit) in (4, 8) else 4
        except (TypeError, ValueError):
            pass
    return int(getattr(getattr(model, "practice", None), "BEATS_PER_BAR", 4) or 4), 4


def notes_source(model, instrument: str, naming=None) -> NotesSource | None:
    """The notes of ``instrument`` in the open song as played (see the module doc)."""
    a, sheet = getattr(model, "analysis", None), getattr(model, "sheet", None)
    if a is None or sheet is None:
        return None
    transpose = int(_clamp(getattr(getattr(model, "options", None), "transpose", 0) or 0, -24, 24))
    capo = int(_clamp(getattr(sheet, "capo", 0) or 0, 0, 12))
    melody = getattr(a, "melody", None)
    if instrument == "bass":
        band = getattr(a, "band", None)
        raw = list(getattr(band, "bass", None) or ())
    elif instrument == "lead":
        raw = list(melody.notes) if melody is not None else []
    else:
        raw = _melody_by_instrument(melody).get(instrument, [])
    if instrument != "bass" and raw:
        easy = getattr(model, "_easy_tempo", None)
        if easy:
            try:
                from chords.tab import TabMapper
                raw = list(TabMapper.simplify(raw, tempo_bpm=easy))
            except Exception:  # noqa: BLE001 - the notes as found
                pass
    notes = []
    for n in raw:
        try:
            st, en, midi = float(n.start), float(n.end), int(n.midi) + transpose
            vel = float(getattr(n, "velocity", 1.0) or 1.0)
        except (TypeError, ValueError, OverflowError, AttributeError):
            continue  # a broken note (NaN pitch, no times) is left out, never a crash
        if not (_finite_time(st) and _finite_time(en)) or en <= st or not 0 <= midi <= 127:
            continue
        notes.append(_Note(st, en, midi, vel if math.isfinite(vel) else 1.0))
    beats = list(getattr(model, "beats", None) or getattr(a, "beats", None) or [])
    factor = getattr(model, "tempo_factor", 1.0) or 1.0
    if factor != 1.0:
        try:
            from ui.model import scale_beats
            beats = scale_beats(beats, factor)
        except Exception:  # noqa: BLE001
            pass
    downs = list(getattr(a, "downbeats", None) or [])
    base = getattr(model, "base", None)
    recorded = list(getattr(base, "timeline", None) or getattr(a, "chords", None) or [])
    mapper = getattr(sheet, "map", None)
    timeline = []
    for c in recorded:
        try:
            cs = float(c.start)
        except (TypeError, ValueError, OverflowError, AttributeError):
            continue
        if not _finite_time(cs):
            continue
        ch = getattr(c, "chord", None)
        if ch is not None and callable(mapper):
            try:
                ch = mapper(ch)
            except Exception:  # noqa: BLE001
                pass
        timeline.append(_Mark(cs, ch))
    current = getattr(model, "current", None)
    title = (getattr(current, "title", None) or getattr(getattr(sheet, "played", None), "title", None)
             or tr("Untitled"))
    played = getattr(sheet, "played", None)
    tab = "guitar" if instrument in GUITARS else ("bass" if instrument == "bass" else None)
    # the meter as practised (the song's override, else the detected one) and its Beat 1
    bpb, unit = _meter_of(model)
    first_down = downs[0] if downs else None
    eff = getattr(model, "effective_downbeats", None)
    if callable(eff) and beats:
        try:
            bars = eff(beats)
            if bars:
                first_down = float(bars[0])
        except Exception:  # noqa: BLE001 - the detected downbeats then
            pass
    return NotesSource(
        title=title, artist=getattr(played, "artist", None), instrument=instrument,
        instrument_name=instrument_label(instrument), notes=notes, beats=beats,
        first_downbeat=first_down,
        tempo=getattr(model, "shown_tempo", None) or getattr(a, "tempo_bpm", None),
        key=getattr(sheet, "sounding_key", None),
        beats_per_bar=bpb, beat_unit=unit,
        timeline=timeline, chord_shift=0 if tab == "guitar" else capo, transpose=transpose, capo=capo, tab=tab,
        naming=naming, duration=_duration(getattr(current, "duration_seconds", 0)))


def _finite_time(t: float) -> bool:
    """A time a song can have: finite and within the grid's reach."""
    return math.isfinite(t) and abs(t) <= MAX_GRID_SECONDS


def _note_ok(n) -> bool:
    try:
        st, en, midi = float(n.start), float(n.end), int(n.midi)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return False
    return _finite_time(st) and _finite_time(en) and en > st and 0 <= midi <= 127


def _duration(v) -> float:
    try:
        d = float(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return d if math.isfinite(d) and 0 <= d <= MAX_GRID_SECONDS else 0.0


def clef_for_notes(instrument: str, notes) -> NotationClef:
    """The clef of the notation lane; the lead line by its range (mostly below middle C: the
    guitar's treble 8vb)."""
    if instrument == "lead":
        mids = sorted(n.midi for n in notes)
        if mids and mids[len(mids) // 2] < 60:
            return NotationClef.treble8vb
        return NotationClef.treble
    return clef_for_instrument(instrument)


def tab_positions(source: NotesSource, line_notes, grid: BeatGrid) -> dict:
    """Grid note index → (string 0 = lowest, fret) for the tab staff."""
    if source.tab is None or not line_notes:
        return {}
    from chords.melody import MelodyNote
    # the line as written (one note at a time), so the frets follow what the staff shows
    timed = []
    for g in line_notes:
        a = max(0.0, grid.slot_to_time(g.onset))
        timed.append(MelodyNote(start=a, end=max(a, grid.slot_to_time(g.end)), midi=g.midi))
    out = {}
    try:
        if source.tab == "guitar":
            from chords.tab import TabMapper
            tab = TabMapper.map(timed, capo=source.capo, drop_out_of_range=False)
            for i, t in enumerate(tab[:len(timed)]):
                if not getattr(t, "out_of_range", False) and t.string >= 0:
                    out[i] = (t.string, t.fret)
        else:
            from chords.band import map_bass_tab
            tab = map_bass_tab(timed)
            # map_bass_tab leaves out what has no place: match by time and pitch
            k = 0
            for t in tab:
                while k < len(timed) and (abs(timed[k].start - t.start) > 1e-6 or timed[k].midi != t.midi):
                    k += 1
                if k < len(timed):
                    out[k] = (t.string, t.fret)
                    k += 1
    except Exception:  # noqa: BLE001 - the notation still prints
        return {}
    return out


# --- layout ------------------------------------------------------------------------------------

class _StaffGeom:
    """Lets the notation lane's clef drawing run on a PDF staff (``step_y`` relative to the
    staff's bottom line at y = 0)."""

    def __init__(self, clef: NotationClef, gap: float):
        self.clef = clef
        self.gap = gap

    def step_y(self, step, _height=0.0):
        return -step * self.gap / 2


@dataclass
class _Placed:
    event: Event
    x: float
    step: int = 0
    acc: int | None = None
    fret: tuple | None = None
    index: int = -1


@dataclass
class _System:
    bars: list
    first: bool
    top_steps: float
    bottom_steps: float
    height: float = 0.0


def _letter(step: int, clef: NotationClef) -> int:
    return diatonic_letter_of_bass_step(step) if clef == NotationClef.bass8vb else diatonic_letter_of_step(step)


class NotesLayout:
    """The page geometry of one Notes PDF."""

    def __init__(self, source: NotesSource, paper: str = "a4"):
        self.source = source
        unit = getattr(source, "beat_unit", 4)
        self.beat_unit = unit if isinstance(unit, int) and not isinstance(unit, bool) and unit in (4, 8) else 4
        self.width, self.height = PAPER.get(paper, PAPER["a4"])
        self.content_w = self.width - 2 * MARGIN_X
        # only finite times within the grid's reach (a NotesSource made by hand may hold any)
        notes = [n for n in source.notes if _note_ok(n)]
        start = min((n.start for n in notes), default=0.0)
        end = max([n.end for n in notes] + [_duration(source.duration)])
        self.grid = BeatGrid(source.beats, source.beats_per_bar, first_downbeat=source.first_downbeat,
                             tempo_bpm=source.tempo, start=start, end=end)
        self.line = quantise(notes, self.grid)
        last_bar = max((g.end for g in self.line), default=0)
        bar_count = max(1, -(-last_bar // self.grid.bar_slots))
        self.bars = bars_of(self.line, self.grid, bar_count)
        self.clef = clef_for_notes(source.instrument, notes)
        self.sig = KeySignature.for_key(source.key)
        frets = tab_positions(source, self.line, self.grid)
        by_source = {g.source: i for i, g in enumerate(self.line)}
        self.marks = {}
        for bar, slot, chord in chord_marks(source.timeline, self.grid, len(self.bars)):
            self.marks.setdefault(bar, []).append((slot, chord))
        self.placed: list[list[_Placed]] = []
        for b in self.bars:
            row = []
            alts: dict[int, int] = {}
            for e in b.events:
                pl = _Placed(e, 0.0)
                if not e.is_rest:
                    sn = staff_note_for_clef(e.midi, self.clef, self.sig, key=source.key)
                    pl.step = sn.step
                    active = alts.get(sn.step, self.sig.alteration_for_letter(_letter(sn.step, self.clef)))
                    if active != sn.alteration and not e.tied:
                        pl.acc = sn.alteration
                    if not e.tied:
                        # a note tied over the bar line shows no accidental, so it sets none
                        # for the rest of the bar either: a later same note writes its own
                        alts[sn.step] = sn.alteration
                    gi_ = by_source.get(e.source, -1)
                    pl.index = gi_
                    if not e.tied:
                        pl.fret = frets.get(gi_)
                row.append(pl)
            self.placed.append(row)
        self.tab_lines = 6 if source.tab == "guitar" else (4 if source.tab == "bass" else 0)
        self.systems = self._systems()

    # widths
    def head_width(self, first: bool) -> float:
        acc = abs(self.sig.fifths)
        w = GAP * 3.4 + (acc * GAP * 0.9 + GAP * 0.6 if acc else 0)
        if first:
            w += GAP * 2.4
        return w

    @staticmethod
    def _weight(pl: _Placed) -> float:
        e = pl.event
        if e.bar_rest:
            return 3.0
        w = 1.0 + 0.62 * math.log2(max(1, e.value))
        if pl.acc is not None:
            w += .55
        if e.dots:
            w += .3
        return w

    def bar_min_width(self, i: int) -> float:
        return GAP * 2.0 + sum(GAP * (1.7 + (1.0 if p.acc is not None else 0) + (.5 if p.event.dots else 0))
                               for p in self.placed[i])

    def _systems(self) -> list[_System]:
        out = []
        i = 0
        max_bars = MAX_BARS if self.content_w >= 420 else max(1, int(self.content_w // 105))
        while i < len(self.bars):
            first = not out
            room = self.content_w - self.head_width(first)
            n, used = 0, 0.0
            while i + n < len(self.bars) and n < max_bars:
                need = self.bar_min_width(i + n)
                if n and used + need > room:
                    break
                used += need
                n += 1
            bars = list(range(i, i + max(1, n)))
            steps = [p.step for b in bars for p in self.placed[b] if not p.event.is_rest]
            top = max([8.0] + [s + (7 if s < 4 else 0) for s in steps]) - 8
            bottom = min([0.0] + [s - (7 if s >= 4 else 0) for s in steps])
            sysm = _System(bars, first, top, bottom)
            sysm.height = self.system_height(sysm)
            out.append(sysm)
            i += max(1, n)
        return out

    def staff_offset(self, s: _System) -> float:
        """From the system's top to the staff's bottom line."""
        chord_row = 15.0
        above = max(GAP * 1.2, s.top_steps * GAP / 2 + GAP * .8)
        return chord_row + above + 4 * GAP

    @staticmethod
    def below(s: _System) -> float:
        """From the staff's bottom line to what is drawn lowest (the clef's 8 included)."""
        return max(GAP * 2.6, -s.bottom_steps * GAP / 2 + GAP * .9)

    def system_height(self, s: _System) -> float:
        tab = (8 + (self.tab_lines - 1) * TAB_GAP) if self.tab_lines else 0
        return self.staff_offset(s) + self.below(s) + tab + 16


# --- drawing -----------------------------------------------------------------------------------

def _text(cr, text, x, y, size, color, *, weight=400, italic=False, center=False, right=False, max_width=None,
          family=SANS):
    lay = text_layout(cr, text, size, weight=weight, italic=italic, family=family, max_width=max_width)
    w, h = layout_size(lay)
    if center:
        x -= w / 2
    elif right:
        x -= w
    set_color(cr, color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, lay)
    cr.new_path()
    return w, h


class _Painter:
    def __init__(self, cr, lay: NotesLayout):
        self.cr = cr
        self.lay = lay
        self.geom = _StaffGeom(lay.clef, GAP)

    # one system: bottom staff line at y0
    def system(self, s: _System, top: float) -> None:
        cr, lay = self.cr, self.lay
        x0 = MARGIN_X
        y0 = top + lay.staff_offset(s)
        right = x0 + lay.content_w
        g = self.geom
        for k in range(5):
            line(cr, x0, y0 - k * GAP, right, y0 - k * GAP, INK, .6)
        # clef, key, time
        cr.save()
        cr.translate(x0, y0)
        if lay.clef == NotationClef.bass8vb:
            NotationLanePainter.draw_bass_clef(g, cr, 1e6, GAP, INK)
        else:
            NotationLanePainter.draw_treble_clef(g, cr, 1e6, GAP, INK, show_eight=lay.clef == NotationClef.treble8vb)
        sig = lay.sig
        hx = GAP * 3.4
        if sig.fifths:
            bass = lay.clef == NotationClef.bass8vb
            if bass:
                steps = KeySignature.BASS_SHARP_STEPS if sig.fifths > 0 else KeySignature.BASS_FLAT_STEPS
            else:
                steps = KeySignature.SHARP_STEPS if sig.fifths > 0 else KeySignature.FLAT_STEPS
            for k in range(min(7, abs(sig.fifths))):
                NotationLanePainter.draw_accidental(cr, 1 if sig.fifths > 0 else -1, hx + k * GAP * .9 + GAP * .3,
                                                    g.step_y(steps[k]), GAP * .95, INK)
            hx += abs(sig.fifths) * GAP * .9 + GAP * .6
        if s.first:
            for n, st in ((lay.grid.beats_per_bar, 6), (lay.beat_unit, 2)):
                _text(cr, f"{n}", hx + GAP * .9, g.step_y(st) - GAP * 1.05, GAP * 1.9, INK, weight=800, center=True,
                      family="serif")
        cr.restore()
        if lay.tab_lines:
            ty = y0 + lay.below(s) + 8
            for k in range(lay.tab_lines):
                line(cr, x0, ty + k * TAB_GAP, right, ty + k * TAB_GAP, SOFT, .5)
            for k, ch in enumerate("TAB"):
                _text(cr, ch, x0 + GAP * 1.2, ty + (lay.tab_lines - 1) * TAB_GAP / 2 - 9 + k * 6, 6.5, INK,
                      weight=800, center=True)
        else:
            ty = None
        # the bars
        head = lay.head_width(s.first)
        bw = (lay.content_w - head) / len(s.bars)
        bx = x0 + head
        for k, b in enumerate(s.bars):
            self.bar(b, bx, bx + bw, y0, ty, top, first_in_system=k == 0)
            bx += bw
        bottom = (ty + (lay.tab_lines - 1) * TAB_GAP) if ty is not None else y0
        top_line = y0 - 4 * GAP
        line(cr, x0, top_line, x0, bottom, INK, .8)
        if s.bars and s.bars[-1] == len(lay.bars) - 1:
            line(cr, right - 3, top_line, right - 3, bottom, INK, .6)
            line(cr, right - .8, top_line, right - .8, bottom, INK, 1.6)

    def _xs(self, row, x1, x2):
        pad_l, pad_r = GAP * 1.3, GAP * .9
        weights = [NotesLayout._weight(p) for p in row]
        total = sum(weights) or 1.0
        avail = (x2 - x1) - pad_l - pad_r
        x = x1 + pad_l
        for p, w in zip(row, weights):
            p.x = x + (GAP * .6 if p.acc is not None else 0)
            x += avail * w / total
        return x2

    def bar(self, b: int, x1: float, x2: float, y0: float, ty, top: float, first_in_system: bool) -> None:
        cr, lay = self.cr, self.lay
        row = lay.placed[b]
        self._xs(row, x1, x2)
        bottom = (ty + (lay.tab_lines - 1) * TAB_GAP) if ty is not None else y0
        line(cr, x2, y0 - 4 * GAP, x2, bottom, INK, .8)
        if first_in_system:
            # the bar number over the clef (clear of the notes)
            _text(cr, f"{b + 1}", MARGIN_X, y0 - 4 * GAP - GAP * 1.6 - 9, 6.5, SOFT)
        # chord names
        for slot, chord in lay.marks.get(b, []):
            x = self._slot_x(row, slot, x1, x2)
            name = chord_name(chord.transpose(lay.source.chord_shift) if lay.source.chord_shift else chord,
                              lay.source.naming)
            _text(cr, name, x - 2, top + 1, 9.5, ACCENT, weight=700, max_width=(x2 - x) + 20)
        groups = beam_groups(lay.bars[b])
        in_group = {i: gi_ for gi_, grp in enumerate(groups) for i in grp}
        stems = {}
        for i, p in enumerate(row):
            e = p.event
            if e.is_rest:
                self.rest(p, y0)
                continue
            up = self._stem_up([row[j] for j in groups[in_group[i]]]) if i in in_group else p.step < 4
            self.note(p, y0, up, flag=i not in in_group)
            stems[i] = up
            if p.fret is not None and ty is not None:
                string, fret = p.fret
                yy = ty + (lay.tab_lines - 1 - string) * TAB_GAP
                lab = text_layout(cr, f"{fret}", 7.5, weight=700, family=SANS)
                w, h = layout_size(lab)
                cr.rectangle(p.x - w / 2 - 1, yy - h / 2 + 1, w + 2, h - 2)
                set_color(cr, "#ffffff")
                cr.fill()
                _text(cr, f"{fret}", p.x, yy - h / 2, 7.5, INK, weight=700, center=True)
        for grp in groups:
            self.beam([row[j] for j in grp], y0, stems[grp[0]])
        # ties: to the next note; into the next bar (its first note is at its left padding), and a
        # tie arriving at the first bar of a system starts at the clef
        for i, p in enumerate(row):
            if p.event.is_rest:
                continue
            below = stems.get(i, True)
            y = y0 - p.step * GAP / 2 + (GAP * .55 if below else -GAP * .55)
            if i == 0 and first_in_system and p.event.tied:
                self.tie(x1 - GAP * 1.4, p.x - GAP * .75, y, below)
            if not p.event.tie:
                continue
            xa = p.x + GAP * .75
            xb = row[i + 1].x - GAP * .75 if i + 1 < len(row) else x2 + GAP * .55
            if xb - xa < GAP * .9:
                # close neighbours (16ths): the tie from the middle of one head to the next
                xa, xb = p.x + GAP * .2, (row[i + 1].x if i + 1 < len(row) else x2 + GAP * 1.3) - GAP * .2
            self.tie(xa, xb, y, below)

    def tie(self, xa, xb, y, below):
        cr = self.cr
        d = 1 if below else -1
        h = min(GAP * .9, max(GAP * .4, (xb - xa) * .18)) * d
        cr.new_path()
        cr.move_to(xa, y)
        cr.curve_to(xa + (xb - xa) * .25, y + h, xa + (xb - xa) * .75, y + h, xb, y)
        cr.curve_to(xa + (xb - xa) * .75, y + h * .7, xa + (xb - xa) * .25, y + h * .7, xa, y)
        set_color(cr, INK)
        cr.fill()

    @staticmethod
    def _stem_up(group) -> bool:
        avg = sum(p.step for p in group) / len(group)
        return avg < 4

    def note(self, p: _Placed, y0: float, up: bool, flag: bool) -> None:
        cr = self.cr
        e = p.event
        y = y0 - p.step * GAP / 2
        rx, ry = GAP * .62, GAP * .43
        # ledger lines
        if p.step <= -2:
            for st in range(-2, p.step - 1, -2):
                line(cr, p.x - rx * 1.6, y0 - st * GAP / 2, p.x + rx * 1.6, y0 - st * GAP / 2, INK, .7)
        elif p.step >= 10:
            for st in range(10, p.step + 1, 2):
                line(cr, p.x - rx * 1.6, y0 - st * GAP / 2, p.x + rx * 1.6, y0 - st * GAP / 2, INK, .7)
        if p.acc is not None:
            NotationLanePainter.draw_accidental(cr, p.acc, p.x - rx - GAP * .75, y, GAP * .95, INK)
        hollow = e.base >= 8
        cr.save()
        cr.translate(p.x, y)
        cr.rotate(-0.35)
        cr.scale(rx, ry)
        cr.new_path()
        cr.arc(0, 0, 1, 0, 2 * math.pi)
        cr.restore()
        set_color(cr, INK)
        if hollow:
            cr.save()
            cr.translate(p.x, y)
            cr.rotate(-0.35)
            cr.scale(rx * .62, ry * .5)
            cr.arc_negative(0, 0, 1, 2 * math.pi, 0)
            cr.restore()
            cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
            cr.fill()
            cr.set_fill_rule(cairo.FILL_RULE_WINDING)
        else:
            cr.fill()
        if e.dots:
            dy = y - (GAP / 2 if p.step % 2 == 0 else 0)
            circle(cr, p.x + rx + GAP * .5, dy, GAP * .17, INK)
        if e.base >= 16:
            return
        sx = p.x + rx * .93 if up else p.x - rx * .93
        length = GAP * 3.4
        mid = y0 - 4 * GAP / 2
        end = y - length if up else y + length
        # stems from far ledger notes reach the middle line
        end = min(end, mid) if up else max(end, mid)
        p.stem = (sx, y, end)
        if flag or e.base > 2:
            line(cr, sx, y, sx, end, INK, .75)
        if flag and e.base <= 2:
            n = 1 if e.base == 2 else 2
            d = 1 if up else -1
            for k in range(n):
                fy = end + k * GAP * .75 * d
                cr.new_path()
                cr.move_to(sx, fy)
                cr.curve_to(sx + GAP * .9, fy + d * GAP * .6, sx + GAP * 1.1, fy + d * GAP * 1.4,
                            sx + GAP * .45, fy + d * GAP * 2.1)
                cr.curve_to(sx + GAP * .85, fy + d * GAP * 1.3, sx + GAP * .6, fy + d * GAP * .9, sx, fy + d * GAP * .55)
                set_color(cr, INK)
                cr.fill()

    def beam(self, group, y0: float, up: bool) -> None:
        cr = self.cr
        heads = [y0 - p.step * GAP / 2 for p in group]
        xs = [p.x + GAP * .62 * .93 if up else p.x - GAP * .62 * .93 for p in group]
        d = -1 if up else 1
        length = GAP * 3.2
        y_a, y_b = heads[0] + d * length, heads[-1] + d * length
        slope = (y_b - y_a) / max(1.0, xs[-1] - xs[0])
        slope = max(-.25, min(.25, slope))

        def beam_y(x, shift=0.0):
            return y_a + slope * (x - xs[0]) + shift

        # every stem at least ``length`` long: move the beam away from the heads
        shift = 0.0
        for x, hy in zip(xs, heads):
            need = hy + d * length - beam_y(x)
            if (up and need < shift) or (not up and need > shift):
                shift = need
        th = GAP * .48
        for x, hy in zip(xs, heads):
            line(cr, x, hy, x, beam_y(x, shift), INK, .75)

        def bar_seg(xa, xb, off):
            ya, yb = beam_y(xa, shift) - d * off, beam_y(xb, shift) - d * off
            cr.new_path()
            cr.move_to(xa, ya)
            cr.line_to(xb, yb)
            cr.line_to(xb, yb + (th if up else -th))
            cr.line_to(xa, ya + (th if up else -th))
            cr.close_path()
            set_color(cr, INK)
            cr.fill()
        bar_seg(xs[0] - .35, xs[-1] + .35, 0)
        # the second beam of the 16ths: between neighbours, a stub for a lone one
        off = th + GAP * .28
        n = len(group)
        for k, p in enumerate(group):
            if p.event.base != 1:
                continue
            nxt = k + 1 < n and group[k + 1].event.base == 1
            prv = k > 0 and group[k - 1].event.base == 1
            if nxt:
                bar_seg(xs[k] - .35, xs[k + 1] + .35, off)
            elif not prv:
                if k + 1 < n:
                    bar_seg(xs[k] - .35, xs[k] + GAP * 1.1, off)
                else:
                    bar_seg(xs[k] - GAP * 1.1, xs[k] + .35, off)

    def rest(self, p: _Placed, y0: float) -> None:
        cr = self.cr
        e = p.event
        x = p.x
        sy = lambda st: y0 - st * GAP / 2  # noqa: E731
        set_color(cr, INK)
        if e.bar_rest or e.base == 16:
            cr.rectangle(x - GAP * .6, sy(6), GAP * 1.2, GAP * .5)
            cr.fill()
        elif e.base == 8:
            cr.rectangle(x - GAP * .6, sy(4) - GAP * .5, GAP * 1.2, GAP * .5)
            cr.fill()
        elif e.base == 4:
            cr.new_path()
            cr.move_to(x - GAP * .25, sy(7.2))
            cr.line_to(x + GAP * .35, sy(5.6))
            cr.line_to(x - GAP * .2, sy(4.2))
            cr.line_to(x + GAP * .35, sy(2.6))
            cr.curve_to(x - GAP * .3, sy(3.0), x - GAP * .45, sy(1.9), x + GAP * .05, sy(1.4))
            cr.set_line_width(GAP * .32)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.stroke()
        else:
            n = 1 if e.base == 2 else 2
            top = 5.0
            for k in range(n):
                cy = sy(top - k * 2)
                circle(cr, x - GAP * .35 - k * GAP * .2, cy, GAP * .22, INK)
                cr.new_path()
                cr.move_to(x - GAP * .35 - k * GAP * .2, cy + GAP * .1)
                cr.curve_to(x - GAP * .05 - k * GAP * .2, cy + GAP * .25, x + GAP * .25 - k * GAP * .2, cy,
                            x + GAP * .4 - k * GAP * .2, cy - GAP * .25)
                cr.set_line_width(GAP * .16)
                cr.stroke()
            line(cr, x + GAP * .4, sy(top) - GAP * .25, x - GAP * .15 - (n - 1) * GAP * .4, sy(top - 2 * n - .5),
                 INK, GAP * .16)
        if e.dots:
            circle(cr, x + GAP * .9, sy(5), GAP * .17, INK)

    def _slot_x(self, row, slot, x1, x2):
        for k, p in enumerate(row):
            e = p.event
            if e.slot <= slot < e.slot + (e.value if not e.bar_rest else 1 << 30):
                nx = row[k + 1].x if k + 1 < len(row) else x2 - GAP
                span = e.value if not e.bar_rest else self.lay.grid.bar_slots
                return p.x + (nx - p.x) * (slot - e.slot) / max(1, span) - GAP * .5
        return x1 + GAP


def _as_played_note(source: NotesSource) -> str:
    parts = []
    if source.transpose:
        parts.append(trf("transposed {0}", [f"{source.transpose:+d}"]))
    if source.tab == "guitar" and source.capo:
        parts.append(trf("tab with capo {0}", [source.capo]))
    parts.append(tr("concert pitch"))
    return trf("As played: {0}", [", ".join(parts)])


#: The room of the "No notes found" line under the header (page 1, empty line only).
EMPTY_NOTE_HEIGHT = 20


def _header_height(cr, lay: NotesLayout) -> float:
    title = text_layout(cr, lay.source.title, 18, weight=700, family=SANS, max_width=lay.content_w)
    return (layout_size(title)[1] + 2 + (16 if lay.source.artist else 0) + 16 + 14 + 14
            + (0 if lay.line else EMPTY_NOTE_HEIGHT))


def paginate(cr, lay: NotesLayout) -> list[list]:
    """The systems on pages as (top, system); page 1 starts under the header, a system never
    splits."""
    bottom = lay.height - MARGIN_Y - 18
    pages: list[list] = [[]]
    y = MARGIN_Y + _header_height(cr, lay)
    for s in lay.systems:
        if y + s.height > bottom and pages[-1]:
            pages.append([])
            y = MARGIN_Y
        pages[-1].append((y, s))
        y += s.height
    return pages


def _draw_page(cr, lay: NotesLayout, pages: list, n: int, painter: "_Painter") -> None:
    """Page ``n`` (1 …) of ``pages``: the header on page 1, the systems, the footer."""
    source = lay.source
    if n == 1:
        yy = MARGIN_Y
        _w, h = _text(cr, source.title, MARGIN_X, yy, 18, INK, weight=700, max_width=lay.content_w)
        yy += h + 2
        if source.artist:
            _text(cr, source.artist, MARGIN_X, yy, 11, SOFT, max_width=lay.content_w)
            yy += 16
        facts = [source.instrument_name]
        if source.key is not None:
            facts.append(trf("Key {0}", [key_name(source.key, source.naming)]))
        if source.tempo:
            facts.append(trf("{0} BPM", [int(round(source.tempo))]))
        facts.append(f"{lay.grid.beats_per_bar}/{lay.beat_unit}")
        _text(cr, " · ".join(facts), MARGIN_X, yy, 10.5, INK, weight=600, max_width=lay.content_w)
        yy += 16
        _text(cr, _as_played_note(source), MARGIN_X, yy, 8.5, SOFT, italic=True, max_width=lay.content_w)
        if not lay.line:
            # in its own room above the first system (see _header_height), not over bar 1
            _text(cr, tr("No notes found for this instrument."), MARGIN_X, yy + 16, 10, SOFT)
    for top, s in pages[n - 1]:
        painter.system(s, top)
    total = len(pages)
    fy = lay.height - MARGIN_Y + 4
    made = tr("Made with Chords")
    _text(cr, made, MARGIN_X, fy, 8, SOFT)
    end = f" · {n}/{total}"
    ew = layout_size(text_layout(cr, end, 8, family=SANS))[0]
    mw = layout_size(text_layout(cr, made, 8, family=SANS))[0]
    name = f"{source.title} – {source.instrument_name}"
    room = max(10.0, lay.content_w - ew - mw - 24)
    tw, _h = layout_size(text_layout(cr, name, 8, family=SANS, max_width=room))
    _text(cr, name, lay.width - MARGIN_X - ew - tw, fy, 8, SOFT, max_width=room)
    _text(cr, end, lay.width - MARGIN_X, fy, 8, SOFT, right=True)


def build_notes_pdf(source: NotesSource, paper: str = "a4") -> bytes:
    """The Notes PDF of ``source`` (see the module doc) as bytes."""
    lay = NotesLayout(source, paper)
    buf = io.BytesIO()
    surface = cairo.PDFSurface(buf, lay.width, lay.height)
    try:
        surface.set_metadata(cairo.PDFMetadata.TITLE, f"{source.title} – {source.instrument_name}")
        if source.artist:
            surface.set_metadata(cairo.PDFMetadata.AUTHOR, source.artist)
        surface.set_metadata(cairo.PDFMetadata.CREATOR, "Chords")
    except (AttributeError, cairo.Error, ValueError, TypeError):
        pass  # an odd title (a NUL byte) only loses the metadata
    cr = cairo.Context(surface)
    painter = _Painter(cr, lay)
    pages = paginate(cr, lay)
    for n in range(1, len(pages) + 1):
        _draw_page(cr, lay, pages, n, painter)
        cr.show_page()
    surface.finish()
    return buf.getvalue()


def render_notes_page(source: NotesSource, paper: str = "a4", page: int = 1, scale: float = 1.0):
    """Page ``page`` as a cairo image on white (a preview; the tests look at its pixels)."""
    lay = NotesLayout(source, paper)
    img = cairo.ImageSurface(cairo.FORMAT_ARGB32, int(lay.width * scale), int(lay.height * scale))
    cr = cairo.Context(img)
    cr.set_source_rgb(1, 1, 1)
    cr.paint()
    cr.scale(scale, scale)
    pages = paginate(cr, lay)
    _draw_page(cr, lay, pages, max(1, min(page, len(pages))), _Painter(cr, lay))
    img.flush()
    return img


# --- saving ------------------------------------------------------------------------------------

def _safe(s: str) -> str:
    from chords.files import safe_export_name
    return safe_export_name(s or "", fallback="")


def notes_file_name(title: str, instrument_name: str) -> str:
    """``<title> – <instrument>`` without path characters (no extension)."""
    return f"{_safe(title) or 'song'} – {_safe(instrument_name) or 'notes'}"


def save_notes_pdf(model, data: bytes, source: NotesSource) -> str:
    """Saves now (see :func:`notes_writer`); returns the path."""
    return notes_writer(model, data, source)()


def notes_writer(model, data: bytes, source: NotesSource):
    """The function that saves the Notes PDF (safe in the export worker thread, it reads no model
    state): through ``model.export_notes_writer(pdf, instrument_name)`` when the model has it, else
    into ``model.services.export_dir`` as a new 0600 file (numbered, never over a file)."""
    fn = getattr(model, "export_notes_writer", None)
    if callable(fn):
        return fn(data, source.instrument_name)
    folder = model.services.export_dir
    name = notes_file_name(source.title, source.instrument_name)
    return functools.partial(_write_notes_file, folder, name, bytes(data))


def _write_notes_file(folder: str, name: str, data: bytes) -> str:
    from chords.files import open_export_folder, write_new_private_at
    dir_fd = open_export_folder(folder)
    try:
        for n in range(1, 1000):
            base = name if n == 1 else f"{name} ({n})"
            filename = f"{base}.pdf"
            try:
                write_new_private_at(dir_fd, filename, data)
                return os.path.join(folder, filename)
            except FileExistsError:
                continue
        raise FileExistsError(17, "Too many existing export files", folder)
    finally:
        os.close(dir_fd)


def export_notes_pdf(model, instrument: str, settings: dict | None = None):
    """Builds the Notes PDF of ``instrument`` (an id of :func:`notes_instruments`) for the open
    song on the GTK loop, saves it in the export worker (off the loop) and then says where
    (``model.notice``). Returns a Task that resolves to the path, or None."""
    from ui.export_worker import finished, write_off_loop
    if settings is None:
        settings = getattr(model, "settings", None) or {}
    from ui.chord_diagram import naming_of

    def failed(e):
        model.notice(trf("The PDF could not be saved: {0}", [e]))
        return None
    try:
        source = notes_source(model, instrument, naming=naming_of(settings.get("note_names")))
        if source is None or not source.notes:
            model.notice(tr("No notes found for this instrument."))
            return finished(None)
        data = build_notes_pdf(source, paper=settings.get("paper") or "a4")
        write = notes_writer(model, data, source)
    except Exception as e:  # noqa: BLE001 - shown to the user
        return finished(failed(e))

    def saved(path):
        model.notice(trf("Saved as {0}", [home_short(path)]))
        return path
    return write_off_loop(write, saved, failed)
