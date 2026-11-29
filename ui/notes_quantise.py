"""Detected notes on the beat grid, as written music (pure Python, no GTK: the core of the Notes PDF).

The same steps are meant to be ported to Maprisma Chords, so they are spelled out here:

1. **The grid.** The analysis' beats (seconds) are the grid; every beat has
   :data:`SLOTS_PER_BEAT` = 4 slots, so one slot is a 16th note at the beat's own length (the
   tempo may drift: each beat is divided on its own). Bars are :attr:`BeatGrid.beats_per_bar`
   beats; bar 0 starts on the analysis' first downbeat, or earlier: the beats before it are
   padded back to a whole bar (a pick-up starts with rests), and beats are extrapolated at the
   median beat length before the first and after the last beat, so every note has a place.
   Without beats the grid is the song's tempo from 0 s (120 BPM when that is unknown).
2. **Snap** (:func:`quantise`). Onset and end of a note go to the nearest slot. A note shorter
   than :data:`MIN_NOTE_SLOTS` of a slot (well under a 16th) is dropped: it cannot be written
   on a 16th grid and is mostly detection noise. A note that snaps to no length gets one slot.
3. **One line** per staff. Notes starting on the same slot: the highest one is kept (the
   melody is the top voice: "skyline"). A note still sounding when the next one starts ends
   there. A gap of up to :data:`LEGATO_SLOTS` before the next note is given to the note
   (played legato, read as held: no 16th rests between every note of a phrase).
4. **Bars** (:func:`bars_of`). Notes crossing a bar line are cut there and tied. The time
   nothing sounds becomes rests.
5. **Writable values** (:func:`split_value`). A length in a bar is written as the largest
   value that keeps the beat visible: notes off the beat stay inside their beat, a note on a
   beat may be 1–4 beats long but crosses the middle of a 4/4 bar only from beat 1; dotted
   values (dotted 8th, quarter, half) where they fit exactly; what is left is tied on. Rests
   are never dotted and start on a multiple of their own value; an empty bar is one whole-bar
   rest.

Everything is in slots (int); times in seconds only go in through :class:`BeatGrid`.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field

#: Slots per beat: one slot is a 16th note when the beat is a quarter note.
SLOTS_PER_BEAT = 4
#: A note shorter than this (in slots) is dropped.
MIN_NOTE_SLOTS = 0.6
#: A rest of at most this many slots before the next note is given to the note before it.
LEGATO_SLOTS = 1
#: The note values (in slots) with their dots: 16 whole … 1 sixteenth; 12/6/3 dotted.
NOTE_VALUES = (16, 12, 8, 6, 4, 3, 2, 1)
REST_VALUES = (16, 8, 4, 2, 1)
DOTTED = {12: 8, 6: 4, 3: 2}
#: The longest stretch a grid covers (seconds): the 2 h import ceiling with room to spare.
#: Times outside ±this are clamped, so a broken time can never grow the grid without end.
MAX_GRID_SECONDS = 3 * 3600.0
#: The most beats a grid extrapolates (before the first and after the last analysis beat).
MAX_EXTRA_BEATS = 60_000
#: The most bars :func:`bars_of` makes.
MAX_BAR_COUNT = 20_000


def _round(x: float) -> int:
    """Half away from the grid's past: 2.5 → 3 (Python's round() would give 2)."""
    return int(math.floor(x + 0.5))


def _clamp_time(t, default: float) -> float:
    """``t`` as a finite float within ±:data:`MAX_GRID_SECONDS` (``default`` when it is none)."""
    try:
        t = float(t)
    except (TypeError, ValueError, OverflowError):
        return default
    if math.isnan(t):
        return default
    return max(-MAX_GRID_SECONDS, min(MAX_GRID_SECONDS, t))


class BeatGrid:
    """Seconds ↔ slots on the analysis' beats (see the module doc, step 1)."""

    def __init__(self, beats, beats_per_bar: int = 4, *, first_downbeat: float | None = None,
                 tempo_bpm: float | None = None, start: float = 0.0, end: float = 0.0):
        try:
            bpb = int(beats_per_bar or 4)
        except (TypeError, ValueError, OverflowError):
            bpb = 4
        self.beats_per_bar = max(1, min(16, bpb))
        finite: list[float] = []
        for b in beats or ():
            try:
                b = float(b)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(b) and -MAX_GRID_SECONDS <= b <= MAX_GRID_SECONDS:
                finite.append(b)
        clean: list[float] = []
        for b in sorted(finite):
            if not clean or b > clean[-1] + 1e-3:
                clean.append(b)
        if len(clean) < 2:
            try:
                bpm = float(tempo_bpm or 0)
            except (TypeError, ValueError, OverflowError):
                bpm = 0.0
            bpm = bpm if math.isfinite(bpm) and bpm > 0 else 120.0
            bpm = max(20.0, min(400.0, bpm))
            beat = 60.0 / bpm
            clean = [0.0, beat]
            first_downbeat = 0.0
        diffs = sorted(clean[i + 1] - clean[i] for i in range(len(clean) - 1))
        self.beat_length = max(0.05, diffs[len(diffs) // 2])
        # the downbeat phase: the beat nearest the first downbeat starts a bar
        d = 0
        try:
            first_downbeat = None if first_downbeat is None else float(first_downbeat)
        except (TypeError, ValueError, OverflowError):
            first_downbeat = None
        if first_downbeat is not None and math.isfinite(first_downbeat):
            k = min(range(len(clean)), key=lambda i: abs(clean[i] - first_downbeat))
            if abs(clean[k] - first_downbeat) <= self.beat_length / 2:
                d = k
        pre = (-d) % self.beats_per_bar
        # and whole bars more while something starts before the first beat
        start, end = _clamp_time(start, 0.0), _clamp_time(end, 0.0)
        bar_s = self.beats_per_bar * self.beat_length
        lead = clean[0] - pre * self.beat_length
        if lead > start + 1e-6:
            # whole bars more (counted, not looped: a far-off start cannot spin), capped
            more = min(math.ceil((lead - start - 1e-6) / bar_s), MAX_EXTRA_BEATS // self.beats_per_bar)
            pre += max(0, more) * self.beats_per_bar
        grid = [clean[0] - (pre - i) * self.beat_length for i in range(pre)] + clean
        if grid[-1] < end + self.beat_length:
            more = min(math.ceil((end + self.beat_length - grid[-1]) / self.beat_length), MAX_EXTRA_BEATS)
            last = grid[-1]
            grid.extend(last + (i + 1) * self.beat_length for i in range(max(0, more)))
        # the last bar complete
        while (len(grid) - 1) % self.beats_per_bar:
            grid.append(grid[-1] + self.beat_length)
        self.beats = grid

    @property
    def bar_slots(self) -> int:
        return self.beats_per_bar * SLOTS_PER_BEAT

    @property
    def bar_count(self) -> int:
        return max(1, (len(self.beats) - 1) // self.beats_per_bar)

    def time_to_slot(self, t: float) -> float:
        b = self.beats
        t = _clamp_time(t, b[0])
        k = max(0, min(len(b) - 2, bisect_right(b, t) - 1))
        frac = (t - b[k]) / (b[k + 1] - b[k])
        return (k + frac) * SLOTS_PER_BEAT

    def slot_to_time(self, slot: float) -> float:
        b = self.beats
        k = max(0, min(len(b) - 2, int(math.floor(slot / SLOTS_PER_BEAT))))
        frac = slot / SLOTS_PER_BEAT - k
        return b[k] + frac * (b[k + 1] - b[k])


@dataclass(frozen=True)
class GridNote:
    """A note on the grid: ``onset`` and ``end`` in slots from the start of bar 0; ``source`` is
    the index of the note it came from (to find its tab position)."""
    onset: int
    end: int
    midi: int
    source: int = -1

    @property
    def length(self) -> int:
        return self.end - self.onset


def quantise(notes, grid: BeatGrid) -> list[GridNote]:
    """``notes`` (objects with ``start``, ``end`` in seconds and ``midi``) as one line on the grid
    (module doc, steps 2 and 3), in time order."""
    snapped: list[GridNote] = []
    for i, n in enumerate(notes):
        try:
            s, e, midi = float(n.start), float(n.end), int(n.midi)
        except (TypeError, ValueError, AttributeError):
            continue
        if not (math.isfinite(s) and math.isfinite(e)) or e <= s or not 0 <= midi <= 127:
            continue
        if abs(s) > MAX_GRID_SECONDS or abs(e) > MAX_GRID_SECONDS:
            continue  # no song is that long: a broken time
        a, b = grid.time_to_slot(s), grid.time_to_slot(e)
        if b - a < MIN_NOTE_SLOTS:
            continue
        on = _round(a)
        snapped.append(GridNote(on, max(on + 1, _round(b)), midi, i))
    # the highest note of those starting together
    snapped.sort(key=lambda g: (g.onset, -g.midi))
    line: list[GridNote] = []
    for g in snapped:
        if line and line[-1].onset == g.onset:
            continue
        line.append(g)
    out: list[GridNote] = []
    for k, g in enumerate(line):
        end = g.end
        if k + 1 < len(line):
            nxt = line[k + 1].onset
            if end > nxt or 0 < nxt - end <= LEGATO_SLOTS:
                end = nxt
        out.append(GridNote(g.onset, end, g.midi, g.source))
    return out


@dataclass(frozen=True)
class Event:
    """One written note or rest in a bar: ``slot`` from the bar's start, ``value`` in slots (a
    member of NOTE_VALUES / REST_VALUES or the whole bar for a whole-bar rest), ``midi`` None for
    a rest. ``tie`` = tied to the next event (the same pitch); ``tied`` = the tie ends here."""
    slot: int
    value: int
    midi: int | None = None
    tie: bool = False
    tied: bool = False
    source: int = -1
    bar_rest: bool = False

    @property
    def is_rest(self) -> bool:
        return self.midi is None

    @property
    def dots(self) -> int:
        return 1 if self.value in DOTTED and not self.bar_rest else 0

    @property
    def base(self) -> int:
        """The undotted value: 16 whole, 8 half, 4 quarter, 2 eighth, 1 sixteenth."""
        if self.bar_rest:
            return 16
        return DOTTED.get(self.value, self.value)

    @property
    def beat(self) -> int:
        return self.slot // SLOTS_PER_BEAT


@dataclass
class Bar:
    index: int
    events: list = field(default_factory=list)

    @property
    def notes(self) -> list:
        return [e for e in self.events if not e.is_rest]


def _fits(s: int, v: int, bar: int, beats_per_bar: int, rest: bool) -> bool:
    end = s + v
    if end > bar:
        return False
    if rest and s % (DOTTED.get(v, v)) != 0:
        return False
    if s % SLOTS_PER_BEAT:
        # off the beat: stays inside its beat
        return end <= (s // SLOTS_PER_BEAT + 1) * SLOTS_PER_BEAT
    if beats_per_bar % 2 == 0:
        half = bar // 2
        if s < half < end:
            # across the middle of the bar only from beat 1: the whole bar or a dotted half
            return s == 0 and v in (bar, bar - SLOTS_PER_BEAT) and (rest is False or v == bar)
    return True


def split_value(slot: int, length: int, beats_per_bar: int = 4, rest: bool = False) -> list[int]:
    """``length`` slots from ``slot`` in a bar as writable values (module doc, step 5)."""
    bar = beats_per_bar * SLOTS_PER_BEAT
    values = REST_VALUES if rest else NOTE_VALUES
    out: list[int] = []
    s, left = slot, length
    while left > 0:
        for v in values:
            if v <= left and _fits(s, v, bar, beats_per_bar, rest):
                break
        else:
            v = 1
        out.append(v)
        s += v
        left -= v
    return out


def bars_of(line: list[GridNote], grid: BeatGrid, bar_count: int | None = None) -> list[Bar]:
    """The line cut into bars with ties and rests (module doc, steps 4 and 5)."""
    bar_len = grid.bar_slots
    bpb = grid.beats_per_bar
    last = max((g.end for g in line), default=0)
    n = bar_count if bar_count is not None else max(1, -(-last // bar_len))
    n = max(1, min(int(n), MAX_BAR_COUNT))
    bars = [Bar(i) for i in range(n)]
    k = 0
    for b in bars:
        b0, b1 = b.index * bar_len, (b.index + 1) * bar_len
        at = b0
        pieces: list[tuple] = []  # (start, end, GridNote | None)
        while k < len(line) and line[k].end <= b0:
            k += 1
        j = k
        while j < len(line) and line[j].onset < b1:
            g = line[j]
            s, e = max(g.onset, b0), min(g.end, b1)
            if s > at:
                pieces.append((at, s, None))
            pieces.append((s, e, g))
            at = e
            j += 1
        if at < b1:
            pieces.append((at, b1, None))
        if len(pieces) == 1 and pieces[0][2] is None:
            b.events.append(Event(0, bar_len, None, bar_rest=True))
            continue
        for s, e, g in pieces:
            vals = split_value(s - b0, e - s, bpb, rest=g is None)
            pos = s - b0
            for idx, v in enumerate(vals):
                if g is None:
                    b.events.append(Event(pos, v))
                else:
                    first, final = idx == 0, idx == len(vals) - 1
                    b.events.append(Event(pos, v, g.midi, tie=(not final) or g.end > b1,
                                          tied=(not first) or g.onset < b0, source=g.source))
                pos += v
    return bars


def beam_groups(bar: Bar) -> list[list[int]]:
    """Indices of the events beamed together: 8ths and 16ths (dotted 8ths too) in a row inside
    one beat, two or more."""
    groups: list[list[int]] = []
    cur: list[int] = []
    for i, e in enumerate(bar.events):
        ok = not e.is_rest and e.base <= 2
        if ok and cur and bar.events[cur[-1]].beat == e.beat:
            cur.append(i)
            continue
        if len(cur) > 1:
            groups.append(cur)
        cur = [i] if ok else []
    if len(cur) > 1:
        groups.append(cur)
    return groups


def chord_marks(timeline, grid: BeatGrid, bar_count: int) -> list[tuple[int, int, object]]:
    """The chord changes as (bar, slot in the bar, chord): each chord at the beat nearest its
    start, a chord the same as the one before left out (also when it was cut by a section)."""
    out: list[tuple[int, int, object]] = []
    last = None
    bar_len = grid.bar_slots
    for c in timeline or ():
        chord = getattr(c, "chord", None)
        if chord is None:
            last = None
            continue
        try:
            start = float(c.start)
        except (TypeError, ValueError, OverflowError, AttributeError):
            continue
        if not math.isfinite(start):
            continue
        name = f"{chord}"
        if name == last:
            continue
        slot = _round(grid.time_to_slot(start) / SLOTS_PER_BEAT) * SLOTS_PER_BEAT
        bar, at = divmod(max(0, slot), bar_len)
        if bar >= bar_count:
            break
        if out and out[-1][0] == bar and out[-1][1] == at:
            out[-1] = (bar, at, chord)
        else:
            out.append((bar, at, chord))
        last = name
    return out
