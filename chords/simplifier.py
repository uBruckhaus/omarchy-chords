"""Beginner song simplifier (port of simplifier.dart): searches ``(transpose, capo)`` so the sounding
key stays the same while the played shapes are as easy as possible, optionally reducing
extended/slash chords, and converts audio timelines into bar-per-line sheets."""

from __future__ import annotations

import math
from dataclasses import dataclass

from chords.song import ChordPlacement, SectionKind, Song, SongLine, SongSection, TimedChord
from chords.theory import Chord, ChordQuality, KeyMode, MusicalKey

__all__ = ["SimplifyResult", "Simplifier"]


@dataclass(frozen=True)
class SimplifyResult:
    """Result of Simplifier.simplify."""

    capo: int            # recommended capo fret (0..max_capo)
    shift: int           # semitone shift applied to the written chord shapes
    song: Song           # simplified song with updated chords, key and capo
    before_score: float  # difficulty of the input song
    after_score: float   # difficulty of ``song``

    def to_json(self) -> dict:
        return {
            "capo": self.capo,
            "shift": self.shift,
            "before_score": self.before_score,
            "after_score": self.after_score,
            "song": self.song.to_json(),
        }


def _round4(v: float) -> float:
    # Dart's round(): half away from zero
    scaled = v * 10000
    r = math.floor(abs(scaled) + 0.5)
    return (r if scaled >= 0 else -r) / 10000


