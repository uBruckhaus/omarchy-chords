"""Time signature (meter) detection from beat-synchronous features.

Port of Maprisma Chords `engine/src/analysis/meter.rs`.

Every candidate bar length ``M`` (2…7 beats) is scored by how strongly the
beat-level features repeat with period ``M``, using a *comb contrast*: the
mean of a lag curve at the multiples of ``M`` (M, 2M, … up to ``MAX_LAG``)
minus its mean at the other lags. A sub-multiple of the true period (2 for a
4-beat bar) hits the true peaks only every other tooth, a super-multiple (8)
misses half of them, so the true period stands out. Three feature families
vote:

- **harmonic**: positive prominence of the treble+bass chroma
  self-similarity ``sim(beat i, beat i + L)``; a dwell (one chord for many
  beats) gives a smooth ramp with no prominence, while a repeating
  progression (Take Five's Ebm 3 beats + Bbm 2 beats) peaks at its period;
- **chord changes**: zero-mean normalised autocorrelation of the pass-1
  chord changes plus inter-beat chroma novelty (asymmetric 3+2 or 2+2+3
  bars still repeat exactly every bar);
- **accents**: the same autocorrelation of kick, snare, hat, onset strength,
  low-band energy and level around each beat, each weighted by how uneven it
  is (a flat series carries no metre). A near-silent or flat series is
  skipped, never allowed to veto a candidate.

A calibrated prior keeps 4/4 (and slightly 3/4) unless another metre is
clearly better; 2 must clearly beat 4, and 6 must clearly beat 3.

Everything is O(beats × MAX_LAG) in plain Python (no numpy).
"""

from __future__ import annotations

import math
from typing import Sequence

from .band import BeatLevels
from .chords import N_STATE, ChordSpan, Segment, first_near, sorted_by

__all__ = [
    "CANDIDATES",
    "MAX_LAG",
    "autocorr",
    "beat_unit",
    "choose",
    "comb",
    "detect_meter",
    "downbeat_accents",
    "label",
    "meter_scores",
    "prominence",
    "tonic_state",
]

NAN = math.nan

# Bar lengths (beats per bar) that are considered.
CANDIDATES: tuple[int, ...] = (2, 3, 4, 5, 6, 7)
# Longest lag of the lag curves (beats).
MAX_LAG: int = 16
# A lag needs this many beat pairs to count.
MIN_PAIRS: int = 8
# Fewer beats than this: no evidence, 4/4.
MIN_BEATS: int = 16

# Feature weights in the total score.
W_HARMONIC: float = 1.5
W_CHANGE: float = 0.6
W_ACCENT: float = 0.6
# Prior bonus per bar length (index = beats per bar).
PRIOR: tuple[float, ...] = (0.0, 0.0, 0.0, 0.08, 0.25, 0.0, 0.0, 0.0)
# A non-4 metre must beat 4/4 (prior included) by this much.
MARGIN: float = 0.12
# 2 must beat 4, and 6 must beat 3, by these margins.
TWO_OVER_FOUR: float = 0.35
SIX_OVER_THREE: float = 0.25


def label(beats_per_bar: int, beat_unit_: int) -> str:
    """``"5/4"`` etc."""
    return f"{beats_per_bar}/{beat_unit_}"


def beat_unit(beats_per_bar: int, tempo_bpm: float) -> int:
    """Note value of the beat: 6 and fast 7 count eighths (6/8, 7/8), the rest quarters."""
    if beats_per_bar == 6:
        return 8
    if beats_per_bar == 7 and tempo_bpm >= 140.0:
        return 8
    return 4


def detect_meter(
    beats: Sequence[float],
    segs: Sequence[Segment],
    spans: Sequence[ChordSpan],
    onset: Sequence[float],
    levels: BeatLevels,
    tempo_bpm: float,
) -> tuple[int, int]:
    """``(beats_per_bar, beat_unit)`` of a track: ``beats`` (seconds), the beat
    segments, the pass-1 chord spans, per-beat onset strength (``onset``, may
    be empty) and drum/bass levels (``levels``, may be empty)."""
    m = choose(meter_scores(beats, segs, spans, onset, levels))
    return m, beat_unit(m, tempo_bpm)


def choose(total: Sequence[float | None]) -> int:
    """Pick the bar length from the total scores (prior included)."""
    s4 = total[4]
    if s4 is None:
        return 4
    best = 4
    for m in CANDIDATES:
        v = total[m]
        cur = total[best]
        if v is not None and v > (cur if cur is not None else -math.inf):
            best = m
    s2 = total[2]
    if best == 2 and s2 is not None and s4 >= s2 - TWO_OVER_FOUR:
        best = 4
    s6, s3 = total[6], total[3]
    if best == 6 and s6 is not None and s3 is not None and s3 >= s6 - SIX_OVER_THREE:
        best = 3
    vb = total[best]
    if best != 4 and vb is not None and vb < s4 + MARGIN:
        best = 4
    return best


