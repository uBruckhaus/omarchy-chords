"""Beat-synchronous chroma, chord templates, Viterbi decoding and the
Krumhansl-Schmuckler key finder.

Port of Maprisma Chords `engine/src/analysis/chords.rs`.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from typing import Sequence

from .spectrum import ChromaFrame

SHARP_NAMES: tuple[str, ...] = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES: tuple[str, ...] = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")

# Chord qualities: (label suffix, intervals, score prior penalty)
QUALITIES: tuple[tuple[str, tuple[int, ...], float], ...] = (
    ("", (0, 4, 7), 0.0),
    ("m", (0, 3, 7), 0.0),
    ("7", (0, 4, 7, 10), 0.04),
    ("m7", (0, 3, 7, 10), 0.04),
    ("maj7", (0, 4, 7, 11), 0.07),
    ("sus2", (0, 2, 7), 0.06),
    ("sus4", (0, 5, 7), 0.06),
)

Q_MAJ = 0
Q_MIN = 1
Q_7 = 2
Q_M7 = 3
Q_MAJ7 = 4
Q_SUS2 = 5
Q_SUS4 = 6

GATE_RATIO: float = 0.6
GATE_PENALTY: float = 0.15

KEY_TRIAD_BONUS: float = 0.05
KEY_EXT_BONUS: float = 0.03
KEY_OUTSIDE_PENALTY: float = 0.06

MAJOR_DIATONIC: frozenset[tuple[int, int]] = frozenset(
    {
        (0, Q_MAJ), (2, Q_MIN), (4, Q_MIN), (5, Q_MAJ), (7, Q_MAJ), (9, Q_MIN),
        (7, Q_7), (0, Q_MAJ7), (5, Q_MAJ7), (2, Q_M7), (4, Q_M7), (9, Q_M7),
        (0, Q_SUS2), (0, Q_SUS4), (5, Q_SUS2), (7, Q_SUS4), (7, Q_SUS2), (2, Q_SUS4), (2, Q_SUS2),
    }
)

MINOR_DIATONIC: frozenset[tuple[int, int]] = frozenset(
    {
        (0, Q_MIN), (3, Q_MAJ), (5, Q_MIN), (5, Q_MAJ), (7, Q_MIN), (7, Q_MAJ), (8, Q_MAJ), (10, Q_MAJ),
        (7, Q_7), (7, Q_M7), (10, Q_7), (0, Q_M7), (5, Q_M7), (3, Q_MAJ7), (8, Q_MAJ7),
        (0, Q_SUS2), (0, Q_SUS4), (7, Q_SUS4), (10, Q_SUS2), (5, Q_SUS4), (5, Q_SUS2),
    }
)

N_STATE: int = 12 * len(QUALITIES)  # 84
N_STATES: int = N_STATE + 1  # 85

KAPPA: float = 15.0
SWITCH_PENALTY: float = 2.5
SWITCH_ON_DOWNBEAT: float = 1.5
SWITCH_IN_BAR: float = 5.0
BASS_WEIGHT: float = 0.2
N_SCORE: float = 0.55

MAJOR_PROFILE: tuple[float, ...] = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE: tuple[float, ...] = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)


def _interval_weight(iv: int) -> float:
    if iv == 0:
        return 1.0
    if iv in (3, 4):
        return 1.2
    if iv == 7:
        return 0.8
    if iv in (10, 11):
        return 0.9
    return 1.0


def _defining_interval(q: int) -> int | None:
    if q in (Q_7, Q_M7):
        return 10
    if q == Q_MAJ7:
        return 11
    if q == Q_SUS2:
        return 2
    if q == Q_SUS4:
        return 5
    return None


def state_root(s: int) -> int:
    return s % 12


def state_quality(s: int) -> int:
    return s // 12


def label(s: int, flats: bool) -> str:
    """Chord label for a state, spelled with sharps or flats."""
    if s == N_STATE:
        return "N"
    names = FLAT_NAMES if flats else SHARP_NAMES
    return f"{names[s % 12]}{QUALITIES[s // 12][0]}"


def _l2(v: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in v))


def _build_templates() -> list[tuple[float, ...]]:
    tpl: list[tuple[float, ...]] = []
    for _suffix, ivs, _prior in QUALITIES:
        for root in range(12):
            v = [0.0] * 12
            for iv in ivs:
                v[(root + iv) % 12] = _interval_weight(iv)
            norm = _l2(v)
            tpl.append(tuple(x / norm for x in v))
    return tpl


_TEMPLATES: list[tuple[float, ...]] = _build_templates()


def _median(v: list[float]) -> float:
    n = len(v)
    if n == 0:
        return 0.0
    v.sort()
    m = n // 2
    return v[m] if (n & 1) == 1 else 0.5 * (v[m - 1] + v[m])


@dataclass(slots=True)
class Key:
    root: int
    minor: bool
    confidence: float

    def uses_flats(self) -> bool:
        if self.minor:
            # D G C F Bb Eb minor use flats.
            return self.root in (2, 7, 0, 5, 10, 3)
        # F Bb Eb Ab Db major use flats.
        return self.root in (5, 10, 3, 8, 1)

    def root_name(self) -> str:
        names = FLAT_NAMES if self.uses_flats() else SHARP_NAMES
        return names[self.root]


@dataclass(slots=True)
class Segment:
    start: float
    end: float
    treble: list[float]  # 12 floats
    bass: list[float]  # 12 floats
    energy: float


@dataclass(slots=True)
class ChordSpan:
    start: float
    end: float
    state: int
    confidence: float


def gate_penalty(treble: Sequence[float], st: int) -> float:
    """Gate penalty for a state on one beat's treble chroma."""
    if st == N_STATE:
        return 0.0
    q = st // 12
    iv = _defining_interval(q)
    if iv is None:
        return 0.0
    r = st % 12
    if q in (Q_7, Q_MAJ7):
        ref = 4
    elif q == Q_M7:
        ref = 3
    else:
        ref = 7
    base = treble[(r + ref) % 12]
    if base <= 1e-9 or treble[(r + iv) % 12] >= GATE_RATIO * base:
        return 0.0
    return GATE_PENALTY


