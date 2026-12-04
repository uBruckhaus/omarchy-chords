"""Instrument tuner: pitch of the microphone signal, live (port of ``tuner.rs``).

Split like :mod:`engine.capture`, so the logic is testable without a sound server:

- :class:`PitchDetector`: pure YIN pitch detector (de Cheveigné & Kawahara
  2002) over a rolling window (4096 samples at 48 kHz ≈ 85.3 ms, scaled to any
  other rate) with silence and clarity gates and ``midi``/``cents`` relative to
  ``a4_hz``;
- :class:`TunerMeter`: feeds the detector with interleaved blocks and yields a
  :class:`Reading` every ~45 ms of audio;
- :class:`GstTunerBackend`: the default microphone through GStreamer
  (``pipewiresrc`` without ``stream.capture.sink``, so it listens to the
  default *source*, not the desktop monitor; fallback ``pulsesrc``);
- :func:`run_session`: the session thread loop between a backend (the
  microphone for real, a scripted one in tests) and a :class:`TunerSink`.

The difference function's cross term ``r(τ) = Σ_{j<w} x_j·x_{j+τ}`` comes from
an FFT cross-correlation. :class:`engine.analysis.fft.RealFftPlan` bakes a Hann
window in and returns magnitudes only, so it cannot give the unwindowed complex
spectra a correlation needs; :class:`ComplexFft` here is the same
constant-geometry radix-2 design (C-level ``map`` per stage) for complex input.
Both real inputs are packed into one complex FFT, and the FFT length is only
``next_pow2(window)``: with ``w = window − τmax`` every ``j + τ`` stays below
``window``, so the circular correlation never wraps. Two 4096-point FFTs per
reading (~5 ms) keep the tuner far inside its 45 ms budget in pure Python.
"""

from __future__ import annotations

import cmath
import math
import queue
import sys
import threading
from array import array
from dataclasses import dataclass
from itertools import accumulate, repeat
from operator import add, itemgetter, mul, sub

from .analysis.fft import sanitize_samples
from .capture import Backend, Format, GstBackend, _pop_error
from .decode import gst, make
from .protocol import NO_AUDIO_DEVICE, EngineError

#: Window length in seconds: 4096 samples at 48 kHz.
WINDOW_SECONDS = 4096.0 / 48000.0
#: Lowest detectable fundamental (5-string bass B0 = 30.87 Hz).
MIN_HZ = 28.0
#: Highest detectable fundamental (violin E5 = 659.25 Hz and well above).
MAX_HZ = 1400.0
#: RMS below this counts as silence (no pitch).
SILENCE_RMS = 0.002
#: Readings with a lower clarity (1 − CMND minimum) report no pitch.
MIN_CLARITY = 0.72
#: Maximum CMND allowed for a candidate valley to participate in spectral arbitration.
MAX_CANDIDATE_CMND = 0.42
#: Reading interval (~22 readings per second).
READING_SECONDS = 0.045
DEFAULT_A4_HZ = 440.0
MIN_A4_HZ = 415.0
MAX_A4_HZ = 466.0

TUNER_RATE = 48000
TUNER_CHANNELS = 1
NODE_NAME = "chords-tuner"

SOURCE_ENDED_REASON = "source_ended"
ERROR_REASON = "error"


