"""STFT, peak-picked log-frequency (semitone) spectrum, tuning estimate,
treble and bass chroma.

Port of Maprisma Chords `engine/src/analysis/spectrum.rs`.
"""

from __future__ import annotations

import contextlib
import math
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Sequence

from .fft import get_rfft_plan, hann

# Lowest semitone bin (A1, MIDI 33) and highest (C7, MIDI 96).
MIDI_LO: int = 33
MIDI_HI: int = 96
N_SEMI: int = MIDI_HI - MIDI_LO + 1

# Treble chroma uses MIDI 45 (A2) and up, bass chroma MIDI 33..=57 (A1-A3).
TREBLE_LO: int = 45
BASS_HI: int = 57


class Cancelled(Exception):
    """Raised when an analysis job is cancelled via `cancel.is_set()`."""


def check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")


# ---- fine-grained progress (agy L7) ----
# A public entry point makes a ProgressTracker and opens spans (lo…hi) of it
# on the analysis thread; the long loops (every STFT, band.extract) report how
# far they are, so the bar moves every few hundred milliseconds.
_progress_tls = threading.local()


class ProgressTracker:
    """Monotonic ``progress(stage, fraction)`` for one analysis call."""

    __slots__ = ("fn", "stage", "best")

    def __init__(self, fn: Callable[[str, float], None] | None, stage: str):
        self.fn = fn
        self.stage = stage
        self.best = -1.0

    def report(self, v: float) -> None:
        if self.fn is None or v != v:
            return
        v = 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)
        if v <= self.best and not (v == 0.0 and self.best < 0.0):
            return  # never go back (or repeat)
        self.best = v
        self.fn(self.stage, v)

    def span(self, lo: float, hi: float) -> "_Span":
        return _Span(self, lo, hi)


class _Span:
    __slots__ = ("tracker", "lo", "hi", "_prev")

    def __init__(self, tracker: ProgressTracker, lo: float, hi: float):
        self.tracker = tracker
        self.lo = lo
        self.hi = hi
        self._prev = None

    def __enter__(self) -> "_Span":
        self._prev = getattr(_progress_tls, "span", None)
        _progress_tls.span = self if self.tracker.fn is not None else None
        self.tracker.report(self.lo)
        return self

    def __exit__(self, exc_type, *_exc) -> None:
        _progress_tls.span = self._prev
        if exc_type is None:
            self.tracker.report(self.hi)

    def report(self, f: float) -> None:
        if f != f:
            return
        f = 0.0 if f < 0.0 else (1.0 if f > 1.0 else f)
        self.tracker.report(self.lo + (self.hi - self.lo) * f)


def sub_span(lo: float, hi: float):
    """A part ``lo…hi`` of the current span (a no-op context outside one), so
    a loop inside a longer step reports only its share of that step."""
    parent = getattr(_progress_tls, "span", None)
    if parent is None:
        return contextlib.nullcontext()
    w = parent.hi - parent.lo
    return _Span(parent.tracker, parent.lo + w * lo, parent.lo + w * hi)


def report_fraction(f: float) -> None:
    """How far the current loop is (0…1); a no-op outside a progress span."""
    sp = getattr(_progress_tls, "span", None)
    if sp is not None:
        sp.report(f)


def _div_ceil(a: int, b: int) -> int:
    return (a + b - 1) // b


def stft_for_each(
    x: Sequence[float],
    n: int,
    hop: int,
    cancel: threading.Event | None,
    per_frame: Callable[[int, list[float]], None],
) -> int:
    """Magnitude STFT with a Hann window.

    Frame `t` covers samples `t*hop .. t*hop+n` (zero padded at the end).
    Calls `per_frame(t, mag)` with each magnitude spectrum (`n // 2 + 1` values).
    """
    plan = get_rfft_plan(n)
    mag_from_slice = plan.mag_from_slice
    total_len = len(x)
    frames = 1 if total_len <= n else 1 + _div_ceil(total_len - n, hop)
    is_set = cancel.is_set if cancel is not None else None
    report = report_fraction if getattr(_progress_tls, "span", None) is not None else None
    for t in range(frames):
        if (t & 63) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            if report is not None:
                report(t / frames)
        mag = mag_from_slice(x, t * hop, total_len)
        per_frame(t, mag)
    return frames


