"""Fast pure-Python real FFT (Pease constant-geometry radix-2 with C-level map ops).

Computes exact Hann-windowed magnitude spectra for power-of-two FFT sizes
(1024, 2048, 4096, ...) with precomputed bit-reversal indices, Hann windows,
stage twiddle vectors, and real-unpack coefficients.
"""

from __future__ import annotations

import cmath
import math
from array import array
from functools import lru_cache
from operator import add, itemgetter, mul, sub
from typing import Callable, Sequence


def hann(n: int) -> list[float]:
    """Periodic Hann window of length `n` matching `spectrum.rs::hann`."""
    two_pi_over_n = 2.0 * math.pi / n
    cos = math.cos
    return [0.5 - 0.5 * cos(two_pi_over_n * i) for i in range(n)]


def sanitize_samples(x: Sequence[float]) -> array:
    """Float32 samples with every NaN/±Inf replaced by 0.0.

    An ``array('f')`` that is already clean is returned as it is (no copy);
    anything else is copied. ``min``/``max`` cannot be used as the check:
    they skip a NaN that is not the first element (agy H6). The sum of
    float32 samples is finite unless one of them is NaN/Inf (it cannot
    overflow a double)."""
    isfinite = math.isfinite
    if isinstance(x, array) and x.typecode == "f":
        if isfinite(sum(x)):
            return x
        out = array("f", x)
    else:
        out = array("f", x)
        if isfinite(sum(out)):
            return out
    for i, v in enumerate(out):
        if not isfinite(v):
            out[i] = 0.0
    return out


class RealFftPlan:
    """Reusable Hann-windowed real FFT magnitude plan for power-of-two size `n`."""

    __slots__ = (
        "n",
        "half",
        "_win_e",
        "_win_o",
        "_get_rev",
        "_twiddles",
        "_u_c1",
        "_u_c2",
    )

    def __init__(self, n: int) -> None:
        if n < 4 or (n & (n - 1)) != 0:
            raise ValueError(f"FFT size must be a power of two >= 4, got {n}")
        self.n = n
        half = n // 2
        self.half = half
        bits = half.bit_length() - 1
        rev = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(half)]
        q = half // 2
        twiddles: list[list[complex] | None] = []
        for s in range(bits):
            size = 1 << (s + 1)
            shift = bits - 1 - s
            if s == 0:
                twiddles.append(None)
            else:
                twiddles.append(
                    [cmath.exp(-2j * math.pi * (idx >> shift) / size) for idx in range(q)]
                )
        win = hann(n)
        self._win_e = win[0::2]
        self._win_o = win[1::2]
        self._get_rev = itemgetter(*rev)
        self._twiddles = twiddles[1:]
        self._u_c1 = [0.5 - 0.5j * cmath.exp(-2j * math.pi * k / n) for k in range(1, half)]
        self._u_c2 = [0.5 + 0.5j * cmath.exp(-2j * math.pi * k / n) for k in range(1, half)]

    def mag_from_slice(self, x: Sequence[float], start: int, total_len: int) -> list[float]:
        """Compute magnitude spectrum (`n // 2 + 1` floats) for `x[start : start + n]`."""
        n = self.n
        _map = map
        _add = add
        _sub = sub
        _mul = mul
        _abs = abs
        _complex = complex
        _conj = complex.conjugate

        end = start + n
        if end <= total_len:
            xe = _map(_mul, x[start:end:2], self._win_e)
            xo = _map(_mul, x[start + 1 : end : 2], self._win_o)
        else:
            # Zero-padded tail frame (rare: only last 1..few frames).
            avail = max(0, total_len - start)
            frame = [0.0] * n
            if avail > 0:
                frame[:avail] = x[start : start + avail]
            xe = _map(_mul, frame[0::2], self._win_e)
            xo = _map(_mul, frame[1::2], self._win_o)

        a = self._get_rev(list(_map(_complex, xe, xo)))
        # Stage 0 (twiddles are all 1)
        e = a[0::2]
        o = a[1::2]
        a = list(_map(_add, e, o)) + list(_map(_sub, e, o))
        # Remaining stages
        for w in self._twiddles:
            e = a[0::2]
            o = list(_map(_mul, a[1::2], w))
            a = list(_map(_add, e, o)) + list(_map(_sub, e, o))

        a0 = a[0]
        x_mid = _map(
            _add,
            _map(_mul, a[1:], self._u_c1),
            _map(_mul, _map(_conj, a[:0:-1]), self._u_c2),
        )
        mag = [_abs(a0.real + a0.imag)]
        mag.extend(_map(_abs, x_mid))
        mag.append(_abs(a0.real - a0.imag))
        return mag


@lru_cache(maxsize=8)
def get_rfft_plan(n: int) -> RealFftPlan:
    """Return a cached `RealFftPlan` for power-of-two size `n`."""
    return RealFftPlan(n)