class _Biquad:
    """Second-order Butterworth biquad with zero-phase reflected ``filtfilt``."""

    __slots__ = ("b0", "b1", "b2", "a1", "a2")

    def __init__(self, b0: float, b1: float, b2: float, a1: float, a2: float) -> None:
        self.b0 = b0
        self.b1 = b1
        self.b2 = b2
        self.a1 = a1
        self.a2 = a2

    @classmethod
    def lowpass(cls, fc: float, rate: float) -> "_Biquad":
        w0 = 2.0 * math.pi * _clamp(fc / rate, 1e-4, 0.48)
        sin_w = math.sin(w0)
        cos_w = math.cos(w0)
        alpha = sin_w / math.sqrt(2.0)
        a0 = 1.0 + alpha
        return cls(
            ((1.0 - cos_w) * 0.5) / a0,
            (1.0 - cos_w) / a0,
            ((1.0 - cos_w) * 0.5) / a0,
            (-2.0 * cos_w) / a0,
            (1.0 - alpha) / a0,
        )

    @classmethod
    def highpass(cls, fc: float, rate: float) -> "_Biquad":
        w0 = 2.0 * math.pi * _clamp(fc / rate, 1e-4, 0.48)
        sin_w = math.sin(w0)
        cos_w = math.cos(w0)
        alpha = sin_w / math.sqrt(2.0)
        a0 = 1.0 + alpha
        return cls(
            ((1.0 + cos_w) * 0.5) / a0,
            -(1.0 + cos_w) / a0,
            ((1.0 + cos_w) * 0.5) / a0,
            (-2.0 * cos_w) / a0,
            (1.0 - alpha) / a0,
        )

    def _steady_state(self, x0: float) -> tuple[float, float]:
        den = 1.0 + self.a1 + self.a2
        y_ss = (x0 * (self.b0 + self.b1 + self.b2) / den) if abs(den) > 1e-12 else 0.0
        z2 = self.b2 * x0 - self.a2 * y_ss
        z1 = (self.b1 + self.b2) * x0 - (self.a1 + self.a2) * y_ss
        return z1, z2

    def filtfilt(self, data: list[float], pad_len: int) -> list[float]:
        n = len(data)
        if n < 4:
            return data
        pad = min(pad_len, n - 1)
        x0 = 2.0 * data[0]
        xn = 2.0 * data[n - 1]
        buf = [x0 - data[pad - k] for k in range(pad)] + data + [xn - data[n - 2 - k] for k in range(pad)]
        b0, b1, b2, a1, a2 = self.b0, self.b1, self.b2, self.a1, self.a2
        # Forward pass.
        z1, z2 = self._steady_state(buf[0])
        for i in range(len(buf)):
            x = buf[i]
            y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            buf[i] = y
        # Backward pass.
        z1, z2 = self._steady_state(buf[-1])
        for i in range(len(buf) - 1, -1, -1):
            x = buf[i]
            y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            buf[i] = y
        return buf[pad:pad + n]


def round_dec(x: float, decimals: int) -> float:
    """Round half away from zero (like Rust's ``f64::round``); never ``-0.0``
    (e.g. cents of −0.04), so the JSON has no ``-0.0``."""
    f = 10.0 ** decimals
    r = math.copysign(math.floor(abs(x) * f + 0.5), x) / f
    return 0.0 if r == 0.0 else r


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


@dataclass(frozen=True)
class Reading:
    """One tuner reading. ``hz``, ``midi`` and ``cents`` are ``None`` when the
    signal is silent or not clearly pitched."""

    hz: float | None
    midi: int | None
    cents: float | None
    clarity: float
    rms: float

    @classmethod
    def unpitched(cls, clarity: float, rms: float) -> "Reading":
        return cls(None, None, None, round_dec(_clamp(clarity, 0.0, 1.0), 3), round_dec(_clamp(rms, 0.0, 1.0), 3))

    def to_json(self) -> dict:
        """The ``tuner`` event fields."""
        return {"hz": self.hz, "midi": self.midi, "cents": self.cents, "clarity": self.clarity, "rms": self.rms}


def midi_and_cents(hz: float, a4_hz: float) -> tuple[int, float]:
    """Nearest MIDI note and the offset from it in cents (−50…+50, one decimal)."""
    midi_float = 69.0 + 12.0 * math.log2(hz / a4_hz)
    midi = int(math.copysign(math.floor(abs(midi_float) + 0.5), midi_float))
    cents = round_dec(_clamp((midi_float - midi) * 100.0, -50.0, 50.0), 1)
    return midi, cents


def parabolic_offset(a: float, b: float, c: float) -> float:
    """Sub-sample offset of the minimum of the parabola through (−1, a),
    (0, b), (1, c). Only for a true local minimum (convex, ``b`` lowest);
    otherwise 0, as a concave fit would push the estimate away from the
    minimum. Clamped to ±0.5."""
    den = a - 2.0 * b + c
    if den > 1e-12 and a >= b and c >= b:
        return _clamp(0.5 * (a - c) / den, -0.5, 0.5)
    return 0.0


class ComplexFft:
    """Forward complex FFT for a power-of-two size ``n`` (Pease constant
    geometry: bit-reverse once, then every stage is the same even/odd split,
    done with C-level ``map`` over precomputed twiddle vectors)."""

    __slots__ = ("n", "_rev", "_twiddles")

    def __init__(self, n: int) -> None:
        if n < 4 or n & (n - 1):
            raise ValueError(f"FFT size must be a power of two >= 4, got {n}")
        self.n = n
        bits = n.bit_length() - 1
        self._rev = itemgetter(*[int(f"{i:0{bits}b}"[::-1], 2) for i in range(n)])
        q = n // 2
        tw = []
        for s in range(1, bits):
            size = 1 << (s + 1)
            shift = bits - 1 - s
            tw.append([cmath.exp(-2j * math.pi * (i >> shift) / size) for i in range(q)])
        self._twiddles = tw

    def forward(self, x: list) -> list:
        """``X[k] = Σ x[j]·e^{−2πi·jk/n}`` of ``n`` complex (or real) values."""
        a = self._rev(x)
        e = a[0::2]
        o = a[1::2]
        a = list(map(add, e, o)) + list(map(sub, e, o))
        for w in self._twiddles:
            e = a[0::2]
            o = list(map(mul, a[1::2], w))
            a = list(map(add, e, o)) + list(map(sub, e, o))
        return a


