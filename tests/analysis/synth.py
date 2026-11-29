"""Synthetic test signals (tests only).

Port of Maprisma Chords `engine/src/analysis/synth.rs`.
"""

from __future__ import annotations

import math
from array import array
from typing import Callable, Sequence


def midi_hz(m: float) -> float:
    return 440.0 * (2.0 ** ((m - 69.0) / 12.0))


def chord_tone(notes: Sequence[int], secs: float, rate: int, detune: float = 0.0) -> array:
    """Steady sum of sines for the given MIDI notes, `detune` in semitones."""
    n = int(secs * rate)
    amp = 0.8 / len(notes)
    omegas = [math.tau * midi_hz(m + detune) / rate for m in notes]
    sin = math.sin
    out = array("f", [0.0]) * n
    for i in range(n):
        s = 0.0
        for w in omegas:
            s += sin(w * i)
        out[i] = amp * s
    return out


def voicing(root_pc: int, intervals: Sequence[int]) -> list[int]:
    """Notes (bass + triad/tetrad in octave 4) of a chord."""
    v = [48 + root_pc]
    for iv in intervals:
        v.append(60 + root_pc + iv)
    return v


def strummed(chords: Sequence[tuple[Sequence[int], int]], bpm: float, rate: int) -> array:
    """Strummed chords: every beat re-attacked with decaying envelope + noise click."""
    beat = 60.0 / bpm
    total_beats = sum(c[1] for c in chords)
    n = int((total_beats * beat + 0.5) * rate)
    x = [0.0] * n
    seed = 12345
    b = 0
    click_len = int(0.01 * rate)
    inv_click = 1.0 / (0.01 * rate)
    inv_rate = 1.0 / rate
    sin = math.sin
    exp = math.exp
    tau = math.tau

    for notes, n_beats in chords:
        amp = 0.6 / len(notes)
        omegas = [tau * midi_hz(float(m)) * inv_rate for m in notes]
        length = int(beat * rate)
        for _ in range(n_beats):
            t0 = int(b * beat * rate)
            lim = min(length, n - t0)
            for i in range(lim):
                t = i * inv_rate
                env = amp * exp(-t * 3.0)
                s = 0.0
                for w in omegas:
                    s += sin(w * i)
                s *= env
                if i < click_len:
                    seed = (seed * 1664525 + 1013904223) & 0xFFFFFFFF
                    r = (seed >> 9) / float(1 << 23) * 2.0 - 1.0
                    s += 0.15 * r * (1.0 - i * inv_click)
                x[t0 + i] += s
            b += 1
    return array("f", x)


def click_track(bpm: float, secs: float, rate: int) -> array:
    """Click track: 10 ms decaying 1.5 kHz bursts at `bpm`."""
    n = int(secs * rate)
    x = [0.0] * n
    period = 60.0 / bpm * rate
    click = int(0.02 * rate)
    inv_rate = 1.0 / rate
    sin = math.sin
    exp = math.exp
    tau = math.tau
    k = 0
    # Precompute one click template
    tmpl = [0.8 * exp(-(i * inv_rate) * 300.0) * sin(tau * 1500.0 * (i * inv_rate)) for i in range(click)]
    while True:
        t0 = int(math.floor(k * period + 0.5))
        if t0 >= n:
            break
        lim = min(click, n - t0)
        for i in range(lim):
            x[t0 + i] += tmpl[i]
        k += 1
    return array("f", x)


def click_track_eighths(bpm: float, secs: float, rate: int) -> array:
    """Eighth-note click track: loud clicks on beats, softer ones between."""
    beats_sig = click_track(bpm, secs, rate)
    half = int(math.floor(60.0 / bpm / 2.0 * rate + 0.5))
    x = list(beats_sig)
    n = len(x)
    for i in range(n - half):
        x[i + half] += 0.5 * beats_sig[i]
    return array("f", x)


def ks_pluck(freq: float, secs: float, rate: int, amp: float, seed: int) -> array:
    """Karplus-Strong plucked string at `freq` Hz for `secs` seconds."""
    n = int(secs * rate)
    period = max(2, int(math.floor(rate / freq + 0.5)))
    s = max(1, seed) & 0xFFFFFFFF
    buf = [0.0] * period
    inv_23 = 1.0 / float(1 << 23)
    for i in range(period):
        s = (s * 1664525 + 1013904223) & 0xFFFFFFFF
        buf[i] = (s >> 9) * inv_23 * 2.0 - 1.0
    out = [0.0] * n
    for i in range(n):
        idx = i % period
        nxt = idx + 1
        if nxt == period:
            nxt = 0
        a = buf[idx]
        b = buf[nxt]
        out[i] = amp * a
        buf[idx] = 0.498 * (a + b)
    return array("f", out)