@dataclass(slots=True)
class Peak:
    """A spectral peak: refined frequency (Hz) and amplitude."""

    freq: float
    amp: float


_FLOAT_MAX = sys.float_info.max
_MAX_EXP = math.log(_FLOAT_MAX)


def pick_peaks(
    mag: Sequence[float],
    rate: float,
    n: int,
    fmin: float,
    fmax: float,
) -> list[Peak]:
    """Local maxima above -60 dB of the frame maximum, frequency refined by
    parabolic interpolation of the log magnitude.
    """
    peaks: list[Peak] = []
    if not mag:
        return peaks
    isfinite = math.isfinite
    maxv = 0.0
    for v in mag:
        if isfinite(v) and v > maxv:
            maxv = v
    if maxv <= 1e-9:
        return peaks
    floor = maxv * 1e-3
    bin_hz = rate / n
    k_lo = max(1, int(math.floor(fmin / bin_hz)))
    k_hi = min(len(mag) - 2, int(math.ceil(fmax / bin_hz)))
    log = math.log
    exp = math.exp
    for k in range(k_lo, k_hi + 1):
        b = mag[k]
        if not isfinite(b) or b < floor:
            continue
        a_v = mag[k - 1]
        c_v = mag[k + 1]
        if not (isfinite(a_v) and isfinite(c_v)) or b <= a_v or b < c_v:
            continue
        la = log(a_v + 1e-12)
        lb = log(b + 1e-12)
        lc = log(c_v + 1e-12)
        den = la - 2.0 * lb + lc
        if abs(den) > 1e-12:
            d = 0.5 * (la - lc) / den
            if d < -0.5:
                d = -0.5
            elif d > 0.5:
                d = 0.5
        else:
            d = 0.0
        e = lb - 0.25 * (la - lc) * d
        # Extreme finite magnitudes (~1e308, direct calls) would overflow exp (agy L4).
        amp = exp(e) if e < _MAX_EXP else _FLOAT_MAX
        peaks.append(Peak((k + d) * bin_hz, amp))
    return peaks


def estimate_tuning_with_agreement(frames_peaks: Sequence[Sequence[Peak]]) -> tuple[float, float]:
    """Tuning (semitones, -0.5..0.5) and resultant length (0..1) of circular mean."""
    s = 0.0
    c = 0.0
    wsum = 0.0
    log2 = math.log2
    sin = math.sin
    cos = math.cos
    isfinite = math.isfinite
    tau = math.tau
    inv_440 = 1.0 / 440.0
    for peaks in frames_peaks:
        for p in peaks:
            freq = p.freq
            amp = p.amp
            if freq < 100.0 or freq > 2000.0 or not isfinite(amp):
                continue
            semis = 12.0 * log2(freq * inv_440)
            dev = semis - round(semis)
            a = tau * dev
            s += amp * sin(a)
            c += amp * cos(a)
            wsum += amp
    if (s == 0.0 and c == 0.0) or wsum <= 0.0:
        return (0.0, 0.0)
    t = math.atan2(s, c) / tau
    r = math.hypot(s, c) / wsum
    if isfinite(t) and isfinite(r):
        return (t, r)
    return (0.0, 0.0)


def estimate_tuning(frames_peaks: Sequence[Sequence[Peak]]) -> float:
    """Estimate the tuning offset in semitones (-0.5..0.5) relative to A4 = 440 Hz."""
    return estimate_tuning_with_agreement(frames_peaks)[0]


def semitone_frame(peaks: Sequence[Peak], tuning: float) -> list[float]:
    """Map the peaks of a frame to semitone bins MIDI 33..=96 (power sum)."""
    v = [0.0] * N_SEMI
    log2 = math.log2
    inv_440 = 1.0 / 440.0
    for p in peaks:
        midi = 69.0 + 12.0 * log2(p.freq * inv_440) - tuning
        m = int(round(midi))
        if MIDI_LO <= m <= MIDI_HI:
            amp = p.amp
            v[m - MIDI_LO] += amp * amp
    sqrt = math.sqrt
    return [sqrt(x) for x in v]