def meter_scores(
    beats: Sequence[float],
    segs: Sequence[Segment],
    spans: Sequence[ChordSpan],
    onset: Sequence[float],
    levels: BeatLevels,
) -> list[float | None]:
    """Total score per bar length (index = beats per bar, prior included;
    ``None`` = not enough beats for that bar length). See the module docs."""
    out: list[float | None] = [None] * 8
    n = len(beats)
    if n < MIN_BEATS:
        return out
    chroma = _beat_chroma(beats, segs)
    sumprod = math.sumprod

    # Harmonic: positive prominence of the self-similarity lag curve.
    sim = [NAN] * (MAX_LAG + 2)
    sim[0] = 1.0
    for lag in range(1, MAX_LAG + 2):
        total = 0.0
        cnt = 0
        for i in range(n - lag):
            a = chroma[i]
            if a is None:
                continue
            b = chroma[i + lag]
            if b is None:
                continue
            total += sumprod(a, b)
            cnt += 1
        if cnt >= MIN_PAIRS:
            sim[lag] = total / cnt
    prom = prominence(sim)

    # Chord changes + chroma novelty.
    later_starts = [s.start for s in spans[1:]]
    later_sorted = sorted_by(later_starts)
    changes = 0
    change: list[float] = []
    for i in range(n):
        c = first_near(later_starts, later_sorted, beats[i], 0.08) is not None
        changes += c
        a = chroma[i - 1] if i > 0 else None
        b = chroma[i]
        nov = max(1.0 - _dot_treble(a, b), 0.0) if a is not None and b is not None else 0.0
        change.append((1.0 if c else 0.0) + 0.5 * nov)
    change_ac = autocorr(change)
    w_change = min(changes / 6.0, 1.0)

    # Accents (per-instrument series: summed, 6/8 would look like 3).
    accents: list[tuple[float, list[float]]] = []
    for s in (levels.kick, levels.snare, onset, levels.bass, levels.hat, levels.rms):
        if len(s) != n:
            continue
        x = _clean_levels(s)
        w = _unevenness(x)
        if w > 0.0:
            accents.append((w, autocorr(x)))

    limit = min(MAX_LAG, max(n - MIN_PAIRS, 0))
    for m in CANDIDATES:
        h = comb(prom, m)
        c = comb(change_ac, m)
        # A series without a comb for `m` (near-silent, too flat for the
        # autocorrelation) is skipped, not allowed to veto the candidate.
        acc = 0.0
        ws = 0.0
        for w, ac in accents:
            v = comb(ac, m)
            if v is not None:
                acc += w * v
                ws += w
        a = acc / max(ws, 1.0) if ws > 0.0 else 0.0
        # Each family is optional: a flat / missing curve adds 0.
        score = (
            W_HARMONIC * (h if h is not None else 0.0)
            + W_CHANGE * w_change * (c if c is not None else 0.0)
            + W_ACCENT * a
            + PRIOR[m]
        )
        # The metre needs at least two bars worth of lag teeth in range.
        out[m] = None if m * 2 > limit else score
    return out


def prominence(sim: Sequence[float]) -> list[float]:
    """Positive prominence of the lag curve ``sim`` (lags 0…MAX_LAG + 1) at
    lags 1…MAX_LAG over the mean of its neighbours. A lag where the curve or
    a neighbour is missing (NaN) stays NaN: clamping NaN to 0.0 would count
    as a tooth in :func:`comb`."""
    prom = [NAN] * (MAX_LAG + 1)
    isfinite = math.isfinite
    for lag in range(1, MAX_LAG + 1):
        d = sim[lag] - 0.5 * (sim[lag - 1] + sim[lag + 1])
        if isfinite(d):
            prom[lag] = d if d > 0.0 else 0.0
    return prom


def _clean_levels(s: Sequence[float]) -> list[float]:
    """Non-finite → 0, negative → 0."""
    isfinite = math.isfinite
    return [float(v) if isfinite(v) and v > 0.0 else 0.0 for v in s]


