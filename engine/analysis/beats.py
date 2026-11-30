"""Onset-strength envelope, tempo by autocorrelation and the dynamic
programming beat tracker of Ellis (2007).

Port of Maprisma Chords `engine/src/analysis/beats.rs`.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Sequence

from .spectrum import stft_for_each

ONSET_N: int = 1024
ONSET_HOP: int = 256


@dataclass(slots=True)
class Onsets:
    env: list[float]
    fps: float
    offset_s: float

    def time(self, frame: float) -> float:
        return self.offset_s + frame / self.fps


@dataclass(slots=True)
class BeatResult:
    tempo_bpm: float
    beats: list[float]
    # Onset strength at each beat (the envelope's maximum within
    # ±BEAT_WINDOW_S), kept for the meter detection (no extra STFT).
    onset: list[float] = field(default_factory=list)


# Half width of the window a per-frame feature is sampled in around a beat.
BEAT_WINDOW_S: float = 0.05


def sample_at(
    series: Sequence[float],
    hop_s: float,
    offset_s: float,
    times: Sequence[float],
    win: float,
) -> list[float]:
    """Maximum of ``series`` (frame ``k`` at ``offset_s + k * hop_s``) within
    ±``win`` seconds of each time in ``times``; 0 where no frame is in range.
    Non-finite times, frames and hops are skipped (0.0)."""
    n = len(series)
    if n == 0 or not math.isfinite(hop_s) or hop_s <= 0.0 or not math.isfinite(offset_s):
        return [0.0] * len(times)
    isfinite = math.isfinite
    ceil = math.ceil
    floor = math.floor
    last = n - 1
    out: list[float] = []
    append = out.append
    for t in times:
        if not isfinite(t):
            append(0.0)
            continue
        lo_f = ceil((t - win - offset_s) / hop_s)
        hi_f = floor((t + win - offset_s) / hop_s)
        lo = lo_f if lo_f > 0 else 0
        hi = hi_f if hi_f < last else last
        if hi < lo:
            # The window falls between two frames: take the nearest one.
            k = (t - offset_s) / hop_s
            k = math.floor(k + 0.5) if k >= 0.0 else -math.floor(-k + 0.5)
            v = series[k] if 0 <= k <= last else 0.0
            append(float(v) if isfinite(v) else 0.0)
            continue
        m = 0.0
        for idx in range(lo, hi + 1):
            v = series[idx]
            if v > m and isfinite(v):
                m = v
        append(float(m))
    return out


def onset_envelope(
    x: Sequence[float],
    rate: int,
    cancel: threading.Event | None,
) -> Onsets:
    """Log-magnitude spectral flux, high-passed (local mean removed), half-wave
    rectified and normalised to unit standard deviation.
    """
    isfinite = math.isfinite
    peak = 1e-9
    if x:
        # Fast scan using min/max when all finite
        lo = min(x)
        hi = max(x)
        if isfinite(lo) and isfinite(hi):
            peak = max(1e-9, abs(lo), abs(hi))
        else:
            for v in x:
                av = abs(v)
                if av > peak and isfinite(av):  # one ±Inf must not zero the gain (agy H7)
                    peak = av
    gain = 1000.0 / peak if isfinite(peak) else 0.0
    prev: list[float] = []
    flux: list[float] = []
    kmax = int(8000.0 * ONSET_N / rate)
    log = math.log

    def _per_frame(_t: int, mag: list[float]) -> None:
        nonlocal prev
        km = kmax if kmax < len(mag) else len(mag)
        if gain == 0.0:
            cur = [0.0] * km
        else:
            cur = [log(1.0 + gain * m) if (isfinite(m) and m > 0.0) else 0.0 for m in mag[:km]]
        if not prev:
            f = 0.0
        else:
            s = 0.0
            for c, p in zip(cur, prev):
                d = c - p
                if d > 0.0:
                    s += d
            f = s
        flux.append(f)
        prev = cur

    stft_for_each(x, ONSET_N, ONSET_HOP, cancel, _per_frame)

    fps = rate / ONSET_HOP
    half = int(0.25 * fps)
    n_flux = len(flux)
    prefix = [0.0] * (n_flux + 1)
    acc = 0.0
    for i, f in enumerate(flux):
        acc += f
        prefix[i + 1] = acc

    env = [0.0] * n_flux
    for i in range(n_flux):
        lo = 0 if i < half else i - half
        hi = n_flux if i + half + 1 > n_flux else i + half + 1
        mean = (prefix[hi] - prefix[lo]) / (hi - lo)
        d = flux[i] - mean
        if d > 0.0:
            env[i] = d

    n = max(1, n_flux)
    mean_e = sum(env) / n
    var = sum((v - mean_e) * (v - mean_e) for v in env) / n
    sd = math.sqrt(var)
    if sd > 1e-9:
        inv_sd = 1.0 / sd
        env = [v * inv_sd for v in env]
    return Onsets(env=env, fps=fps, offset_s=(ONSET_N // 2) / rate)


def tempo_period(o: Onsets) -> float | None:
    """Beat period in onset frames from autocorrelation with metrical support
    and log-Gaussian tempo prior centred at 120 BPM.
    """
    env = o.env
    lag_min = max(1, int(math.floor(60.0 * o.fps / 240.0)))
    lag_max = int(math.ceil(60.0 * o.fps / 40.0))
    n_env = len(env)
    if n_env < lag_max * 2:
        return None

    sumprod = math.sumprod
    lag0 = 60.0 * o.fps / 120.0
    top = min(2 * lag_max + 2, n_env - 1)
    raw = [0.0] * (top + 1)
    start_l = max(1, lag_min // 2)
    for l in range(start_l, top + 1):
        n = n_env - l
        raw[l] = sumprod(env[:n], env[l:]) / n

    log2 = math.log2
    exp = math.exp
    best = 0
    best_v = 0.0
    for l in range(lag_min, lag_max + 1):
        # Best neighbour around 2*l and l//2
        c2 = 2 * l
        d_lo = max(1, c2 - 1)
        d_hi = min(top, c2 + 1)
        double = 0.0
        for k in range(d_lo, d_hi + 1):
            if raw[k] > double:
                double = raw[k]

        ch = max(1, l // 2)
        h_lo = max(1, ch - 1)
        h_hi = min(top, ch + 1)
        half = 0.0
        for k in range(h_lo, h_hi + 1):
            if raw[k] > half:
                half = raw[k]

        z = log2(l / lag0) / 0.7
        w = exp(-0.5 * z * z)
        v = (raw[l] + 0.5 * double + 0.5 * half) * w
        if v > best_v:
            best_v = v
            best = l

    if not (0 < best < top) or best_v <= 1e-9:  # best ± 1 must exist in raw
        return None

    a = raw[best - 1]
    b = raw[best]
    c = raw[best + 1]
    den = a - 2.0 * b + c
    if abs(den) > 1e-12:
        d = 0.5 * (a - c) / den
        if d < -0.5:
            d = -0.5
        elif d > 0.5:
            d = 0.5
    else:
        d = 0.0
    return best + d


def track_beats(env: Sequence[float], period: float, tightness: float) -> list[int]:
    """Ellis (2007) dynamic-programming beat tracker."""
    n = len(env)
    if n == 0 or period < 2.0:
        return []

    score = [0.0] * n
    back = [-1] * n
    pmin = int(math.floor(period / 2.0 + 0.5))
    pmax = int(math.floor(period * 2.0 + 0.5))
    # Precompute transition penalties for lag = pmin..=pmax
    log = math.log
    pen = [0.0] * (pmax + 1)
    for lag in range(max(1, pmin), pmax + 1):
        lv = log(lag / period)
        pen[lag] = tightness * lv * lv

    neg_inf = float("-inf")
    for t in range(n):
        best = neg_inf
        arg = -1
        if t >= pmin:
            lo = 0 if t < pmax else t - pmax
            hi = t - pmin + 1
            for tau in range(lo, hi):
                v = score[tau] - pen[t - tau]
                if v > best:
                    best = v
                    arg = tau
        if arg >= 0 and best > 0.0:
            score[t] = env[t] + best
            back[t] = arg
        else:
            score[t] = env[t]

    tail = max(0, n - int(math.ceil(period)))
    end = tail
    best_end = score[tail]
    for t in range(tail + 1, n):
        if score[t] > best_end:
            best_end = score[t]
            end = t

    beats_idx = [end]
    t = end
    while back[t] >= 0:
        t = back[t]
        beats_idx.append(t)
    beats_idx.reverse()
    return beats_idx


def tempo_from_beats(times: Sequence[float]) -> float | None:
    """Tempo in BPM from beat times via least-squares slope."""
    if len(times) < 4:
        return None
    n = float(len(times))
    mx = (n - 1.0) / 2.0
    my = sum(times) / n
    sxy = 0.0
    sxx = 0.0
    for i, t in enumerate(times):
        dx = i - mx
        sxy += dx * (t - my)
        sxx += dx * dx
    slope = sxy / sxx
    return 60.0 / slope if slope > 0.0 else None


def trim_to_strong(frames: Sequence[int], env: Sequence[float]) -> list[int]:
    """Beats between the first and last with onset energy > 0.3 nearby."""
    n_env = len(env)

    def _strong(f: int) -> bool:
        lo = min(max(0, f - 3), n_env)
        hi = min(f + 4, n_env)
        m = 0.0
        for idx in range(lo, hi):
            if env[idx] > m:
                m = env[idx]
        return m > 0.3

    first = None
    for idx, f in enumerate(frames):
        if _strong(f):
            first = idx
            break
    if first is None:
        return []
    last = first
    for idx in range(len(frames) - 1, first - 1, -1):
        if _strong(frames[idx]):
            last = idx
            break
    return list(frames[first : last + 1])


def beats(
    x: Sequence[float],
    rate: int,
    cancel: threading.Event | None,
) -> BeatResult:
    """Whole beat stage: onsets -> tempo -> beats (seconds)."""
    o = onset_envelope(x, rate, cancel)
    period = tempo_period(o)
    if period is None:
        return BeatResult(tempo_bpm=0.0, beats=[])
    frames = track_beats(o.env, period, 400.0)
    frames = trim_to_strong(frames, o.env)
    times = [o.time(float(f)) for f in frames]
    tempo = tempo_from_beats(times)
    if tempo is None:
        tempo = 60.0 * o.fps / period
    onset = sample_at(o.env, 1.0 / o.fps, o.offset_s, times, BEAT_WINDOW_S) if o.fps > 0.0 else [0.0] * len(times)
    return BeatResult(tempo_bpm=tempo, beats=times, onset=onset)