def key_bonus(key: Key, st: int) -> float:
    """Key bonus for a chord state."""
    if st == N_STATE or key.confidence < 0.5:
        return 0.0
    degree = ((st % 12) + 12 - key.root) % 12
    q = st // 12
    diatonic = MINOR_DIATONIC if key.minor else MAJOR_DIATONIC
    if (degree, q) in diatonic:
        b = KEY_TRIAD_BONUS if q in (Q_MAJ, Q_MIN) else KEY_EXT_BONUS
        return b * key.confidence
    return -KEY_OUTSIDE_PENALTY * key.confidence


def beat_sync(
    frames: Sequence[ChromaFrame],
    hop_s: float,
    offset_s: float,
    boundaries: Sequence[float],
) -> list[Segment]:
    """Median chroma per segment between consecutive boundaries."""
    segs: list[Segment] = []
    n_frames = len(frames)

    def first_at_or_after(t: float) -> int:
        """Smallest frame i with offset_s + i*hop_s >= t (O(1), agy M7: the
        old scan of every frame per beat was O(beats × frames))."""
        if hop_s <= 0.0 or not math.isfinite(t):
            return 0 if not (t > offset_s) else n_frames
        i = int(math.floor((t - offset_s) / hop_s)) - 1
        i = 0 if i < 0 else (n_frames if i > n_frames else i)
        while i < n_frames and offset_s + i * hop_s < t:
            i += 1
        while i > 0 and offset_s + (i - 1) * hop_s >= t:
            i -= 1
        return i

    for bi in range(len(boundaries) - 1):
        a = boundaries[bi]
        b = boundaries[bi + 1]
        if b - a < 1e-3:
            continue
        idx = list(range(first_at_or_after(a), first_at_or_after(b)))
        if not idx:
            if n_frames == 0:
                continue
            mid = 0.5 * (a + b)
            i = int(round((mid - offset_s) / hop_s))
            if i < 0:
                i = 0
            elif i >= n_frames:
                i = n_frames - 1
            idx.append(i)
        treble = [_median([frames[i].treble[pc] for i in idx]) for pc in range(12)]
        bass = [_median([frames[i].bass[pc] for i in idx]) for pc in range(12)]
        energy = _median([frames[i].energy for i in idx])
        segs.append(Segment(start=a, end=b, treble=treble, bass=bass, energy=energy))
    return segs