def mix_at(dst: list[float], src: Sequence[float], at: int) -> None:
    """Mix `src` into `dst` starting at sample `at`."""
    need = at + len(src)
    if len(dst) < need:
        dst.extend([0.0] * (need - len(dst)))
    for i, v in enumerate(src):
        dst[at + i] += v


def harmonic_tone(midi_at: Callable[[float], float], secs: float, rate: int, amp: float) -> array:
    """Harmonic tone (8 harmonics, 1/h) whose pitch follows `midi_at(t)`."""
    n = int(secs * rate)
    phase = 0.0
    out = [0.0] * n
    inv_rate = 1.0 / rate
    tau_inv_rate = math.tau * inv_rate
    sin = math.sin
    for i in range(n):
        t = i * inv_rate
        f = midi_hz(midi_at(t))
        phase += tau_inv_rate * f
        a_env = t / 0.02
        if a_env > 1.0:
            a_env = 1.0
        r_env = (secs - t) / 0.02
        if r_env < 0.0:
            r_env = 0.0
        elif r_env > 1.0:
            r_env = 1.0
        s = (
            sin(phase)
            + sin(phase * 2.0) * 0.5
            + sin(phase * 3.0) / 3.0
            + sin(phase * 4.0) * 0.25
            + sin(phase * 5.0) * 0.2
            + sin(phase * 6.0) / 6.0
            + sin(phase * 7.0) / 7.0
            + sin(phase * 8.0) * 0.125
        )
        out[i] = amp * a_env * r_env * s * 0.5
    return array("f", out)


def speech_like(secs: float, rate: int, seed: int) -> array:
    """Speech-like signal (male range)."""
    return speech_like_with(secs, rate, seed, 95.0, 60.0, 0.05, 0.1)


def speech_like_with(
    secs: float,
    rate: int,
    seed: int,
    f_lo: float,
    f_span: float,
    gap_lo: float,
    gap_span: float,
) -> array:
    """Speech-like signal with configurable pitch range and syllable pauses."""
    n = int(secs * rate)
    out = [0.0] * n
    s_rng = max(1, seed) & 0xFFFFFFFF
    inv_23 = 1.0 / float(1 << 23)

    def _rnd() -> float:
        nonlocal s_rng
        s_rng = (s_rng * 1664525 + 1013904223) & 0xFFFFFFFF
        return (s_rng >> 9) * inv_23

    formants = ((700.0, 1200.0), (400.0, 2000.0), (300.0, 900.0), (550.0, 1700.0))
    t0 = 0.0
    phase = 0.0
    pi = math.pi
    tau = math.tau
    sin = math.sin
    exp = math.exp
    inv_rate = 1.0 / rate
    tau_inv_rate = tau * inv_rate

    while t0 < secs - 0.4:
        syl = 0.15 + 0.2 * _rnd()
        f_start = f_lo + f_span * _rnd()
        f_end = f_lo + f_span * _rnd()
        f1, f2 = formants[int(_rnd() * 3.99)]
        a = int(t0 * rate)
        length = int(syl * rate)
        jp = _rnd() * tau
        jf = 6.0 + 4.0 * _rnd()
        inv_len = 1.0 / max(1, length)
        lim = min(length, n - a)
        for i in range(lim):
            u = i * inv_len
            tt = i * inv_rate
            jitter = 2.0 ** (0.3 * sin(tau * jf * tt + jp) / 12.0)
            f = (f_start + (f_end - f_start) * u + 25.0 * sin(pi * u)) * jitter
            phase += tau_inv_rate * f
            su = sin(pi * u)
            env = su * su
            s = 0.0
            for h in range(1, 41):
                fh = f * h
                if fh > 5000.0:
                    break
                d1 = (fh - f1) / 150.0
                d2 = (fh - f2) / 200.0
                g = exp(-(d1 * d1)) + 0.6 * exp(-(d2 * d2)) + 0.05
                s += g * sin(phase * h)
            out[a + i] += 0.3 * env * s + 0.04 * env * (_rnd() * 2.0 - 1.0)
        gap = gap_lo + gap_span * _rnd()
        b = a + length
        gap_n = min(int(gap * rate), max(0, n - b))
        for i in range(gap_n):
            out[b + i] += 0.05 * (_rnd() * 2.0 - 1.0)
        t0 += syl + gap
    return array("f", out)