_HARMONICS: tuple[tuple[int, float], ...] = ((19, 0.3), (28, 0.35), (34, 0.25))


def suppress_harmonics(v: Sequence[float]) -> list[float]:
    """Remove the part of a bin explained by 3rd, 5th and 7th harmonics (+19, +28, +34 st)."""
    out = list(v)
    for m, amp in enumerate(v):
        if amp == 0.0:
            continue
        for off, a in _HARMONICS:
            idx = m + off
            if idx < N_SEMI:
                nv = out[idx] - a * amp
                out[idx] = nv if nv > 0.0 else 0.0
    return out


@dataclass(slots=True)
class ChromaFrame:
    """Chroma features of one analysis frame."""

    treble: list[float]  # 12 floats
    bass: list[float]  # 12 floats
    energy: float


@dataclass(slots=True)
class ChromaResult:
    """Result of the chroma stage."""

    frames: list[ChromaFrame]
    hop_s: float
    offset_s: float
    tuning: float


def chroma(x: Sequence[float], rate: int, cancel: threading.Event | None) -> ChromaResult:
    """Full chroma pipeline: STFT 4096/2048 -> peaks -> tuning -> semitone
    spectrum -> log compression -> whitening -> treble + bass chroma.
    """
    n = 4096
    hop = 2048
    r = float(rate)
    all_peaks: list[list[Peak]] = []
    stft_for_each(
        x,
        n,
        hop,
        cancel,
        lambda _t, mag: all_peaks.append(pick_peaks(mag, r, n, 50.0, 2200.0)),
    )
    tuning = estimate_tuning(all_peaks)
    semis = [suppress_harmonics(semitone_frame(p, tuning)) for p in all_peaks]
    gmax = 1e-9
    for f in semis:
        fm = max(f)
        if fm > gmax:
            gmax = fm
    inv_gmax_100 = 100.0 / gmax
    log = math.log
    is_set = cancel.is_set if cancel is not None else None

    # Precompute MIDI / pitch-class / bass-weight tables for N_SEMI bins.
    pcs = [(MIDI_LO + i) % 12 for i in range(N_SEMI)]
    is_treble = [(MIDI_LO + i) >= TREBLE_LO for i in range(N_SEMI)]
    bass_wgts = [
        (1.0 - 0.5 * (MIDI_LO + i - MIDI_LO) / (BASS_HI - MIDI_LO))
        if (MIDI_LO + i) <= BASS_HI
        else 0.0
        for i in range(N_SEMI)
    ]

    frames: list[ChromaFrame] = []
    for idx_f, f in enumerate(semis):
        if (idx_f & 63) == 0 and is_set is not None and is_set():
            raise Cancelled("cancelled")
        energy = sum(f)
        l_vec = [log(1.0 + inv_gmax_100 * v) for v in f]
        # Spectral whitening: remove local mean over +-6 semitones.
        w_vec = [0.0] * N_SEMI
        for i in range(N_SEMI):
            lo = 0 if i < 6 else i - 6
            hi = N_SEMI if i + 7 > N_SEMI else i + 7
            mean = sum(l_vec[lo:hi]) / (hi - lo)
            diff = l_vec[i] - mean
            if diff > 0.0:
                w_vec[i] = diff
        treble = [0.0] * 12
        bass = [0.0] * 12
        for i in range(N_SEMI):
            v = w_vec[i]
            if v == 0.0:
                continue
            pc = pcs[i]
            if is_treble[i]:
                treble[pc] += v
            bw = bass_wgts[i]
            if bw > 0.0:
                bass[pc] += v * bw
        frames.append(ChromaFrame(treble=treble, bass=bass, energy=energy))

    return ChromaResult(
        frames=frames,
        hop_s=hop / rate,
        offset_s=(n // 2) / rate,
        tuning=tuning,
    )