def scores(segs: Sequence[Segment], key: Key | None) -> list[list[float]]:
    """Score matrix `[segment][state]`."""
    tpl = _TEMPLATES
    med_energy = _median([s.energy for s in segs])
    priors = [QUALITIES[st // 12][2] for st in range(N_STATE)]
    k_bonuses = [key_bonus(key, st) if key is not None else 0.0 for st in range(N_STATE)]
    sumprod = math.sumprod
    out_all: list[list[float]] = []

    for s in segs:
        out = [0.0] * N_STATES
        tr = s.treble
        tn = _l2(tr)
        silent = tn < 1e-6 or s.energy < 0.03 * med_energy
        if silent:
            out[N_STATE] = 1.5
            out_all.append(out)
            continue
        inv_tn = 1.0 / tn
        bs = s.bass
        bmax = max(bs)
        inv_bmax = BASS_WEIGHT / bmax if bmax > 1e-6 else 0.0
        for st in range(N_STATE):
            cos = sumprod(tr, tpl[st]) * inv_tn
            bass_term = bs[st % 12] * inv_bmax if inv_bmax > 0.0 else 0.0
            out[st] = cos + bass_term - priors[st] - gate_penalty(tr, st) + k_bonuses[st]
        out[N_STATE] = N_SCORE
        out_all.append(out)
    return out_all


def viterbi(
    sc: Sequence[Sequence[float]],
    weights: Sequence[float],
    penalties: Sequence[float],
) -> list[int]:
    """Viterbi path through the chord states."""
    n = len(sc)
    if n == 0:
        return []
    kw0 = KAPPA * weights[0]
    delta = [kw0 * v for v in sc[0]]
    back: list[list[int]] = [[0] * N_STATES for _ in range(n)]
    neg_inf = float("-inf")

    for i in range(1, n):
        best_prev = 0
        best_v = neg_inf
        for s, v in enumerate(delta):
            if v > best_v:
                best_v = v
                best_prev = s
        switch = best_v - penalties[i]
        kw = KAPPA * weights[i]
        sci = sc[i]
        back_i = back[i]
        nxt = [0.0] * N_STATES
        for s in range(N_STATES):
            stay = delta[s]
            if stay >= switch:
                nxt[s] = stay + kw * sci[s]
                back_i[s] = s
            else:
                nxt[s] = switch + kw * sci[s]
                back_i[s] = best_prev
        delta = nxt

    best_s = 0
    best_v = neg_inf
    for s, v in enumerate(delta):
        if v > best_v:
            best_v = v
            best_s = s
    path = [0] * n
    s = best_s
    for i in range(n - 1, -1, -1):
        path[i] = s
        s = back[i][s]
    return path


def posterior(sc: Sequence[float], state: int) -> float:
    """Softmax probability of `state` among all states for one segment."""
    m = max(sc)
    exp = math.exp
    z = sum(exp(KAPPA * (v - m)) for v in sc)
    return exp(KAPPA * (sc[state] - m)) / z


def decode(
    segs: Sequence[Segment],
    key: Key | None,
    downbeat: Sequence[bool] | None,
) -> tuple[list[ChordSpan], list[int]]:
    """Decode segments into merged chord spans."""
    sc = scores(segs, key)
    n_segs = len(segs)
    if downbeat is not None:
        penalties = [
            SWITCH_ON_DOWNBEAT if (i < len(downbeat) and downbeat[i]) else SWITCH_IN_BAR
            for i in range(n_segs)
        ]
    else:
        penalties = [SWITCH_PENALTY] * n_segs

    lens = [s.end - s.start for s in segs]
    med = max(_median(list(lens)), 1e-3)
    weights = [min(l / med, 1.5) for l in lens]
    path = viterbi(sc, weights, penalties)

    spans: list[ChordSpan] = []
    acc: list[float] = []
    for i, st in enumerate(path):
        p = posterior(sc[i], st)
        if spans and spans[-1].state == st:
            spans[-1].end = segs[i].end
            acc.append(p)
            spans[-1].confidence = sum(acc) / len(acc)
        else:
            acc = [p]
            spans.append(ChordSpan(start=segs[i].start, end=segs[i].end, state=st, confidence=p))
    return (spans, path)


def _pearson(a: Sequence[float], b: Sequence[float]) -> float:
    ma = sum(a) / 12.0
    mb = sum(b) / 12.0
    num = 0.0
    da = 0.0
    db = 0.0
    for i in range(12):
        xa = a[i] - ma
        xb = b[i] - mb
        num += xa * xb
        da += xa * xa
        db += xb * xb
    if da <= 1e-12 or db <= 1e-12:
        return 0.0
    return num / (math.sqrt(da) * math.sqrt(db))


def find_key(chroma_vec: Sequence[float]) -> Key | None:
    """Krumhansl-Schmuckler key of a summed 12-bin chroma vector."""
    chroma_vec = [v if math.isfinite(v) else 0.0 for v in chroma_vec]  # one NaN would poison every key
    if all(v <= 0.0 for v in chroma_vec):
        return None
    # Pearson is scale-free: scaling extreme finite values (~1e308, direct
    # calls) to a peak of 1 keeps the sums of squares from overflowing to NaN
    # (agy L4). Real chroma sums never get near the threshold, so their
    # results stay bit-identical.
    peak = max(abs(v) for v in chroma_vec)
    if peak > 1e100:
        chroma_vec = [v / peak for v in chroma_vec]
    results: list[tuple[float, int, bool]] = []
    for root in range(12):
        for minor, prof in ((False, MAJOR_PROFILE), (True, MINOR_PROFILE)):
            rot = [0.0] * 12
            for i in range(12):
                rot[(root + i) % 12] = prof[i]
            results.append((_pearson(chroma_vec, rot), root, minor))
    results.sort(key=lambda item: item[0], reverse=True)
    r, root, minor = results[0]
    conf = 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)
    return Key(root=root, minor=minor, confidence=conf)


def downbeat_phase(
    beats: Sequence[float],
    spans: Sequence[ChordSpan],
    segs: Sequence[Segment],
) -> int:
    """Downbeat phase (0..3, 4/4 assumed): beat position with most chord changes."""
    if len(beats) < 4:
        return 0
    votes = [0.0, 0.0, 0.0, 0.0]
    tol = 0.08
    sumprod = math.sumprod
    # Starts are in time order: a binary search per beat instead of a scan
    # of every span and segment (agy M7: O(beats²) on long tracks).
    span_starts = [s.start for s in spans[1:]]
    seg_starts = [s.start for s in segs]
    spans_sorted = all(span_starts[k] <= span_starts[k + 1] for k in range(len(span_starts) - 1))
    segs_sorted = all(seg_starts[k] <= seg_starts[k + 1] for k in range(len(seg_starts) - 1))
    for i, b in enumerate(beats):
        if spans_sorted:
            k = max(0, bisect.bisect_left(span_starts, b - tol) - 1)
            near = False
            while k < len(span_starts) and span_starts[k] < b + tol + 1e-9:
                if abs(span_starts[k] - b) < tol:
                    near = True
                    break
                k += 1
        else:
            near = any(abs(st - b) < tol for st in span_starts)
        if near:
            votes[i % 4] += 1.0
        after = None
        if segs_sorted:
            k = max(0, bisect.bisect_left(seg_starts, b - tol) - 1)
            while k < len(seg_starts) and seg_starts[k] < b + tol + 1e-9:
                if abs(seg_starts[k] - b) < tol:
                    after = k
                    break
                k += 1
        else:
            for j, st in enumerate(seg_starts):
                if abs(st - b) < tol:
                    after = j
                    break
        if after is not None and after > 0:
            x = segs[after - 1].treble
            y = segs[after].treble
            nx = max(_l2(x), 1e-9)
            ny = max(_l2(y), 1e-9)
            cos = sumprod(x, y) / (nx * ny)
            votes[i % 4] += 0.1 * (1.0 - cos)
    best = 0
    for p in range(1, 4):
        if votes[p] > votes[best]:
            best = p
    return best
