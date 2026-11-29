"""Guitar tab position mapper (dynamic programming over playable fretboard positions), beginner
melody simplification and 6-string tab helpers (port of tab.dart).

Dart's FormatException / ArgumentError / RangeError are ``ValueError`` here. The Dart named factory
``TabNote.outOfRange`` is ``TabNote.make_out_of_range`` (the field ``out_of_range`` takes the name).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from chords.melody import MelodyNote
from chords.theory import Note

__all__ = ["standard_guitar_tuning", "TabNote", "TabMapper"]

#: Standard 6-string guitar open-string MIDI pitches, low E2 (string 0) to high E4 (string 5).
standard_guitar_tuning = (40, 45, 50, 55, 59, 64)

_MIN_OUT_OF_RANGE_MIDI = -24
_MAX_OUT_OF_RANGE_MIDI = 151
_SAME_STRING_OVERLAP_PENALTY = 1e6
_MAX_RINGING_FOR_RESOLVE = 6


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


@dataclass(frozen=True)
class TabNote:
    """A melody note on a guitar fretboard (`string` 0..5 low E..high e, `fret` relative to the capo),
    or flagged `out_of_range` (string = fret = -1)."""
    start: float
    end: float
    string: int
    fret: int
    midi: int
    confidence: float = 1.0
    out_of_range: bool = False

    def __post_init__(self):
        object.__setattr__(self, "start", float(self.start))
        object.__setattr__(self, "end", float(self.end))
        object.__setattr__(self, "confidence", float(self.confidence))
        if not math.isfinite(self.start) or self.start < 0:
            raise ValueError(f"start must be finite and >= 0: {self.start}")
        if not math.isfinite(self.end) or self.end < self.start:
            raise ValueError(f"end must be finite and >= start: {self.end}")
        if not math.isfinite(self.confidence) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence must be finite and in 0..1: {self.confidence}")
        if self.out_of_range:
            if not _MIN_OUT_OF_RANGE_MIDI <= self.midi <= _MAX_OUT_OF_RANGE_MIDI:
                raise ValueError(f"midi {self.midi} not in {_MIN_OUT_OF_RANGE_MIDI}..{_MAX_OUT_OF_RANGE_MIDI}")
            object.__setattr__(self, "string", -1)
            object.__setattr__(self, "fret", -1)
            return
        if not 0 <= self.string <= 5:
            raise ValueError(f"string {self.string} not in 0..5")
        if not 0 <= self.fret <= 24:
            raise ValueError(f"fret {self.fret} not in 0..24")
        if not 0 <= self.midi <= 127:
            raise ValueError(f"midi {self.midi} not in 0..127")

    @classmethod
    def make_out_of_range(cls, start: float, end: float, midi: int, confidence: float = 1.0) -> "TabNote":
        """Dart `TabNote.outOfRange(...)`: a flagged note without a fretboard position."""
        return TabNote(start=start, end=end, string=-1, fret=-1, midi=midi, confidence=confidence, out_of_range=True)

    @property
    def is_playable(self) -> bool:
        return not self.out_of_range

    @property
    def duration(self) -> float:
        return self.end - self.start

    def sounding_midi(self, tuning=standard_guitar_tuning, capo: int = 0) -> int | None:
        if self.out_of_range:
            return None
        if len(tuning) != 6:
            raise ValueError("tuning must have 6 string MIDI pitches")
        return tuning[self.string] + capo + self.fret

    def to_json(self) -> dict:
        out = {"start": self.start, "end": self.end, "string": self.string, "fret": self.fret, "midi": self.midi,
               "confidence": self.confidence}
        if self.out_of_range:
            out["out_of_range"] = True
        return out

    @classmethod
    def from_json(cls, json: dict) -> "TabNote":
        raw_start, raw_end = json.get("start"), json.get("end")
        raw_string, raw_fret, raw_midi = json.get("string"), json.get("fret"), json.get("midi")
        raw_conf, raw_oor = json.get("confidence"), json.get("out_of_range")
        if (not _is_num(raw_start) or not _is_num(raw_end) or not _is_int(raw_string) or not _is_int(raw_fret)
                or not _is_int(raw_midi)):
            raise ValueError(f"Invalid TabNote JSON: {json}")
        if raw_conf is not None and not _is_num(raw_conf):
            raise ValueError(f"Invalid TabNote confidence: {json}")
        if raw_oor is not None and not isinstance(raw_oor, bool):
            raise ValueError(f"Invalid TabNote out_of_range: {json}")
        start, end = float(raw_start), float(raw_end)
        confidence = float(raw_conf) if raw_conf is not None else 1.0
        oor = bool(raw_oor) if raw_oor is not None else False
        if (not math.isfinite(start) or start < 0 or not math.isfinite(end) or end < start
                or not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0):
            raise ValueError(f"TabNote values out of range: {json}")
        if oor:
            if raw_string != -1 or raw_fret != -1:
                raise ValueError(f"Out-of-range TabNote must use string/fret -1: {json}")
            if not _MIN_OUT_OF_RANGE_MIDI <= raw_midi <= _MAX_OUT_OF_RANGE_MIDI:
                raise ValueError(f"Out-of-range TabNote midi outside {_MIN_OUT_OF_RANGE_MIDI}.."
                                 f"{_MAX_OUT_OF_RANGE_MIDI}: {json}")
            return TabNote(start=start, end=end, string=-1, fret=-1, midi=raw_midi, confidence=confidence,
                           out_of_range=True)
        if not 0 <= raw_string <= 5 or not 0 <= raw_fret <= 24 or not 0 <= raw_midi <= 127:
            raise ValueError(f"TabNote position out of range: {json}")
        return TabNote(start=start, end=end, string=raw_string, fret=raw_fret, midi=raw_midi, confidence=confidence)

    def __str__(self) -> str:
        if self.out_of_range:
            return f"TabNote({self.start}..{self.end}, midi: {self.midi}, outOfRange)"
        return f"TabNote({self.start}..{self.end}, s{self.string}:f{self.fret}, midi: {self.midi})"


# DP state: (string, fret, anchor)
def _unary_cost(st, beginner: bool) -> float:
    string, fret, anchor = st
    if fret == 0:
        base = 0.0 if beginner else 0.2
        anchor_penalty = 0.0 if anchor == 1 else (1.5 if beginner else 0.8) * (anchor - 1)
        return base + anchor_penalty
    offset = fret - anchor
    stretch_penalty = 2.0 if offset >= 4 else 0.0
    if beginner:
        high_penalty = 0.25 * (fret - 7) if fret > 7 else 0.0
        return 0.6 + 0.18 * fret + high_penalty + stretch_penalty
    return 0.05 * fret + stretch_penalty


def _transition_cost(prev, curr, same_midi: bool, is_overlapping: bool, is_phrase_break: bool,
                     beginner: bool) -> float:
    ds = abs(curr[0] - prev[0])
    da = abs(curr[2] - prev[2])
    if is_phrase_break:
        return 0.15 * da + 0.1 * ds
    overlap_penalty = _SAME_STRING_OVERLAP_PENALTY if (is_overlapping and prev[0] == curr[0]) else 0.0
    shift_cost = 0.0 if da == 0 else (22.0 if beginner else 18.0) + 3.5 * da
    string_cost = 0.0 if ds == 0 else (0.5 if ds == 1 else 0.5 + 1.8 * (ds - 1))
    fret_move = 0.2 * abs(curr[1] - prev[1]) if (prev[1] > 0 and curr[1] > 0) else 0.0
    repeat_switch = 3.0 if (same_midi and not is_overlapping and (prev[0] != curr[0] or prev[1] != curr[1])) else 0.0
    return overlap_penalty + shift_cost + string_cost + fret_move + repeat_switch


def _validate_tuning(tuning) -> None:
    if len(tuning) != 6:
        raise ValueError("tuning must have 6 string MIDI pitches")
    for i in range(6):
        if not 0 <= tuning[i] <= 127:
            raise ValueError(f"tuning[{i}] = {tuning[i]} not in 0..127")


def _sort_chronologically(notes) -> list:
    notes = list(notes)
    ordered = True
    for i in range(1, len(notes)):
        a, b = notes[i - 1], notes[i]
        if b.start < a.start or (b.start == a.start and b.end < a.end):
            ordered = False
            break
    if ordered:
        return notes
    # Python's sort is stable: ties keep input order like the Dart index tie-break.
    return sorted(notes, key=lambda n: (n.start, n.end))


class TabMapper:
    """Maps MelodyNote sequences onto playable guitar tab positions; beginner melody simplification."""

    @staticmethod
    def string_labels(tuning=standard_guitar_tuning, prefer_flat: bool | None = None) -> list[str]:
        """6 string labels low → high, e.g. ['E','A','D','G','B','e'] or ['Eb','Ab','Db','Gb','Bb','eb']."""
        _validate_tuning(tuning)
        if prefer_flat is None:
            flat = any(m % 12 == 10 or (m % 12 == 3 and not any(x % 12 == 11 for x in tuning)) for m in tuning)
        else:
            flat = prefer_flat
        raw = [Note(m % 12, prefer_flat=flat).name for m in tuning]
        if tuning[5] >= 60 or tuning[5] % 12 == tuning[0] % 12:
            raw[5] = raw[5].lower()
        return raw

    @staticmethod
    def simplify(notes, tempo_bpm: float, max_repeat_gap: float | None = None, transpose: int = 0) -> list:
        """Beginner simplification in chronological order: drops notes shorter than 75% of an eighth,
        merges same-pitch repeats within `max_repeat_gap` (default half an eighth), optional transpose."""
        if not _is_num(tempo_bpm) or not math.isfinite(tempo_bpm) or tempo_bpm <= 0:
            raise ValueError(f"tempoBpm must be finite and > 0: {tempo_bpm}")
        if max_repeat_gap is not None and (not math.isfinite(max_repeat_gap) or max_repeat_gap < 0):
            raise ValueError(f"maxRepeatGap must be finite and >= 0: {max_repeat_gap}")
        if not -24 <= transpose <= 24:
            raise ValueError(f"transpose {transpose} not in -24..24")
        if not notes:
            return []
        eighth = 30.0 / tempo_bpm
        min_span = eighth * 0.75
        repeat_gap = max_repeat_gap if max_repeat_gap is not None else eighth * 0.5
        ordered = _sort_chronologically(notes)
        kept: list[MelodyNote] = []
        next_idx = 0
        for i, note in enumerate(ordered):
            while next_idx < len(ordered) and ordered[next_idx].start <= note.start + 1e-9:
                next_idx += 1
            if next_idx < len(ordered):
                ioi = ordered[next_idx].start - note.start
                span = ioi if ioi > note.duration else note.duration
            else:
                span = note.duration
            if span + 1e-9 < min_span:
                continue
            target = note.midi + transpose
            if target < 0 or target > 127:
                continue
            shifted = note if transpose == 0 else note.copy_with(midi=target)
            if kept:
                prev = kept[-1]
                gap = shifted.start - prev.end
                if prev.midi == shifted.midi and gap <= repeat_gap + 1e-9:
                    merged_end = shifted.end if shifted.end > prev.end else prev.end
                    w_prev = prev.duration if prev.duration > 0 else 1.0
                    w_cur = shifted.duration if shifted.duration > 0 else 1.0
                    w_total = w_prev + w_cur
                    kept[-1] = MelodyNote(
                        start=prev.start, end=merged_end, midi=prev.midi,
                        cents=min(100.0, max(-100.0, (prev.cents * w_prev + shifted.cents * w_cur) / w_total)),
                        velocity=prev.velocity if prev.velocity > shifted.velocity else shifted.velocity,
                        confidence=min(1.0, max(0.0, (prev.confidence * w_prev + shifted.confidence * w_cur) / w_total)),
                    )
                    continue
            kept.append(shifted)
        return kept

    @staticmethod
    def map(notes, tuning=standard_guitar_tuning, capo: int = 0, max_fret: int = 15, beginner: bool = True,
            transpose: int = 0, phrase_gap_seconds: float = 0.5, drop_out_of_range: bool = False) -> list[TabNote]:
        """Maps notes onto (string, fret) positions minimising hand movement (Viterbi DP), chronological
        order; unplayable notes become out-of-range TabNotes (or are dropped)."""
        _validate_tuning(tuning)
        if not 0 <= capo <= 12:
            raise ValueError(f"capo {capo} not in 0..12")
        if not 0 <= max_fret <= 24:
            raise ValueError(f"maxFret {max_fret} not in 0..24")
        if not -24 <= transpose <= 24:
            raise ValueError(f"transpose {transpose} not in -24..24")
        if not math.isfinite(phrase_gap_seconds) or phrase_gap_seconds < 0:
            raise ValueError(f"phraseGapSeconds must be finite and >= 0: {phrase_gap_seconds}")
        if not notes:
            return []

        ordered = _sort_chronologically(notes)
        open_midi = [tuning[s] + capo for s in range(6)]
        max_anchor = 1 if max_fret <= 3 else max_fret - 3

        playable_order: list[int] = []
        playable_states: list[list] = []
        target_midis = [0] * len(ordered)
        for i, note in enumerate(ordered):
            target = note.midi + transpose
            target_midis[i] = target
            if target < 0 or target > 127:
                continue
            states = []
            for s in range(6):
                f = target - open_midi[s]
                if f < 0 or f > max_fret:
                    continue
                if f == 0:
                    for a in range(1, max_anchor + 1):
                        states.append((s, 0, a))
                elif f <= 4:
                    states.append((s, f, 1))
                    hi = f if f < max_anchor else max_anchor
                    for a in range(2, hi + 1):
                        states.append((s, f, a))
                else:
                    lo = f - 4 if f - 4 > 2 else 2
                    hi = f if f < max_anchor else max_anchor
                    for a in range(lo, hi + 1):
                        states.append((s, f, a))
            if states:
                playable_order.append(i)
                playable_states.append(states)

        chosen: list = [None] * len(ordered)
        if playable_order:
            p_count = len(playable_order)
            back_pointers: list[list[int]] = [[] for _ in range(p_count)]
            prev_states = playable_states[0]
            prev_cost = [_unary_cost(st, beginner) for st in prev_states]
            for k in range(1, p_count):
                prev_note = ordered[playable_order[k - 1]]
                curr_note = ordered[playable_order[k]]
                is_overlapping = curr_note.start + 1e-9 < prev_note.end
                is_phrase_break = not is_overlapping and (curr_note.start - prev_note.end) >= phrase_gap_seconds
                same_midi = target_midis[playable_order[k]] == target_midis[playable_order[k - 1]]
                curr_states = playable_states[k]
                curr_cost = [0.0] * len(curr_states)
                back = [0] * len(curr_states)
                for j, cs in enumerate(curr_states):
                    unary = _unary_cost(cs, beginner)
                    best = math.inf
                    best_prev = 0
                    for p, ps in enumerate(prev_states):
                        total = prev_cost[p] + _transition_cost(ps, cs, same_midi, is_overlapping, is_phrase_break,
                                                                beginner)
                        if total < best:
                            best = total
                            best_prev = p
                    curr_cost[j] = best + unary
                    back[j] = best_prev
                back_pointers[k] = back
                prev_states = curr_states
                prev_cost = curr_cost

            best_last = 0
            best_last_cost = prev_cost[0]
            for j in range(1, len(prev_cost)):
                if prev_cost[j] < best_last_cost:
                    best_last_cost = prev_cost[j]
                    best_last = j
            idx = best_last
            for k in range(p_count - 1, -1, -1):
                chosen[playable_order[k]] = playable_states[k][idx]
                if k > 0:
                    idx = back_pointers[k][idx]

            TabMapper._resolve_multi_note_overlaps(ordered, playable_order, playable_states, target_midis, chosen,
                                                   phrase_gap_seconds, beginner)

        result: list[TabNote] = []
        for i, note in enumerate(ordered):
            target = target_midis[i]
            st = chosen[i]
            if st is None:
                if not drop_out_of_range:
                    result.append(TabNote.make_out_of_range(start=note.start, end=note.end, midi=target,
                                                            confidence=note.confidence))
            else:
                result.append(TabNote(start=note.start, end=note.end, string=st[0], fret=st[1], midi=target,
                                      confidence=note.confidence))
        return result

    @staticmethod
    def map_simplified(notes, tempo_bpm: float, tuning=standard_guitar_tuning, capo: int = 0, max_fret: int = 15,
                       beginner: bool = True, transpose: int = 0, max_repeat_gap: float | None = None,
                       phrase_gap_seconds: float = 0.5, drop_out_of_range: bool = False) -> list[TabNote]:
        simplified = TabMapper.simplify(notes, tempo_bpm=tempo_bpm, max_repeat_gap=max_repeat_gap)
        return TabMapper.map(simplified, tuning=tuning, capo=capo, max_fret=max_fret, beginner=beginner,
                             transpose=transpose, phrase_gap_seconds=phrase_gap_seconds,
                             drop_out_of_range=drop_out_of_range)

    @staticmethod
    def _resolve_multi_note_overlaps(ordered, playable_order, playable_states, target_midis, chosen,
                                     phrase_gap_seconds, beginner) -> None:
        p_count = len(playable_order)
        if p_count < 3:
            return
        active: list[int] = []
        max_duration = 0.0

        def local_cost(k, st):
            cost = _unary_cost(st, beginner)
            note = ordered[playable_order[k]]
            if k > 0:
                prev_note = ordered[playable_order[k - 1]]
                prev_st = chosen[playable_order[k - 1]]
                ov = note.start + 1e-9 < prev_note.end
                pb = not ov and (note.start - prev_note.end) >= phrase_gap_seconds
                cost += _transition_cost(prev_st, st, target_midis[playable_order[k]] == target_midis[playable_order[k - 1]],
                                         ov, pb, beginner)
            if k + 1 < p_count:
                next_note = ordered[playable_order[k + 1]]
                next_st = chosen[playable_order[k + 1]]
                ov = next_note.start + 1e-9 < note.end
                pb = not ov and (next_note.start - note.end) >= phrase_gap_seconds
                cost += _transition_cost(st, next_st, target_midis[playable_order[k + 1]] == target_midis[playable_order[k]],
                                         ov, pb, beginner)
            return cost

        def occupied_mask_for(target_k, known_active=None, extra_mask=0):
            target_note = ordered[playable_order[target_k]]
            mask = extra_mask
            if known_active is not None:
                for m in known_active:
                    if m == target_k:
                        continue
                    other = ordered[playable_order[m]]
                    if target_note.start + 1e-9 < other.end and other.start + 1e-9 < target_note.end:
                        mask |= 1 << chosen[playable_order[m]][0]
            else:
                for m in range(target_k - 1, -1, -1):
                    other = ordered[playable_order[m]]
                    if other.start + max_duration <= target_note.start + 1e-9:
                        break
                    if other.end > target_note.start + 1e-9 and other.start + 1e-9 < target_note.end:
                        mask |= 1 << chosen[playable_order[m]][0]
            for m in range(target_k + 1, p_count):
                other = ordered[playable_order[m]]
                if other.start + 1e-9 >= target_note.end:
                    break
                mask |= 1 << chosen[playable_order[m]][0]
            return mask

        def best_free_state(target_k, occupied_mask):
            best_st = None
            best_cost = math.inf
            for cand in playable_states[target_k]:
                if occupied_mask & (1 << cand[0]):
                    continue
                c = local_cost(target_k, cand)
                if c < best_cost:
                    best_cost = c
                    best_st = cand
            return None if best_st is None else (best_st, best_cost)

        for k in range(p_count):
            note_idx = playable_order[k]
            note = ordered[note_idx]
            if note.duration > max_duration:
                max_duration = note.duration
            active[:] = [m for m in active if not ordered[playable_order[m]].end <= note.start + 1e-9]
            if len(active) >= _MAX_RINGING_FOR_RESOLVE:
                continue
            if active:
                cur_st = chosen[note_idx]
                colliding = [m for m in active if chosen[playable_order[m]][0] == cur_st[0]]
                if colliding:
                    mask_k = occupied_mask_for(k, known_active=active)
                    move_k = best_free_state(k, mask_k)
                    move_prev = None
                    prev_k = None
                    if len(colliding) == 1:
                        prev_k = colliding[0]
                        mask_prev = occupied_mask_for(prev_k, extra_mask=1 << cur_st[0])
                        move_prev = best_free_state(prev_k, mask_prev)
                    if move_k is not None and move_prev is not None and prev_k is not None:
                        delta_k = move_k[1] - local_cost(k, cur_st)
                        delta_prev = move_prev[1] - local_cost(prev_k, chosen[playable_order[prev_k]])
                        if delta_prev < delta_k:
                            chosen[playable_order[prev_k]] = move_prev[0]
                        else:
                            chosen[note_idx] = move_k[0]
                    elif move_k is not None:
                        chosen[note_idx] = move_k[0]
                    elif move_prev is not None and prev_k is not None:
                        chosen[playable_order[prev_k]] = move_prev[0]
            active.append(k)