class PitchDetector:
    """Hybrid YIN + spectral harmonic pitch detector over a rolling mono window."""

    def __init__(self, rate: int, a4_hz: float = DEFAULT_A4_HZ, *, min_hz: float = MIN_HZ, max_hz: float = MAX_HZ):
        rate = max(int(rate), 4000)
        rate_f = float(rate)
        self.rate = rate
        self.a4_hz = _clamp(float(a4_hz), MIN_A4_HZ, MAX_A4_HZ)
        self.min_hz = _clamp(float(min_hz), MIN_HZ, MAX_HZ - 1.0)
        self.max_hz = _clamp(float(max_hz), min(self.min_hz + 1.0, MAX_HZ), MAX_HZ)
        window = max(int(math.floor(rate_f * WINDOW_SECONDS + 0.5)), 64)
        self.window = window
        self.tau_max = min(math.ceil(rate_f / self.min_hz), window // 2)
        self.tau_min = max(math.floor(rate_f / self.max_hz), 2)
        self.w = window - self.tau_max  # integration window
        fft_len = 1 << (window - 1).bit_length()
        self.fft_len = fft_len
        self._fft = ComplexFft(fft_len)
        self._pad = [0.0] * (fft_len - window)
        self._hann = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / (window - 1)) for i in range(window)]
        self._filter_pad = min(512, window // 2)
        # High-pass only when min_hz >= 45 Hz (guitar/violin/ukulele), keeping bass B0/E1
        # and low-rate signals free of low-cut edge distortion while attenuating 50/60 Hz hum.
        self._hp = _Biquad.highpass(_clamp(self.min_hz * 0.78, 32.0, 0.25 * rate_f), rate_f) if self.min_hz >= 45.0 else None
        fc_lp = _clamp(self.max_hz * 3.5, 2200.0, 3400.0)
        self._lp = _Biquad.lowpass(fc_lp, rate_f) if fc_lp < 0.38 * rate_f else None
        self._ring = array("f", bytes(4 * window))
        self._head = 0  # next write index
        self._filled = 0

    def push(self, samples) -> None:
        """Append mono samples (non-finite ones count as 0)."""
        s = sanitize_samples(samples)
        n = self.window
        m = len(s)
        if m == 0:
            return
        if m >= n:
            self._ring[:] = s[m - n:]
            self._head = 0
            self._filled = n
            return
        h = self._head
        first = min(m, n - h)
        self._ring[h:h + first] = s[:first]
        if first < m:
            self._ring[:m - first] = s[first:]
        self._head = (h + m) % n
        self._filled = min(self._filled + m, n)

    def frame(self) -> list:
        """The filled part of the window, oldest sample first."""
        n, h, f = self.window, self._head, self._filled
        if f == n:
            return (self._ring[h:] + self._ring[:h]).tolist()
        start = (h - f) % n
        if start + f <= n:
            return self._ring[start:start + f].tolist()
        return (self._ring[start:] + self._ring[:(start + f) % n]).tolist()

    def analyze(self) -> Reading:
        """Analyse the current window."""
        x = self.frame()
        length = len(x)
        if length == 0:
            return Reading.unpitched(0.0, 0.0)
        mean = math.fsum(x) / length
        x = [v - mean for v in x]
        rms = math.sqrt(math.fsum(map(mul, x, x)) / length)
        if rms < SILENCE_RMS or length < self.window:
            return Reading.unpitched(0.0, rms)
        # Zero-phase bandpass removes sub-rumble / mains hum and high-frequency buzz/overtones.
        if self._hp is not None:
            x = self._hp.filtfilt(x, self._filter_pad)
        if self._lp is not None:
            x = self._lp.filtfilt(x, self._filter_pad)
        fmean = math.fsum(x) / length
        x = [v - fmean for v in x]
        filt_rms = math.sqrt(math.fsum(map(mul, x, x)) / length)
        if filt_rms < SILENCE_RMS * 0.75:
            return Reading.unpitched(0.0, rms)
        # Skip half-filled pluck attack transients (silence in first half, sudden loud pluck in second).
        half = length // 2
        e_first = math.fsum(map(mul, x[:half], x[:half]))
        e_second = math.fsum(map(mul, x[half:], x[half:]))
        if e_second > 12.0 * max(e_first, 1e-12):
            return Reading.unpitched(0.0, rms)
        found = self.yin_hybrid(x)
        if found is None:
            return Reading.unpitched(0.0, rms)
        tau, clarity = found
        hz = self.rate / tau
        if clarity < MIN_CLARITY or not (self.min_hz * 0.97 <= hz <= self.max_hz * 1.03):
            return Reading.unpitched(clarity, rms)
        midi, cents = midi_and_cents(hz, self.a4_hz)
        return Reading(round_dec(hz, 2), midi, cents, round_dec(clarity, 3), round_dec(min(rms, 1.0), 3))

    def correlation(self, x: list) -> list:
        """``r(τ) = Σ_{j<w} x_j·x_{j+τ}`` for ``τ = 0…τmax`` by one packed
        complex FFT (``z = a + i·b``) and one inverse."""
        w, n, L = self.w, self.window, self.fft_len
        z = list(map(complex, x[:w] + [0.0] * (n - w) + self._pad, x + self._pad))
        Z = self._fft.forward(z)
        # Zr[k] = conj(Z[−k]); 2A = Z + Zr, 2iB = Z − Zr.
        Zr = list(map(complex.conjugate, [Z[0]] + Z[:0:-1]))
        a2 = map(add, Z, Zr)
        b2i_conj = map(complex.conjugate, map(sub, Z, Zr))
        # conj(conj(A)·B) = (2A)·conj(2iB)·(i/4); r = Re(ifft(C)) = Re(fft(conj C))/L.
        y = self._fft.forward(list(map(mul, a2, b2i_conj)))
        scale = -1.0 / (4.0 * L)  # Re(i·v) = −Im(v)
        return [v.imag * scale for v in y[:self.tau_max + 1]]

    def _refine_tau(self, diff: list[float], tau: int) -> float:
        tau_min, tau_max = self.tau_min, self.tau_max
        t = max(tau_min, min(tau, tau_max - 1))
        if t > tau_min and diff[t - 1] < diff[t] and diff[t - 1] <= diff[t + 1]:
            t -= 1
        elif t + 1 < tau_max and diff[t + 1] < diff[t] and diff[t + 1] < diff[t - 1]:
            t += 1
        if 1 < t < tau_max:
            return float(t) + parabolic_offset(diff[t - 1], diff[t], diff[t + 1])
        return float(t)

    def _local_min_near(self, cmnd: list[float], center_tau: float) -> int | None:
        tau_min, tau_max = self.tau_min, self.tau_max
        lo = max(tau_min, int(math.floor(center_tau * 0.94)))
        hi = min(tau_max - 1, int(math.ceil(center_tau * 1.06)))
        if lo > hi:
            return None
        best = lo
        best_v = cmnd[lo]
        for t in range(lo + 1, hi + 1):
            if cmnd[t] < best_v:
                best_v = cmnd[t]
                best = t
        while best > tau_min and cmnd[best - 1] < cmnd[best]:
            best -= 1
        while best + 1 < tau_max and cmnd[best + 1] < cmnd[best]:
            best += 1
        return best

    def _harmonic_power(self, spec_pow: list[float], f0: float, k: int, nyquist_cap: float, bin_hz: float) -> float:
        fk = f0 * k
        if fk <= 0.0 or fk >= nyquist_cap:
            return 0.0
        max_bin = len(spec_pow) - 1
        hw = min(max(0.032 * fk, 0.85 * bin_hz), 0.35 * f0)
        lo = max(1, int(math.floor((fk - hw) / bin_hz)))
        hi = min(max_bin - 1, int(math.ceil((fk + hw) / bin_hz)))
        if lo > hi:
            return 0.0
        best_b = -1
        best_v = 0.0
        tol_hz = max(0.05 * fk, 0.65 * bin_hz)
        for b in range(lo, hi + 1):
            v = spec_pow[b]
            if v > best_v and v >= spec_pow[b - 1] and v >= spec_pow[b + 1]:
                if abs(b * bin_hz - fk) <= tol_hz:
                    best_v = v
                    best_b = b
        if best_b < 0:
            return 0.0
        # 1x-length Hann main lobe spans 3 bins (b-1..=b+1, >99% of tone power).
        return spec_pow[best_b - 1] + spec_pow[best_b] + spec_pow[best_b + 1]

    def _refine_hz_spectral(self, spec_pow: list[float], approx_hz: float, bin_hz: float) -> float | None:
        max_bin = len(spec_pow) - 1
        hw = max(0.035 * approx_hz, 2.0 * bin_hz)
        lo = max(2, int(math.floor((approx_hz - hw) / bin_hz)))
        hi = min(max_bin - 2, int(math.ceil((approx_hz + hw) / bin_hz)))
        if lo > hi:
            return None
        best_b = -1
        best_v = 0.0
        for b in range(lo, hi + 1):
            v = spec_pow[b]
            if v > best_v and v >= spec_pow[b - 1] and v >= spec_pow[b + 1]:
                best_v = v
                best_b = b
        if best_b < 0 or best_v <= 1e-18:
            return None
        l_v = math.log(max(spec_pow[best_b - 1], 1e-30))
        c_v = math.log(max(spec_pow[best_b], 1e-30))
        r_v = math.log(max(spec_pow[best_b + 1], 1e-30))
        den = l_v - 2.0 * c_v + r_v
        delta = _clamp(0.5 * (l_v - r_v) / den, -0.5, 0.5) if den < -1e-12 else 0.0
        return (best_b + delta) * bin_hz

    def yin_hybrid(self, x: list[float]):
        """Hybrid YIN + spectral harmonic arbitration: returns ``(sub_sample_tau, clarity)``."""
        tau_max, tau_min, w = self.tau_max, self.tau_min, self.w
        if tau_min >= tau_max:
            return None
        r = self.correlation(x)
        prefix = list(accumulate(map(mul, x, x), initial=0.0))
        e0 = prefix[w]
        diff = [0.0] + [max(0.0, e0 + prefix[t + w] - prefix[t] - 2.0 * r[t]) for t in range(1, tau_max + 1)]
        running = list(accumulate(diff))
        cmnd = [1.0] + [diff[t] * t / running[t] if running[t] > 0.0 else 1.0 for t in range(1, tau_max + 1)]

        tau_global = min(range(tau_min, tau_max), key=cmnd.__getitem__)
        cmnd_global = cmnd[tau_global]
        if cmnd_global > MAX_CANDIDATE_CMND:
            return self._refine_tau(diff, tau_global), _clamp(1.0 - cmnd_global, 0.0, 1.0)

        # Hann-windowed power spectrum for harmonic verification.
        windowed = list(map(mul, x, self._hann)) + self._pad
        spec = self._fft.forward(windowed)
        half_len = self.fft_len // 2 + 1
        spec_pow = [c.real * c.real + c.imag * c.imag for c in spec[:half_len]]
        bin_hz = self.rate / self.fft_len
        nyquist_cap = min(0.45 * self.rate, 3500.0)
        lo_bin = max(1, int(math.floor((self.min_hz * 0.75) / bin_hz)))
        hi_bin = min(half_len - 1, int(math.ceil(nyquist_cap / bin_hz)))
        max_dom_bin = min(hi_bin, int(math.ceil((self.max_hz * 1.03) / bin_hz)))
        total_spec_pow = math.fsum(spec_pow[lo_bin:hi_bin + 1])
        if total_spec_pow <= 1e-18:
            return self._refine_tau(diff, tau_global), _clamp(1.0 - cmnd_global, 0.0, 1.0)
        dom_bin = max(range(lo_bin, max_dom_bin + 1), key=spec_pow.__getitem__)

        # Collect true interior CMND valleys below MAX_CANDIDATE_CMND.
        valleys: list[int] = []
        for t in range(tau_min + 1, tau_max - 1):
            v = cmnd[t]
            if v <= MAX_CANDIDATE_CMND and v <= cmnd[t - 1] and v < cmnd[t + 1]:
                valleys.append(t)
        if not valleys or (tau_min < tau_global < tau_max - 1 and tau_global not in valleys):
            valleys.append(tau_global)

        # Also seed from the dominant spectral peak and its sub-multiples.
        dom_hz = dom_bin * bin_hz
        if dom_hz >= self.min_hz * 0.95:
            for mult in (1, 2, 3, 4):
                target_tau = self.rate * mult / dom_hz
                if tau_min <= target_tau <= tau_max:
                    cand = self._local_min_near(cmnd, target_tau)
                    if cand is not None and cmnd[cand] <= MAX_CANDIDATE_CMND and cand not in valleys:
                        valleys.append(cand)

        # Score candidates by YIN periodicity, harmonic coverage, and low-harmonic energy (k=1..3).
        best_tau = tau_global
        best_score = -1e9
        for cand in valleys:
            f0 = self.rate / self._refine_tau(diff, cand)
            max_h = max(1, min(8, int(math.floor(nyquist_cap / f0))))
            harm_e = 0.0
            low3_e = 0.0
            for k in range(1, max_h + 1):
                p = self._harmonic_power(spec_pow, f0, k, nyquist_cap, bin_hz)
                harm_e += p
                if k <= 3:
                    low3_e += p
            harm_ratio = _clamp(harm_e / total_spec_pow, 0.0, 1.0)
            low3_ratio = _clamp(low3_e / total_spec_pow, 0.0, 1.0)
            periodicity = _clamp(1.0 - cmnd[cand], 0.0, 1.0)
            score = 0.48 * periodicity + 0.27 * harm_ratio + 0.25 * low3_ratio
            if score > best_score + 1e-4 or (abs(score - best_score) <= 1e-4 and cand < best_tau):
                best_score = score
                best_tau = cand

        # Demote harmonic-UP errors (e.g. detecting E3/E4 when E2 was played with weak f1).
        for d in (4, 3, 2):
            target = best_tau * d
            if target > tau_max:
                continue
            tau_down = self._local_min_near(cmnd, float(target))
            if tau_down is None or cmnd[tau_down] > 0.25 or cmnd[tau_down] > cmnd[best_tau] + 0.06:
                continue
            f_down = self.rate / self._refine_tau(diff, tau_down)
            max_h = max(d, min(12, int(math.floor(nyquist_cap / f_down))))
            e_mult = 0.0
            e_non_mult = 0.0
            max_mult = 0.0
            max_non_mult = 0.0
            for k in range(1, max_h + 1):
                p = self._harmonic_power(spec_pow, f_down, k, nyquist_cap, bin_hz)
                if k % d == 0:
                    e_mult += p
                    if p > max_mult:
                        max_mult = p
                else:
                    e_non_mult += p
                    if p > max_non_mult:
                        max_non_mult = p
            total = e_mult + e_non_mult
            if total > 0.0 and e_non_mult / total >= 0.22 and max_non_mult >= 0.08 * max_mult:
                best_tau = tau_down
                break

        # Promote subharmonic-DOWN errors (e.g. E4 with sympathetic E2 or 50 Hz hum).
        promoted_from_deep = False
        for _ in range(4):
            f_curr = self.rate / self._refine_tau(diff, best_tau)
            promoted = False
            for m in (4, 3, 2, 5, 6, 7, 8, 9):
                target = best_tau / m
                if target < tau_min:
                    continue
                tau_up = self._local_min_near(cmnd, target)
                if tau_up is None or cmnd[tau_up] > MAX_CANDIDATE_CMND:
                    continue
                cmnd_up = cmnd[tau_up]
                max_h = max(m, min(16, int(math.floor(nyquist_cap / f_curr))))
                e_up = 0.0
                e_non_up = 0.0
                h_m = 0.0
                max_mid = 0.0
                for k in range(1, max_h + 1):
                    p = self._harmonic_power(spec_pow, f_curr, k, nyquist_cap, bin_hz)
                    if k % m == 0:
                        e_up += p
                        if k == m:
                            h_m = p
                    else:
                        e_non_up += p
                        if 1 < k < m and p > max_mid:
                            max_mid = p
                total = e_up + e_non_up
                if total <= 0.0 or e_up <= 0.0 or h_m <= 0.0:
                    continue
                non_up_ratio = e_non_up / total
                if m == 2:
                    should_promote = (
                        (non_up_ratio < 0.08 and cmnd_up < 0.36)
                        or (non_up_ratio < 0.12 and cmnd_up <= cmnd[best_tau] + 0.03)
                    )
                else:
                    should_promote = (
                        (non_up_ratio < 0.20 and max_mid < 0.25 * h_m and cmnd_up < 0.38)
                        or (non_up_ratio < 0.35 and max_mid < 0.10 * h_m and e_up > 1.8 * e_non_up and cmnd_up < 0.38)
                        or (m >= 4 and max_mid < 0.05 * h_m and e_up > 1.15 * e_non_up and cmnd_up < 0.38)
                    )
                if should_promote:
                    if cmnd[best_tau] < 0.18 and e_up / total_spec_pow > 0.50:
                        promoted_from_deep = True
                    best_tau = tau_up
                    promoted = True
                    break
            if not promoted:
                break

        refined = self._refine_tau(diff, best_tau)
        cmnd_best = cmnd[best_tau]
        clarity = _clamp(1.0 - cmnd_best, 0.0, 1.0)
        # Spectral log-parabolic peak refinement when low-frequency interference biases time-domain diff.
        approx_hz = self.rate / refined
        if (promoted_from_deep or cmnd_best > 0.08) and approx_hz >= 120.0:
            f1_pow = self._harmonic_power(spec_pow, approx_hz, 1, nyquist_cap, bin_hz)
            if f1_pow >= 0.25 * total_spec_pow:
                spec_hz = self._refine_hz_spectral(spec_pow, approx_hz, bin_hz)
                if spec_hz is not None and abs(spec_hz / approx_hz - 1.0) <= 0.03:
                    refined = self.rate / spec_hz

        if promoted_from_deep and cmnd_best < 0.38:
            clarity = max(clarity, _clamp(0.88 * (1.0 - cmnd_global), 0.0, 1.0))
        elif clarity < MIN_CLARITY and cmnd_best < 0.36:
            f0 = self.rate / refined
            max_h = max(1, min(6, int(math.floor(nyquist_cap / f0))))
            harm_e = math.fsum(self._harmonic_power(spec_pow, f0, k, nyquist_cap, bin_hz) for k in range(1, max_h + 1))
            if _clamp(harm_e / total_spec_pow, 0.0, 1.0) >= 0.55 and cmnd_best <= 0.32:
                clarity = max(clarity, MIN_CLARITY + 0.04)

        return refined, clarity

    def yin(self, x: list):
        """Backwards-compatible alias for :meth:`yin_hybrid`."""
        res = self.yin_hybrid(x)
        if res is None:
            return None
        tau, clarity = res
        return tau, 1.0 - clarity


class TunerMeter:
    """Feeds a detector with interleaved blocks; a reading every ~45 ms of audio."""

    def __init__(self, fmt: Format, a4_hz: float = DEFAULT_A4_HZ, *, min_hz: float = MIN_HZ, max_hz: float = MAX_HZ):
        self.detector = PitchDetector(fmt.rate, a4_hz, min_hz=min_hz, max_hz=max_hz)
        self.channels = max(1, fmt.channels)
        self.hop = max(1, int(math.floor(fmt.rate * READING_SECONDS + 0.5)))
        self.since = 0

    def push(self, block) -> list[Reading]:
        ch = self.channels
        if ch == 1:
            mono = block
        else:
            n = len(block) // ch
            # fsum raises on +inf and -inf together: non-finite samples count as silence.
            fin = math.isfinite
            mono = [math.fsum(x if fin(x) else 0.0 for x in block[i * ch:(i + 1) * ch]) / ch
                    for i in range(n)]
        out = []
        at = 0
        total = len(mono)
        while at < total:
            take = min(self.hop - self.since, total - at)
            self.detector.push(mono[at:at + take])
            at += take
            self.since += take
            if self.since >= self.hop:
                self.since = 0
                out.append(self.detector.analyze())
        return out


# ---------------------------------------------------------------- backend

class SourceError:
    """Put into the block queue by a backend whose stream failed (``None``
    means it simply ended)."""

    def __init__(self, message: str = ""):
        self.message = message


def put_terminal(blocks: queue.Queue, item) -> None:
    """Queue the end of the stream (``None`` or a :class:`SourceError`); a full
    queue drops its oldest audio blocks rather than the end."""
    for _ in range(1000):
        try:
            blocks.put_nowait(item)
            return
        except queue.Full:
            try:
                blocks.get_nowait()
            except queue.Empty:
                pass


def tuner_pipeline(source: str):
    """The microphone pipeline for ``pipewiresrc`` or ``pulsesrc`` (not started):
    mono F32LE at :data:`TUNER_RATE` into an ``appsink``."""
    Gst = gst()
    pipe = Gst.Pipeline.new(NODE_NAME)
    if source == "pipewiresrc":
        src = make("pipewiresrc", "src")
        # No stream.capture.sink: the default source (the microphone), not the
        # monitor of the default sink like Listen.
        props = Gst.Structure.new_from_string(
            "props,media.type=Audio,media.category=Capture,media.role=Music,"
            f"node.name={NODE_NAME},application.name=Chords")
        src.set_property("stream-properties", props)
        try:
            src.set_property("client-name", "Chords")
        except TypeError:
            pass
    elif source == "pulsesrc":
        src = make("pulsesrc", "src")  # no device: the default source
        try:
            src.set_property("client-name", "Chords")
        except TypeError:
            pass
    else:  # any other live source (manual tests: audiotestsrc is-live=true)
        src = make(source, "src")
        if source == "audiotestsrc":
            src.set_property("is-live", True)
    conv = make("audioconvert")
    rs = make("audioresample")
    cf = make("capsfilter")
    cf.set_property("caps", Gst.Caps.from_string(
        f"audio/x-raw,format=F32LE,layout=interleaved,rate={TUNER_RATE},channels={TUNER_CHANNELS}"))
    sink = make("appsink", "sink")
    sink.set_property("sync", False)
    sink.set_property("emit-signals", True)
    sink.set_property("max-buffers", 8)
    sink.set_property("drop", True)
    for e in (src, conv, rs, cf, sink):
        pipe.add(e)
    src.link(conv)
    conv.link(rs)
    rs.link(cf)
    cf.link(sink)
    return pipe, sink


class GstTunerBackend(GstBackend):
    """The default microphone (``pipewiresrc``, else ``pulsesrc``), mono 48 kHz.
    A stream error puts a :class:`SourceError` into the queue, an EOS ``None``."""

    def start(self, blocks: queue.Queue) -> Format:
        Gst = gst()
        self._blocks = blocks
        problems = []
        for name in self.sources:
            if Gst.ElementFactory.find(name) is None:
                problems.append(f"{name} is missing")
                continue
            pipe, sink = tuner_pipeline(name)
            sink.connect("new-sample", self._on_sample)
            ret = pipe.set_state(Gst.State.PLAYING)
            if ret != Gst.StateChangeReturn.FAILURE:
                ret, _c, _p = pipe.get_state(5 * Gst.SECOND)
            if ret in (Gst.StateChangeReturn.SUCCESS, Gst.StateChangeReturn.NO_PREROLL):
                self.pipe = pipe
                # The pipeline is passed in: stop() may clear self.pipe at any time.
                self._bus_thread = threading.Thread(target=self._watch_bus, args=(pipe,), name="tuner-bus",
                                                    daemon=True)
                self._bus_thread.start()
                return Format(TUNER_RATE, TUNER_CHANNELS)
            msg = _pop_error(Gst, pipe) or "the microphone stream did not start"
            problems.append(f"{name}: {msg}")
            pipe.set_state(Gst.State.NULL)
        raise EngineError(NO_AUDIO_DEVICE, "no microphone stream (" + "; ".join(problems) + ")")

    def _watch_bus(self, pipe):
        Gst = gst()
        bus = pipe.get_bus()
        while not self._stop.is_set():
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is None:
                continue
            item = None
            if msg.type == Gst.MessageType.ERROR:
                err, _ = msg.parse_error()
                item = SourceError(err.message if err is not None else "stream error")
            put_terminal(self._blocks, item)
            return


# ---------------------------------------------------------------- session

class TunerSink:
    """What a tuner session reports."""

    def reading(self, r: Reading) -> None: ...
    def stopped(self, reason: str) -> None: ...  # the source ended without a stop


def _stop_backend(backend: Backend) -> None:
    try:
        backend.stop()
    except Exception as e:  # noqa: BLE001 - cleanup must go on
        print(f"chords engine: stopping the tuner failed: {e}", file=sys.stderr)


def run_session(backend: Backend, blocks: queue.Queue, fmt: Format, a4_hz: float, ctl: queue.Queue,
                sink: TunerSink, *, min_hz: float = MIN_HZ, max_hz: float = MAX_HZ):
    """Run one tuner session until a message arrives on ``ctl`` or the source
    ends (blocking; call on its own thread). ``blocks`` is the queue the
    already started ``backend`` writes to. The backend is always stopped.

    Returns the ``ctl`` message that stopped the session, or ``None`` when it
    ended by itself (then ``sink.stopped`` has been called)."""
    try:
        meter = TunerMeter(fmt, a4_hz, min_hz=min_hz, max_hz=max_hz)
        while True:
            try:
                return ctl.get_nowait()
            except queue.Empty:
                pass
            try:
                b = blocks.get(timeout=0.02)
            except queue.Empty:
                continue
            if b is None or isinstance(b, SourceError):
                _stop_backend(backend)
                sink.stopped(ERROR_REASON if isinstance(b, SourceError) else SOURCE_ENDED_REASON)
                return None
            for r in meter.push(b):
                sink.reading(r)
    except Exception as e:  # noqa: BLE001 - the session must end cleanly
        print(f"chords engine: tuner session failed: {type(e).__name__}: {e}", file=sys.stderr)
        _stop_backend(backend)
        sink.stopped(ERROR_REASON)
        return None
    finally:
        _stop_backend(backend)  # idempotent