def _beat_chroma(beats: Sequence[float], segs: Sequence[Segment]) -> list[tuple[float, ...] | None]:
    """Unit 24-dim chroma (treble and half-weighted bass, each normalised) per
    beat; ``None`` for silent beats or beats without a segment."""
    isfinite = math.isfinite
    sqrt = math.sqrt
    sumprod = math.sumprod
    energies = sorted(s.energy for s in segs if isfinite(s.energy))
    med = energies[len(energies) // 2] if energies else 0.0
    starts = [s.start for s in segs]
    is_sorted = sorted_by(starts)
    out: list[tuple[float, ...] | None] = []
    for b in beats:
        j = first_near(starts, is_sorted, b, 1e-6)
        if j is None:
            out.append(None)
            continue
        s = segs[j]
        tr = s.treble
        try:
            tn = sqrt(sumprod(tr, tr))
        except (ValueError, OverflowError):
            tn = NAN
        e = s.energy
        if not isfinite(tn) or tn <= 1e-6 or not isfinite(e) or e < 0.03 * med:
            out.append(None)
            continue
        ba = s.bass
        try:
            bn = sqrt(sumprod(ba, ba))
        except (ValueError, OverflowError):
            bn = NAN
        bass_ok = isfinite(bn) and bn > 1e-6
        v = [t / tn for t in tr]
        if bass_ok:
            k = 0.5 / bn
            v.extend(x * k for x in ba)
        else:
            v.extend([0.0] * 12)
        try:
            norm = sqrt(sumprod(v, v))
        except (ValueError, OverflowError):
            norm = NAN
        if isfinite(norm) and norm > 0.0:
            inv = 1.0 / norm
            out.append(tuple(x * inv for x in v))
        else:
            out.append(None)
    return out


def _dot_treble(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine of the treble halves only (novelty)."""
    sumprod = math.sumprod
    ta, tb = a[:12], b[:12]
    d = sumprod(ta, tb)
    na = sumprod(ta, ta)
    nb = sumprod(tb, tb)
    if na <= 1e-12 or nb <= 1e-12:
        return 1.0
    return d / (math.sqrt(na) * math.sqrt(nb))


def autocorr(x: Sequence[float]) -> list[float]:
    """Zero-mean, variance-normalised autocorrelation at lags 0…MAX_LAG
    (NaN where fewer than MIN_PAIRS pairs or a flat series)."""
    r = [NAN] * (MAX_LAG + 1)
    n = len(x)
    if n == 0:
        return r
    mean = math.fsum(x) / n
    y = [v - mean for v in x]
    var = math.sumprod(y, y) / n
    if var != var or var <= 1e-12:
        return r
    for lag in range(MAX_LAG + 1):
        if n < lag + MIN_PAIRS:
            break
        s = math.sumprod(y[: n - lag], y[lag:])
        r[lag] = s / (n - lag) / var
    return r


def comb(curve: Sequence[float], m: int) -> float | None:
    """Mean of ``curve`` at the multiples of ``m`` minus its mean at the other
    lags (1…MAX_LAG); NaN lags are skipped. ``None`` with fewer than two
    valid lags on either side."""
    on = off = 0.0
    n_on = n_off = 0
    isfinite = math.isfinite
    for lag in range(1, min(len(curve), MAX_LAG + 1)):
        v = curve[lag]
        if not isfinite(v):
            continue
        if lag % m == 0:
            on += v
            n_on += 1
        else:
            off += v
            n_off += 1
    if n_on >= 2 and n_off >= 2:
        return on / n_on - off / n_off
    return None


def _unevenness(x: Sequence[float]) -> float:
    """Weight (0…1) of an accent series by its coefficient of variation: a
    series that is the same on every beat carries no metre."""
    n = max(len(x), 1)
    mean = math.fsum(x) / n
    if mean != mean or mean <= 1e-9:
        return 0.0
    sd = math.sqrt(math.fsum((v - mean) ** 2 for v in x) / n)
    return min(max((sd / mean - 0.2) / 0.6, 0.0), 1.0)


def downbeat_accents(levels: BeatLevels, n: int) -> list[float] | None:
    """Per-beat downbeat accent for :func:`chords.downbeat_phase_with_accents`:
    kick plus half the low band, each normalised and weighted by its
    unevenness; ``None`` when neither varies (no drums, a steady bass)."""
    acc = [0.0] * n
    any_ = False
    for s, w in ((levels.kick, 1.0), (levels.bass, 0.5)):
        if len(s) != n:
            continue
        x = _clean_levels(s)
        u = _unevenness(x)
        peak = max(x, default=0.0)
        if u > 0.0 and peak > 1e-9:
            any_ = True
            k = w * u / peak
            for i, v in enumerate(x):
                acc[i] += k * v
    return acc if any_ else None


def tonic_state(spans: Sequence[ChordSpan]) -> int | None:
    """State with the longest total duration (the tonic chord of a vamp), if any."""
    dur = [0.0] * N_STATE
    for s in spans:
        if 0 <= s.state < N_STATE:
            d = s.end - s.start
            if d > 0.0:
                dur[s.state] += d
    best, bd = 0, 0.0
    for i, d in enumerate(dur):
        if d > bd:
            best, bd = i, d
    return best if bd > 0.0 else None