class Simplifier:
    """Beginner chord difficulty table and capo/transpose simplifier (static methods only)."""

    # Tier 1: foundational open beginner chords (score 1.0).
    _tier1 = frozenset({"C", "G", "D", "A", "E", "Am", "Em", "Dm"})

    # Tier 2: comfortable open 7ths, maj7s, sus, add9 (score 1.8).
    _tier2 = frozenset({
        "A7", "D7", "E7", "G7", "C7", "Am7", "Em7", "Dm7", "Cmaj7", "Dmaj7", "Amaj7", "Fmaj7", "Cadd9",
        "Dsus2", "Dsus4", "Asus2", "Asus4", "Esus4", "A7sus4", "D7sus4", "E7sus4",
    })

    # Tier 3: moderate open chords (score 3.0).
    _tier3 = frozenset({
        "B7", "Gmaj7", "Emaj7", "Gsus4", "Csus4", "Csus2", "G7sus4", "G6", "D6", "A6", "E6", "Em6", "Am6",
        "Dm6", "E9", "E5", "A5", "D5", "G5",
    })

    # Common playable open slash chords (score 2.5).
    _easy_slash = frozenset({"G/B", "C/G", "C/E", "D/F#", "D/A", "Am/G", "Am/E", "Em/D", "Em/B", "Em/G", "G/D"})

    @staticmethod
    def chord_difficulty(chord: Chord) -> float:
        """Beginner difficulty score for a single chord (lower is easier)."""
        symbol = str(chord)
        if symbol in Simplifier._tier1:
            return 1.0
        if symbol in Simplifier._tier2:
            return 1.8
        if symbol in Simplifier._easy_slash:
            return 2.5
        if symbol in Simplifier._tier3:
            return 3.0

        if chord.bass is not None:
            base = Chord(root=chord.root, quality=chord.quality, extensions=list(chord.extensions))
            return Simplifier.chord_difficulty(base) + 2.0

        # Standard major/minor barre chords (F, Bm, Bb, F#, Cm, Gm, etc.).
        if not chord.extensions:
            q = chord.quality
            if q in (ChordQuality.major, ChordQuality.minor):
                return 6.5
            if q == ChordQuality.power:
                return 3.5
            if q in (ChordQuality.suspended2, ChordQuality.suspended4):
                return 7.0
            return 8.0

        # Barre 7th / m7 / maj7 vs extended/altered chords.
        if len(chord.extensions) == 1 and chord.extensions[0] in ("7", "maj7", "6", "add9"):
            return 7.5
        return 8.5

    @staticmethod
    def score_song(song: Song) -> float:
        """Overall difficulty score for ``song`` (lower is easier): average chord difficulty plus a small
        penalty per distinct chord shape."""
        chords = song.all_chords
        if not chords:
            return 0.0
        total = 0.0
        distinct = set()
        for c in chords:
            total += Simplifier.chord_difficulty(c)
            distinct.add(str(c))
        avg = total / len(chords)
        return _round4(avg + 0.15 * len(distinct))

    @staticmethod
    def simplify(song: Song, max_capo: int = 7, reduce: bool = False,
                 keep_sounding_key: bool = True) -> SimplifyResult:
        """Finds the easiest ``(transpose, capo)`` combination for ``song``.

        - ``keep_sounding_key`` (default): tries capo 0..max_capo with ``shift = song.capo - capo``.
        - otherwise: all 12 transpositions at capo 0.
        - ``reduce``: simplifies extended/sus/slash chords via Chord.reduce().
        """
        if max_capo < 0 or max_capo > 12:
            raise ValueError(f"max_capo must be in 0..12: {max_capo}")

        before_score = Simplifier.score_song(song)
        if not song.all_chords:
            return SimplifyResult(capo=song.capo, shift=0, song=song, before_score=before_score,
                                  after_score=before_score)

        working = song.map_chords(lambda c: c.reduce()) if reduce else song

        candidates: list[tuple[int, int]] = []
        seen: set = set()

        def add_candidate(capo: int, shift: int) -> None:
            if (capo, shift) not in seen:
                seen.add((capo, shift))
                candidates.append((capo, shift))

        add_candidate(song.capo, 0)
        if keep_sounding_key:
            for capo in range(0, max_capo + 1):
                add_candidate(capo, song.capo - capo)
        else:
            for shift in range(-5, 7):
                add_candidate(0, shift)

        best_song = None
        best_capo = song.capo
        best_shift = 0
        best_after = math.inf

        for capo, shift in candidates:
            if capo == song.capo and shift == 0 and not reduce:
                candidate = song
            else:
                sounding_delta = 0 if keep_sounding_key else (shift + capo - song.capo)
                next_sounding_key = None if song.key is None else song.key.transpose(sounding_delta)
                next_played_key = None if next_sounding_key is None else next_sounding_key.transpose(-capo)
                candidate = Song(
                    title=working.title, artist=working.artist, key=next_sounding_key, capo=capo,
                    tempo=working.tempo,
                    sections=[s.transpose(shift, key=next_played_key) for s in working.sections],
                    timeline=None if working.timeline is None else
                    [t.transpose(sounding_delta, key=next_sounding_key) for t in working.timeline],
                )

            after = Simplifier.score_song(candidate)
            # Never return a result harder than the input song.
            if after > before_score + 1e-9:
                continue
            is_better = (
                best_song is None
                or after < best_after - 1e-9
                or (abs(after - best_after) <= 1e-9
                    and (capo < best_capo or (capo == best_capo and abs(shift) < abs(best_shift))))
            )
            if is_better:
                best_after = after
                best_capo = capo
                best_shift = shift
                best_song = candidate

        return SimplifyResult(
            capo=best_capo, shift=best_shift, song=best_song if best_song is not None else song,
            before_score=before_score, after_score=before_score if best_song is None else best_after,
        )

    @staticmethod
    def from_timeline(timeline, beats, downbeats=None, beats_per_bar: int = 4, title: str = "",
                      artist: str = "", key: MusicalKey | None = None, tempo: float | None = None) -> Song:
        """Converts an engine timeline and beats list into a Song with one bar per line."""
        if beats_per_bar <= 0:
            raise ValueError(f"beats_per_bar must be > 0: {beats_per_bar}")

        ordered = sorted(timeline, key=lambda t: t.start)
        if not ordered:
            return Song(title=title, artist=artist, key=key, tempo=tempo, sections=[], timeline=[])

        total_end = max(t.end for t in ordered)
        bar_starts = Simplifier._compute_bar_starts(beats=list(beats), downbeats=downbeats,
                                                    beats_per_bar=beats_per_bar, total_end=total_end,
                                                    tempo=tempo)

        # Prepend a pickup bar if any sounding chord starts before the first downbeat/bar.
        first_chord_start = next((t.start for t in ordered if t.chord is not None), None)
        if bar_starts and first_chord_start is not None and first_chord_start < bar_starts[0]:
            bar_starts.insert(0, first_chord_start)

        lines = []
        for b, bar_start in enumerate(bar_starts):
            bar_end = bar_starts[b + 1] if b + 1 < len(bar_starts) else total_end
            bar_len = bar_end - bar_start
            if bar_len <= 0:
                continue
            bar_chords: list = []
            for tc in ordered:
                if tc.chord is None:
                    continue
                overlap_start = tc.start if tc.start > bar_start else bar_start
                overlap_end = tc.end if tc.end < bar_end else bar_end
                overlap = overlap_end - overlap_start
                if overlap <= 0:
                    continue
                # Include chords covering at least 15% of the bar (or >= half their own length).
                if overlap >= bar_len * 0.15 or overlap >= tc.duration * 0.5:
                    if not bar_chords or bar_chords[-1] != tc.chord:
                        bar_chords.append(tc.chord)
            if not bar_chords:
                continue
            placements = []
            offset = 0
            for chord in bar_chords:
                placements.append(ChordPlacement(offset=offset, chord=chord))
                offset += len(str(chord)) + 4
            lines.append(SongLine(lyrics="", chords=placements))

        return Song(
            title=title, artist=artist, key=key, tempo=tempo,
            sections=[SongSection(name="Chords", kind=SectionKind.grid, lines=lines)] if lines else [],
            timeline=ordered,
        )

    @staticmethod
    def bar_seconds(beats, tempo: float | None = None, beats_per_bar: int = 4) -> float:
        """The length of a bar in seconds from ``beats`` (median beat × beats_per_bar), else from
        ``tempo``; 2 s when neither is known."""
        if len(beats) >= 3:
            ordered = sorted(beats)
            gaps = sorted(ordered[i] - ordered[i - 1] for i in range(1, len(ordered)))
            median = gaps[len(gaps) // 2]
            if median > 0:
                return median * beats_per_bar
        if tempo is not None and tempo > 0:
            return 60 / tempo * beats_per_bar
        return 2.0

    @staticmethod
    def clean_timeline(timeline, bar_seconds: float, key: MusicalKey | None = None, min_share: float = 0.04,
                       min_bars: int = 2) -> list:
        """The detected timeline with its stray chords folded away: a chord that sounds less than
        ``min_share`` of the song and never ``min_bars`` bars in a row is replaced by the main chord it
        is most like (most shared tones; then one in ``key``'s scale; then a neighbour in the timeline;
        then the longer-sounding one); a blip of at most a bar between two equal main chords becomes
        that chord. Equal neighbours are joined. "No chord" stays as it is. Nothing changes when no
        chord qualifies as main."""
        ordered = sorted(timeline, key=lambda t: t.start)
        sounding = [t for t in ordered if t.chord is not None]
        if not sounding:
            return ordered
        total = 0.0
        for t in sounding:
            total += t.duration
        if total <= 0:
            return ordered

        # time per chord and its longest unbroken run (dicts keep first-appearance order)
        time: dict = {}
        longest: dict = {}
        run_chord = None
        run = 0.0
        last_end = None
        for t in ordered:
            c = t.chord
            if c is not None:
                time[c] = time.get(c, 0.0) + t.duration
            # a gap in the timeline breaks a run
            joined = last_end is not None and abs(t.start - last_end) < 0.05
            last_end = t.end
            if c is not None and c == run_chord and joined:
                run += t.duration
            else:
                run_chord = c
                run = t.duration
            if c is not None and run > longest.get(c, 0.0):
                longest[c] = run
        main = [c for c in time
                if time[c] / total >= min_share or longest.get(c, 0.0) >= min_bars * bar_seconds * 0.9]
        if not main or len(main) == len(time):
            return Simplifier._join(ordered)
        main_set = set(main)

        scale = None
        if key is not None:
            steps = (0, 2, 3, 5, 7, 8, 10) if key.mode == KeyMode.minor else (0, 2, 4, 5, 7, 9, 11)
            scale = {(key.root.pitch_class + i) % 12 for i in steps}

        out = []
        for i, t in enumerate(ordered):
            c = t.chord
            if c is None or c in main_set:
                out.append(t)
                continue

            def near_main(step: int):
                j = i + step
                while 0 <= j < len(ordered):
                    n = ordered[j].chord
                    # silence ("no chord") ends the search: the chord stands on its own there
                    if n is None:
                        return None
                    if n in main_set:
                        return n
                    j += step
                return None

            before = near_main(-1)
            after = near_main(1)
            # a short blip inside one chord (the same before and after) is that chord
            if before is not None and before == after and t.duration <= bar_seconds * 1.05:
                out.append(TimedChord(t.start, t.end, chord=before, confidence=t.confidence))
                continue
            neighbours = {n for n in (before, after) if n is not None}
            tones = set(c.pitch_classes)

            def score(m: Chord) -> float:
                m_tones = set(m.pitch_classes)
                return (len(tones & m_tones) * 10.0
                        + (3 if scale is not None and m_tones <= scale else 0)
                        + (2 if m in neighbours else 0)
                        + time[m] / total)

            best = main[0]
            for m in main[1:]:
                if score(m) > score(best):
                    best = m
            out.append(TimedChord(t.start, t.end, chord=best, confidence=t.confidence))
        return Simplifier._join(out)

    @staticmethod
    def main_chords(timeline, bar_seconds: float, key: MusicalKey | None = None) -> list:
        """The chords sounding most in the song, after clean_timeline, in order of first appearance."""
        seen = set()
        out = []
        for t in Simplifier.clean_timeline(timeline, bar_seconds=bar_seconds, key=key):
            if t.chord is not None and t.chord not in seen:
                seen.add(t.chord)
                out.append(t.chord)
        return out

    @staticmethod
    def _join(items) -> list:
        out: list = []
        for t in items:
            last = out[-1] if out else None
            # only sounding chords are joined ("no chord" stays as the engine gave it)
            if last is not None and t.chord is not None and last.chord == t.chord and abs(t.start - last.end) < 1e-6:
                out[-1] = TimedChord(last.start, t.end, chord=last.chord, label=last.label,
                                     confidence=min(last.confidence, t.confidence))
            else:
                out.append(t)
        return out

    @staticmethod
    def _compute_bar_starts(beats, downbeats, beats_per_bar: int, total_end: float, tempo) -> list:
        if downbeats:
            return sorted(downbeats)
        if beats:
            ordered = sorted(beats)
            return [ordered[i] for i in range(0, len(ordered), beats_per_bar)]
        bar_duration = (60.0 / tempo) * beats_per_bar if (tempo is not None and tempo > 0) else 2.0
        starts = []
        t = 0.0
        while t < total_end:
            starts.append(t)
            t += bar_duration
        return starts if starts else [0.0]
