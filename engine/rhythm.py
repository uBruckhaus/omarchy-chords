"""Rhythm trainer: a sample-accurate step sequencer (drums, click and a
strummed guitar) played on the default output, independent of the loaded
track (port of ``rhythm.rs``). Same architecture as :mod:`engine.tone`:

- :class:`Bank`: the pure-Python one-shot sounds (kick, snare, closed and open
  hat, three clicks, down / up / muted strums by Karplus–Strong from
  :func:`engine.tone.karplus_strong`), rendered once per output rate (the
  drums are cached) and again for the strums when ``chord_freqs`` change;
- :class:`RhythmState`: the sequencer clock and a pool of :data:`MAX_VOICES`
  voices, rendered in 10 ms chunks (:meth:`RhythmState.render`); steps fire on
  their exact frame, a stopped or restarted pattern fades out over 10 ms, a
  soft limiter keeps the sum below ±1;
- :class:`RhythmPlayer`: the rhythm thread that owns the output
  (:class:`engine.tone.GstToneDevice` = ``appsrc ! audioconvert !
  audioresample ! <sink>``), answers ``rhythm_start`` / ``rhythm_update`` /
  ``rhythm_stop`` / ``rhythm_preview_hit``, sends ``rhythm_tick`` and
  ``rhythm_stopped`` events and closes the output after a second of silence.

The output is kept ~60 ms ahead (like the tone); ``rhythm_tick`` reports the
position that is being *heard*, not the one being rendered.
"""

from __future__ import annotations

import math
import queue
import sys
import threading
import time
from array import array
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from itertools import repeat
from operator import add, mul
from typing import Any

from .protocol import BAD_REQUEST, CANCELLED, INTERNAL, NO_AUDIO_DEVICE, EngineError, Out, event
from .tone import AHEAD_S, CHUNK_S, MAX_HZ, MIN_HZ, TONE_RATE, GstToneDevice, ToneDevice, karplus_strong

MIN_BPM = 30.0
MAX_BPM = 240.0
MIN_BEATS_PER_BAR = 2
MAX_BEATS_PER_BAR = 12
SUBDIVISIONS = (1, 2, 3, 4)
BEAT_UNITS = (4, 8)
MAX_SWING = 0.65
MAX_COUNT_IN_BARS = 2
MAX_RAMP_BARS = 16
MAX_RAMP_STEP_BPM = 20.0
MAX_STEPS = 192
MAX_CHORD_FREQS = 6
#: Polyphony of the voice pool.
MAX_VOICES = 24
#: Master volume when none is given.
DEFAULT_VOLUME = 0.9
#: Open E major, low to high: the strum chord when none is given.
DEFAULT_CHORD: tuple[float, ...] = (82.41, 123.47, 164.81, 207.65, 246.94, 329.63)
#: Fade of a stopped / restarted sequencer and of choked voices.
FADE_S = 0.010
#: The output closes after this long without sound.
IDLE_CLOSE_S = 1.0
#: ``rhythm_tick`` at least this often while playing (and on every step).
TICK_EVERY_S = 0.025
#: Limiter knee: samples below pass unchanged, above are bent towards ±1.
LIMIT_KNEE = 0.8
#: Unexpected failures in a row after which the rhythm thread gives up.
MAX_FAILURES = 20

CHANNELS = ("strum", "kick", "snare", "hat", "click")
DRUM_KITS = (
    "acoustic", "cajon", "latin", "jazz", "electronic", "woodblock",
    "tabla", "djembe", "darbuka", "taiko",
)
DEFAULT_KIT = "acoustic"
SOUNDS = ("kick", "snare", "hat_closed", "hat_open", "click_accent", "click_beat", "click_sub",
          "strum_d", "strum_u", "strum_x")
#: Accepted extra names of ``rhythm_preview_hit`` kinds.
SOUND_ALIASES = {"hat": "hat_closed", "click": "click_beat"}
STRUMS = {"D": "strum_d", "U": "strum_u", "X": "strum_x"}
_CHANNEL_OF = {
    "kick": "kick", "snare": "snare", "hat_closed": "hat", "hat_open": "hat",
    "click_accent": "click", "click_beat": "click", "click_sub": "click",
    "strum_d": "strum", "strum_u": "strum", "strum_x": "strum",
}
_STRUM_SOUNDS = frozenset(("strum_d", "strum_u", "strum_x"))

_TWO_PI = 2.0 * math.pi


# ---------------------------------------------------------------- synthesis

def _lcg(seed: int) -> tuple[int, float]:
    """Deterministic noise in −1…1 (the u32 LCG of ``rhythm.rs``)."""
    seed = (seed * 1_664_525 + 1_013_904_223) & 0xFFFF_FFFF
    return seed, (seed >> 8) / float(1 << 24) * 2.0 - 1.0


def _samples(secs: float, rate: int) -> int:
    return max(1, int(math.floor(secs * rate + 0.5)))


def _normalize(x: list, peak: float) -> array:
    m = max((abs(v) for v in x), default=0.0)
    if m > 1e-9:
        k = peak / m
        return array("f", map(mul, x, repeat(k)))
    return array("f", x)


def _tail_fade(x: list, n: int) -> None:
    """Linear fade-out over the last ``n`` samples (no click at the end)."""
    length = len(x)
    n = min(n, length)
    for i in range(n):
        x[length - 1 - i] *= i / n


def kick(rate: int) -> array:
    """Sine with a 150 → 48 Hz pitch drop, a 4 ms click transient, soft-clipped."""
    rf = float(rate)
    seed = 0x6B1C
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.6)
    out = []
    for i in range(_samples(0.35, rate)):
        t = i / rf
        f = 48.0 + (150.0 - 48.0) * exp(-t / 0.035)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.16)
        if t < 0.004:
            seed, r = _lcg(seed)
            click = 0.5 * r * (1.0 - t / 0.004)
        else:
            click = 0.0
        out.append(tanh(1.6 * (body + click)) / norm)
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.9)


class _BandPass:
    """RBJ biquad band-pass (constant 0 dB peak gain)."""

    __slots__ = ("b0", "b2", "a1", "a2", "x1", "x2", "y1", "y2")

    def __init__(self, hz: float, q: float, rate: int):
        w = _TWO_PI * min(hz, 0.45 * rate) / rate
        alpha = math.sin(w) / (2.0 * q)
        a0 = 1.0 + alpha
        self.b0 = alpha / a0
        self.b2 = -alpha / a0
        self.a1 = -2.0 * math.cos(w) / a0
        self.a2 = (1.0 - alpha) / a0
        self.x1 = self.x2 = self.y1 = self.y2 = 0.0

    def run(self, x: float) -> float:
        y = self.b0 * x + self.b2 * self.x2 - self.a1 * self.y1 - self.a2 * self.y2
        self.x2, self.x1 = self.x1, x
        self.y2, self.y1 = self.y1, y
        return y


def snare(rate: int) -> array:
    """A resonant ~190 Hz shell plus band-passed noise (the wires)."""
    rf = float(rate)
    seed = 0x5A4E
    bp = _BandPass(3200.0, 0.7, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.25, rate)):
        t = i / rf
        shell = 0.6 * sin(_TWO_PI * 190.0 * t) * exp(-t / 0.055) + 0.25 * sin(_TWO_PI * 330.0 * t) * exp(-t / 0.035)
        seed, r = _lcg(seed)
        wires = 1.6 * bp.run(r) * exp(-t / 0.075)
        out.append(shell + wires)
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.7)


_HAT_PARTIALS = (205.3, 304.4, 369.6, 522.7, 540.0, 800.0)


def hat(rate: int, secs: float, decay: float) -> array:
    """808-style hat: six detuned square partials plus noise, high-passed."""
    rf = float(rate)
    seed = 0x4A7
    cutoff = min(7000.0, 0.35 * rf)
    # One-pole high-pass (applied twice for a steeper slope).
    k = math.exp(-_TWO_PI * cutoff / rf)
    x1 = y1 = x2 = y2 = 0.0
    exp = math.exp
    freqs = [f * 1.7 for f in _HAT_PARTIALS]
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        metal = 0.0
        for f in freqs:
            ph = f * t
            metal += 1.0 if ph - math.floor(ph) < 0.5 else -1.0
        seed, r = _lcg(seed)
        x = 0.6 * metal / 6.0 + 0.5 * r
        h1 = k * (y1 + x - x1)
        x1, y1 = x, h1
        h2 = k * (y2 + h1 - x2)
        x2, y2 = h1, h2
        out.append(h2 * exp(-t / decay))
    _tail_fade(out, _samples(0.008, rate))
    return _normalize(out, 0.35)


def click(rate: int, partials: tuple[tuple[float, float], ...], peak: float) -> array:
    """Woodblock click: a ~22 ms burst of the given partials (1 ms attack)."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in partials if f < nyq]
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.022, rate)):
        t = i / rf
        s = 0.0
        for f, a in parts:
            s += a * sin(_TWO_PI * f * t)
        out.append(s * min(t / 0.001, 1.0) * exp(-t / 0.0055))
    _tail_fade(out, _samples(0.003, rate))
    return _normalize(out, peak)


def strum(kind: str, freqs, rate: int) -> array:
    """A strum over ``freqs`` (low to high). ``"D"`` (down): low → high
    strings 9 ms apart, warm; ``"U"`` (up): high → low 7 ms apart, brighter
    and lighter on the bass strings; ``"X"`` (mute): a short damped chuck
    with a pick transient."""
    rf = float(rate)
    freqs = list(freqs) if freqs else list(DEFAULT_CHORD)
    n_str = len(freqs)
    if kind == "U":
        secs, gap, bright, t60 = 1.4, 0.007, 0.85, 1.6
    elif kind == "X":
        secs, gap, bright, t60 = 0.12, 0.003, 0.5, 0.06
    else:
        secs, gap, bright, t60 = 1.6, 0.009, 0.55, 2.0
    length = _samples(secs, rate)
    out = [0.0] * length
    attack = 0.0015 * rf  # 1.5 ms pick attack per string: no click at the onset
    n_att = int(math.ceil(attack))
    for k, hz in enumerate(freqs):
        # Order of the strings in time.
        order = n_str - 1 - k if kind == "U" else k
        at = int(math.floor(order * gap * rf + 0.5))
        if at >= length:
            continue
        # Up strums hit the high strings hardest.
        amp = 0.55 + 0.45 * k / (max(n_str, 2) - 1) if kind == "U" else 1.0
        s = karplus_strong(hz, (length - at) / rf, rate, bright, t60, False, (0x51 + 7919 * k) & 0xFFFF_FFFF)
        m = min(len(s), length - at)
        head = min(n_att, m)
        for i in range(head):
            out[at + i] += s[i] * amp * min(i / attack, 1.0)
        if m > head:
            out[at + head:at + m] = map(add, out[at + head:at + m], map(mul, s[head:m], repeat(amp)))
    if kind == "X":
        # Pick transient on top of the damped strings.
        seed = 0x9C
        prev = 0.0
        for i in range(min(_samples(0.006, rate), length)):
            seed, x = _lcg(seed)
            out[i] += 0.8 * (x - prev) * math.exp(-(i / rf) / 0.0015)
            prev = x
    _tail_fade(out, _samples(0.02 if kind == "X" else 0.08, rate))
    return _normalize(out, 0.55)


def _cajon_kick(rate: int) -> array:
    """Woody Cajon bass: warm box-bass thump 115 -> 62 Hz + 220 Hz box resonance."""
    rf = float(rate)
    seed = 0xCA01
    bp_palm = _BandPass(480.0, 1.0, rate)
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.35)
    out = []
    for i in range(_samples(0.28, rate)):
        t = i / rf
        f = 62.0 + (115.0 - 62.0) * exp(-t / 0.028)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.11)
        box = 0.38 * sin(_TWO_PI * 220.0 * t) * exp(-t / 0.045)
        seed, r = _lcg(seed)
        palm = 0.22 * bp_palm.run(r) * exp(-t / 0.012)
        out.append(tanh(1.35 * (body + box + palm)) / norm)
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.88)


def _cajon_snare(rate: int) -> array:
    """Cajon tapa slap: snappy high-end slap + 340 Hz woody knock."""
    rf = float(rate)
    seed = 0xCA02
    bp = _BandPass(2600.0, 0.8, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.18, rate)):
        t = i / rf
        knock = (0.55 * sin(_TWO_PI * 340.0 * t) * exp(-t / 0.022)
                 + 0.25 * sin(_TWO_PI * 610.0 * t) * exp(-t / 0.014))
        seed, r = _lcg(seed)
        wires = 1.35 * bp.run(r) * exp(-t / 0.045)
        slap = 0.45 * r * (1.0 - t / 0.004) if t < 0.004 else 0.0
        out.append(knock + wires + slap)
    _tail_fade(out, _samples(0.015, rate))
    return _normalize(out, 0.72)


def _cajon_shaker(rate: int, secs: float, decay: float, attack: float, peak: float) -> array:
    """Sand shaker: band-passed noise with a rounded shaker sweep attack."""
    rf = float(rate)
    seed = 0xCA03
    bp_hi = _BandPass(min(5800.0, 0.38 * rf), 1.2, rate)
    bp_mid = _BandPass(min(3200.0, 0.30 * rf), 1.4, rate)
    exp = math.exp
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        seed, r = _lcg(seed)
        env = min(t / attack, 1.0) * exp(-t / decay)
        out.append((bp_hi.run(r) + 0.45 * bp_mid.run(r)) * env)
    _tail_fade(out, _samples(0.010, rate))
    return _normalize(out, peak)


def _latin_conga(rate: int) -> array:
    """Open Conga Tumba: resonant 185 -> 130 Hz skin drop + warm overtone."""
    rf = float(rate)
    seed = 0x1A71
    bp_slap = _BandPass(1100.0, 1.2, rate)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.30, rate)):
        t = i / rf
        f = 130.0 + (185.0 - 130.0) * exp(-t / 0.025)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.115) + 0.32 * sin(1.58 * phase) * exp(-t / 0.045)
        seed, r = _lcg(seed)
        slap = 0.45 * bp_slap.run(r) * (1.0 - t / 0.006) if t < 0.006 else 0.0
        out.append(body + slap)
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.85)


def _latin_bongo(rate: int) -> array:
    """Bright Bongo/Timbale slap: 480 -> 340 Hz head + crisp rim crack."""
    rf = float(rate)
    seed = 0x1A72
    bp_rim = _BandPass(2800.0, 1.4, rate)
    phase = 0.0
    exp, sin = math.exp, math.sin
    nyq = 0.45 * rf
    rim_hz = min(1680.0, nyq)
    out = []
    for i in range(_samples(0.20, rate)):
        t = i / rf
        f = 340.0 + (480.0 - 340.0) * exp(-t / 0.018)
        phase += _TWO_PI * f / rf
        head = 0.75 * sin(phase) * exp(-t / 0.048) + 0.42 * sin(2.14 * phase) * exp(-t / 0.026)
        seed, r = _lcg(seed)
        rim = 0.55 * sin(_TWO_PI * rim_hz * t) * exp(-t / 0.012) + 0.75 * bp_rim.run(r) * exp(-t / 0.018)
        out.append(head + rim)
    _tail_fade(out, _samples(0.015, rate))
    return _normalize(out, 0.74)


def _latin_cabasa(rate: int, secs: float, decay: float, attack: float, peak: float) -> array:
    """Cabasa/Maraca rasp: high-frequency bead noise with subtle rhythmic modulation."""
    rf = float(rate)
    seed = 0x1A73
    bp = _BandPass(min(6800.0, 0.40 * rf), 1.6, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        seed, r = _lcg(seed)
        beads = 0.75 + 0.25 * sin(_TWO_PI * 95.0 * t)
        env = min(t / attack, 1.0) * exp(-t / decay) * beads
        out.append(bp.run(r) * env)
    _tail_fade(out, _samples(0.008, rate))
    return _normalize(out, peak)


def _clave_click(rate: int, partials: tuple[tuple[float, float], ...], peak: float) -> array:
    """Hardwood clave click: resonant ~30 ms high-Q wood ring."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in partials if f < nyq]
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.030, rate)):
        t = i / rf
        s = 0.0
        for f, a in parts:
            s += a * sin(_TWO_PI * f * t)
        out.append(s * min(t / 0.0007, 1.0) * exp(-t / 0.0085))
    _tail_fade(out, _samples(0.004, rate))
    return _normalize(out, peak)


def _jazz_kick(rate: int) -> array:
    """Soft warm feathered jazz kick with gentle wool-beater onset."""
    rf = float(rate)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.30, rate)):
        t = i / rf
        f = 56.0 + (108.0 - 56.0) * exp(-t / 0.045)
        phase += _TWO_PI * f / rf
        att = min(t / 0.004, 1.0)
        body = sin(phase) * exp(-t / 0.125) + 0.15 * sin(2.0 * phase) * exp(-t / 0.060)
        out.append(att * body)
    _tail_fade(out, _samples(0.025, rate))
    return _normalize(out, 0.75)


def _jazz_brush(rate: int) -> array:
    """Airy wire-brush swish snare with gentle coated-head warmth."""
    rf = float(rate)
    seed = 0x7A22
    bp = _BandPass(min(4200.0, 0.36 * rf), 0.65, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.24, rate)):
        t = i / rf
        seed, r = _lcg(seed)
        swish = 1.4 * bp.run(r) * min(t / 0.016, 1.0) * exp(-t / 0.095)
        head = 0.25 * sin(_TWO_PI * 175.0 * t) * min(t / 0.005, 1.0) * exp(-t / 0.050)
        out.append(swish + head)
    _tail_fade(out, _samples(0.025, rate))
    return _normalize(out, 0.60)


_RIDE_PARTIALS = (
    (415.0, 0.55), (623.0, 0.50), (891.0, 0.45), (1247.0, 0.42),
    (1793.0, 0.38), (2411.0, 0.32), (3187.0, 0.26),
)


def _jazz_ride(rate: int, secs: float, decay: float, ping_gain: float, wash_gain: float, peak: float) -> array:
    """Shimmering jazz Ride cymbal: inharmonic metallic partials + high-passed sizzle."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in _RIDE_PARTIALS if f < nyq]
    ping_hz = min(2650.0, 0.38 * rf)
    cutoff = min(6200.0, 0.36 * rf)
    k = math.exp(-_TWO_PI * cutoff / rf)
    x1 = y1 = x2 = y2 = 0.0
    seed = 0x7A23
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        metal = 0.0
        for f, a in parts:
            metal += a * sin(_TWO_PI * f * t)
        metal *= 0.28 * exp(-t / (decay * 0.95))
        ping = ping_gain * sin(_TWO_PI * ping_hz * t) * exp(-t / 0.008)
        seed, r = _lcg(seed)
        h1 = k * (y1 + r - x1)
        x1, y1 = r, h1
        h2 = k * (y2 + h1 - x2)
        x2, y2 = h1, h2
        sizzle = wash_gain * h2 * exp(-t / decay)
        out.append(metal + ping + sizzle)
    _tail_fade(out, _samples(0.015, rate))
    return _normalize(out, peak)


def _electronic_kick(rate: int) -> array:
    """Deep sub-808 boom: 160 -> 44 Hz pitch sweep with long sub-bass sustain."""
    rf = float(rate)
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.3)
    out = []
    for i in range(_samples(0.50, rate)):
        t = i / rf
        f = 44.0 + (160.0 - 44.0) * exp(-t / 0.026)
        phase += _TWO_PI * f / rf
        sub = sin(phase) * exp(-t / 0.26)
        punch = 0.35 * sin(_TWO_PI * 900.0 * t) * (1.0 - t / 0.002) if t < 0.002 else 0.0
        out.append(tanh(1.3 * (sub + punch)) / norm)
    _tail_fade(out, _samples(0.03, rate))
    return _normalize(out, 0.90)


def _electronic_snare(rate: int) -> array:
    """Tight multi-tap 808 clap + 210 Hz synth snare body."""
    rf = float(rate)
    seed = 0xE808
    bp_mid = _BandPass(1600.0, 0.85, rate)
    bp_hi = _BandPass(min(3800.0, 0.38 * rf), 0.9, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.24, rate)):
        t = i / rf
        body = (0.55 * sin(_TWO_PI * 210.0 * t) * exp(-t / 0.045)
                + 0.20 * sin(_TWO_PI * 340.0 * t) * exp(-t / 0.025))
        tap_env = 0.0
        for d in (0.0, 0.011, 0.022):
            if t >= d:
                tap_env += exp(-(t - d) / 0.005)
        if t >= 0.022:
            tap_env += 0.85 * exp(-(t - 0.022) / 0.065)
        seed, r = _lcg(seed)
        clap = (1.2 * bp_mid.run(r) + 0.65 * bp_hi.run(r)) * tap_env
        out.append(body + clap)
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.74)


def _electronic_hat(rate: int, secs: float, decay: float, peak: float) -> array:
    """Metallic 808 hi-hat: bright 6-oscillator square cluster, band/high-passed."""
    rf = float(rate)
    seed = 0xE809
    bp = _BandPass(min(8500.0, 0.40 * rf), 0.9, rate)
    cutoff = min(7500.0, 0.36 * rf)
    k = math.exp(-_TWO_PI * cutoff / rf)
    x1 = y1 = 0.0
    exp = math.exp
    freqs = [f * 2.05 for f in _HAT_PARTIALS]
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        metal = 0.0
        for f in freqs:
            ph = f * t
            metal += 1.0 if ph - math.floor(ph) < 0.5 else -1.0
        seed, r = _lcg(seed)
        x = bp.run(0.85 * metal / 6.0 + 0.15 * r)
        h1 = k * (y1 + x - x1)
        x1, y1 = x, h1
        out.append(h1 * exp(-t / decay))
    _tail_fade(out, _samples(0.008, rate))
    return _normalize(out, peak)


def _electronic_click(rate: int, hz: float, peak: float) -> array:
    """Sharp digital blip click: short clean electronic pulse."""
    rf = float(rate)
    nyq = 0.45 * rf
    f1 = min(hz, nyq)
    f2 = f1 * 2.0 if f1 * 2.0 < nyq else 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.016, rate)):
        t = i / rf
        s = sin(_TWO_PI * f1 * t)
        if f2 > 0.0:
            s += 0.25 * sin(_TWO_PI * f2 * t)
        out.append(s * min(t / 0.0003, 1.0) * exp(-t / 0.004))
    _tail_fade(out, _samples(0.003, rate))
    return _normalize(out, peak)


def _woodblock_kick(rate: int) -> array:
    """Warm low marimba/log-drum at ~210 Hz."""
    rf = float(rate)
    nyq = 0.45 * rf
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.24, rate)):
        t = i / rf
        f = 210.0 + 18.0 * exp(-t / 0.010)
        phase += _TWO_PI * f / rf
        s = sin(phase) * exp(-t / 0.075)
        if 420.0 < nyq:
            s += 0.25 * sin(_TWO_PI * 420.0 * t) * exp(-t / 0.025)
        if 830.0 < nyq:
            s += 0.20 * sin(_TWO_PI * 830.0 * t) * exp(-t / 0.015)
        out.append(s * min(t / 0.0015, 1.0))
    _tail_fade(out, _samples(0.02, rate))
    return _normalize(out, 0.82)


def _woodblock_snare(rate: int) -> array:
    """Crisp high woodblock centered at 820 Hz."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in ((820.0, 1.0), (1640.0, 0.45), (2460.0, 0.28)) if f < nyq]
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.11, rate)):
        t = i / rf
        s = 0.0
        for f, a in parts:
            s += a * sin(_TWO_PI * f * t)
        out.append(s * min(t / 0.0008, 1.0) * exp(-t / 0.024))
    _tail_fade(out, _samples(0.012, rate))
    return _normalize(out, 0.72)


def _woodblock_rim(rate: int, secs: float, partials: tuple[tuple[float, float], ...],
                   decay: float, peak: float) -> array:
    """Gentle wooden rim tap."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in partials if f < nyq]
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        s = 0.0
        for f, a in parts:
            s += a * sin(_TWO_PI * f * t)
        out.append(s * min(t / 0.0006, 1.0) * exp(-t / decay))
    _tail_fade(out, _samples(0.004, rate))
    return _normalize(out, peak)


def _metronome_tick(rate: int, partials: tuple[tuple[float, float], ...], peak: float) -> array:
    """Crisp mechanical metronome tick: sharp impulse + resonant wooden tick."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in partials if f < nyq]
    seed = 0x4E72
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.016, rate)):
        t = i / rf
        s = 0.0
        for f, a in parts:
            s += a * sin(_TWO_PI * f * t)
        body = s * min(t / 0.0002, 1.0) * exp(-t / 0.0038)
        if t < 0.001:
            seed, r = _lcg(seed)
            imp = 0.6 * r * (1.0 - t / 0.001)
        else:
            imp = 0.0
        out.append(body + imp)
    _tail_fade(out, _samples(0.003, rate))
    return _normalize(out, peak)


def _tabla_baya(rate: int) -> array:
    """Baya (Duggi) bass: expressive 110 -> 155 -> 92 Hz pitch bend + warm membrane overtone."""
    rf = float(rate)
    seed = 0x7AB1
    bp_palm = _BandPass(380.0, 1.0, rate)
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.25)
    out = []
    for i in range(_samples(0.36, rate)):
        t = i / rf
        base = 92.0 + (110.0 - 92.0) * exp(-t / 0.060)
        scoop = 92.0 * (1.0 - exp(-t / 0.014)) * exp(-t / 0.065)
        f = base + scoop
        phase += _TWO_PI * f / rf
        body = (sin(phase) * exp(-t / 0.165)
                + 0.28 * sin(2.0 * phase) * exp(-t / 0.105)
                + 0.12 * sin(2.96 * phase) * exp(-t / 0.050))
        seed, r = _lcg(seed)
        palm = 0.18 * bp_palm.run(r) * exp(-t / 0.010)
        out.append(tanh(1.25 * (body + palm)) / norm)
    _tail_fade(out, _samples(0.025, rate))
    return _normalize(out, 0.88)


def _tabla_daya(rate: int) -> array:
    """Daya (Na / Tin) tuned treble tabla: 330 Hz fundamental + 660 & 990 Hz syahi ring + finger snap."""
    rf = float(rate)
    seed = 0x7AB2
    bp_edge = _BandPass(min(3400.0, 0.38 * rf), 1.2, rate)
    nyq = 0.45 * rf
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.28, rate)):
        t = i / rf
        f = 330.0 + 12.0 * exp(-t / 0.012)
        phase += _TWO_PI * f / rf
        ring = sin(phase) * exp(-t / 0.120)
        if 660.0 < nyq:
            ring += 0.68 * sin(2.0 * phase) * exp(-t / 0.095)
        if 990.0 < nyq:
            ring += 0.42 * sin(3.0 * phase) * exp(-t / 0.065)
        seed, r = _lcg(seed)
        edge = 0.85 * bp_edge.run(r) * exp(-t / 0.007)
        if t < 0.003:
            edge += 0.35 * r * (1.0 - t / 0.003)
        out.append(ring * min(t / 0.0008, 1.0) + edge)
    _tail_fade(out, _samples(0.020, rate))
    return _normalize(out, 0.76)


_MANJIRA_PARTIALS = (
    (3100.0, 1.00), (4720.0, 0.72), (6540.0, 0.50), (8210.0, 0.32),
)


def _tabla_manjira(rate: int, secs: float, decay: float, peak: float) -> array:
    """Manjira small brass hand cymbals: ringing high brass partials + crisp strike."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in _MANJIRA_PARTIALS if f < nyq]
    if not parts:
        parts = [(0.36 * rf, 1.0), (0.42 * rf, 0.6)]
    seed = 0x7AB3
    bp_hit = _BandPass(min(4800.0, 0.38 * rf), 1.3, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        bell = 0.0
        for f, a in parts:
            bell += a * (sin(_TWO_PI * f * t) + 0.45 * sin(_TWO_PI * (f * 1.0035) * t))
        bell *= exp(-t / decay)
        seed, r = _lcg(seed)
        hit = 0.45 * bp_hit.run(r) * exp(-t / 0.004)
        out.append(bell * min(t / 0.0005, 1.0) + hit)
    _tail_fade(out, _samples(0.010, rate))
    return _normalize(out, peak)


def _tabla_click(rate: int, hz: float, peak: float) -> array:
    """Ghungroo / Dholak rim tap: crisp high tap with bright metallic-rim overtone."""
    rf = float(rate)
    nyq = 0.45 * rf
    f1 = min(hz, nyq)
    f2 = f1 * 1.48 if f1 * 1.48 < nyq else 0.0
    seed = 0x7AB4
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.026, rate)):
        t = i / rf
        s = sin(_TWO_PI * f1 * t) * exp(-t / 0.0065)
        if f2 > 0.0:
            s += 0.48 * sin(_TWO_PI * f2 * t) * exp(-t / 0.0045)
        if t < 0.002:
            seed, r = _lcg(seed)
            s += 0.38 * r * (1.0 - t / 0.002)
        out.append(s * min(t / 0.0004, 1.0))
    _tail_fade(out, _samples(0.004, rate))
    return _normalize(out, peak)


def _djembe_bass(rate: int) -> array:
    """Djembe Bass: deep warm goblet palm thump 140 -> 78 Hz + 230 Hz woody shell resonance."""
    rf = float(rate)
    seed = 0xD7E1
    bp_palm = _BandPass(520.0, 0.95, rate)
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.3)
    out = []
    for i in range(_samples(0.32, rate)):
        t = i / rf
        f = 78.0 + (140.0 - 78.0) * exp(-t / 0.026)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.135)
        shell = 0.36 * sin(_TWO_PI * 230.0 * t) * exp(-t / 0.050)
        seed, r = _lcg(seed)
        palm = 0.24 * bp_palm.run(r) * exp(-t / 0.010)
        out.append(tanh(1.3 * (body + shell + palm)) / norm)
    _tail_fade(out, _samples(0.022, rate))
    return _normalize(out, 0.88)


def _djembe_slap(rate: int) -> array:
    """Djembe Slap: sharp cupped-finger crack 540 -> 390 Hz + bright skin slap burst."""
    rf = float(rate)
    seed = 0xD7E2
    bp_slap = _BandPass(min(3100.0, 0.36 * rf), 0.9, rate)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.19, rate)):
        t = i / rf
        f = 390.0 + (540.0 - 390.0) * exp(-t / 0.014)
        phase += _TWO_PI * f / rf
        head = 0.70 * sin(phase) * exp(-t / 0.042) + 0.38 * sin(1.82 * phase) * exp(-t / 0.024)
        seed, r = _lcg(seed)
        slap = 1.45 * bp_slap.run(r) * exp(-t / 0.022)
        if t < 0.004:
            slap += 0.55 * r * (1.0 - t / 0.004)
        out.append(head + slap)
    _tail_fade(out, _samples(0.015, rate))
    return _normalize(out, 0.76)


def _djembe_shekere(rate: int, secs: float, decay: float, open_shake: bool, peak: float) -> array:
    """Shekere beaded gourd rattle: crispy multi-grain bead bursts + hollow gourd resonance."""
    rf = float(rate)
    seed = 0xD7E3 if not open_shake else 0xD7E4
    bp_beads = _BandPass(min(5200.0, 0.38 * rf), 1.1, rate)
    bp_gourd = _BandPass(min(1350.0, 0.25 * rf), 1.8, rate)
    grains = (
        ((0.000, 0.75, 0.014), (0.014, 0.95, 0.018), (0.032, 1.00, 0.022),
         (0.056, 0.85, 0.026), (0.084, 0.70, 0.032), (0.118, 0.50, 0.042))
        if open_shake else
        ((0.000, 1.00, 0.007), (0.008, 0.80, 0.009), (0.017, 0.55, 0.011))
    )
    exp = math.exp
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        g_env = 0.0
        for d, amp, w in grains:
            if t >= d:
                dt = t - d
                g_env += amp * min(dt / 0.002, 1.0) * exp(-dt / w)
        seed, r = _lcg(seed)
        gourd_mix = 0.35 if open_shake else 0.18
        sig = bp_beads.run(r) + gourd_mix * bp_gourd.run(r)
        out.append(sig * g_env * exp(-t / decay))
    _tail_fade(out, _samples(0.010, rate))
    return _normalize(out, peak)


def _djembe_agogo(rate: int, hz: float, peak: float) -> array:
    """Agogo two-tone metal bell: resonant metallic bell fundamental + inharmonic overtones."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a, d) for f, a, d in (
        (hz, 1.00, 0.016),
        (hz * 2.42, 0.45, 0.009),
        (hz * 3.78, 0.22, 0.005),
    ) if f < nyq]
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.045, rate)):
        t = i / rf
        s = 0.0
        for f, a, d in parts:
            s += a * sin(_TWO_PI * f * t) * exp(-t / d)
        out.append(s * min(t / 0.0005, 1.0))
    _tail_fade(out, _samples(0.006, rate))
    return _normalize(out, peak)


def _darbuka_doum(rate: int) -> array:
    """Darbuka Doum: resonant goblet bass 135 -> 96 Hz with clean warm ring."""
    rf = float(rate)
    seed = 0xDA41
    bp_tap = _BandPass(650.0, 1.1, rate)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.36, rate)):
        t = i / rf
        f = 96.0 + (135.0 - 96.0) * exp(-t / 0.032)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.165) + 0.22 * sin(2.0 * phase) * exp(-t / 0.075)
        seed, r = _lcg(seed)
        tap = 0.16 * bp_tap.run(r) * exp(-t / 0.006)
        out.append(body * min(t / 0.001, 1.0) + tap)
    _tail_fade(out, _samples(0.025, rate))
    return _normalize(out, 0.88)


def _darbuka_tek(rate: int) -> array:
    """Darbuka Tek / Ka: tight bright finger-rim snap 680 -> 510 Hz + crisp edge crack."""
    rf = float(rate)
    seed = 0xDA42
    bp_crack = _BandPass(min(3800.0, 0.38 * rf), 1.1, rate)
    nyq = 0.45 * rf
    rim_hz = min(2450.0, nyq)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.16, rate)):
        t = i / rf
        f = 510.0 + (680.0 - 510.0) * exp(-t / 0.012)
        phase += _TWO_PI * f / rf
        skin = 0.68 * sin(phase) * exp(-t / 0.032) + 0.42 * sin(1.94 * phase) * exp(-t / 0.020)
        seed, r = _lcg(seed)
        edge = 0.50 * sin(_TWO_PI * rim_hz * t) * exp(-t / 0.010) + 1.15 * bp_crack.run(r) * exp(-t / 0.014)
        out.append(skin + edge)
    _tail_fade(out, _samples(0.014, rate))
    return _normalize(out, 0.74)


_RIQ_PARTIALS = ((4200.0, 0.90), (5850.0, 0.70), (7900.0, 0.50))


def _darbuka_riq(rate: int, secs: float, decay: float, peak: float) -> array:
    """Riq tambourine jingles: bright brass zills 4200/5850/7900 Hz + high-pass shimmer noise."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in _RIQ_PARTIALS if f < nyq]
    if not parts:
        parts = [(0.37 * rf, 0.65), (0.43 * rf, 0.45)]
    cutoff = min(5600.0, 0.34 * rf)
    k = math.exp(-_TWO_PI * cutoff / rf)
    x1 = y1 = x2 = y2 = 0.0
    seed = 0xDA43
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        zill = 0.0
        for f, a in parts:
            zill += a * sin(_TWO_PI * f * t)
        shimmer = 1.0 + 0.22 * sin(_TWO_PI * 58.0 * t)
        seed, r = _lcg(seed)
        h1 = k * (y1 + r - x1)
        x1, y1 = r, h1
        h2 = k * (y2 + h1 - x2)
        x2, y2 = h1, h2
        out.append((0.42 * zill + 0.85 * h2) * shimmer * min(t / 0.001, 1.0) * exp(-t / decay))
    _tail_fade(out, _samples(0.010, rate))
    return _normalize(out, peak)


def _darbuka_zill_click(rate: int, hz: float, peak: float) -> array:
    """Finger cymbals / zills click: bright shimmering brass ping."""
    rf = float(rate)
    nyq = 0.45 * rf
    f1 = min(hz, nyq)
    f_det = f1 * 1.006 if f1 * 1.006 < nyq else 0.0
    f2 = f1 * 1.62 if f1 * 1.62 < nyq else 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.036, rate)):
        t = i / rf
        s = sin(_TWO_PI * f1 * t)
        if f_det > 0.0:
            s += 0.55 * sin(_TWO_PI * f_det * t)
        if f2 > 0.0:
            s += 0.35 * sin(_TWO_PI * f2 * t) * exp(-t / 0.006)
        out.append(s * min(t / 0.0004, 1.0) * exp(-t / 0.011))
    _tail_fade(out, _samples(0.005, rate))
    return _normalize(out, peak)


def _taiko_odaiko(rate: int) -> array:
    """Odaiko thunderous deep drum: 95 -> 48 Hz massive body + woody bachi stick impact."""
    rf = float(rate)
    seed = 0x7A11
    bp_bachi = _BandPass(880.0, 1.1, rate)
    phase = 0.0
    exp, sin, tanh = math.exp, math.sin, math.tanh
    norm = tanh(1.55)
    out = []
    for i in range(_samples(0.48, rate)):
        t = i / rf
        f = 48.0 + (95.0 - 48.0) * exp(-t / 0.055)
        phase += _TWO_PI * f / rf
        body = sin(phase) * exp(-t / 0.240) + 0.34 * sin(1.59 * phase) * exp(-t / 0.110)
        seed, r = _lcg(seed)
        bachi = 0.40 * sin(_TWO_PI * 520.0 * t) * exp(-t / 0.008) + 0.42 * bp_bachi.run(r) * exp(-t / 0.010)
        out.append(tanh(1.55 * (body + bachi)) / norm)
    _tail_fade(out, _samples(0.032, rate))
    return _normalize(out, 0.90)


def _taiko_shime(rate: int) -> array:
    """Shime-daiko / Fuchi rim strike: tight 360 -> 260 Hz skin + sharp hardwood ka rim."""
    rf = float(rate)
    seed = 0x7A12
    bp_ka = _BandPass(min(2900.0, 0.36 * rf), 1.3, rate)
    nyq = 0.45 * rf
    rim1 = min(1740.0, nyq)
    rim2 = min(2620.0, nyq)
    phase = 0.0
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.22, rate)):
        t = i / rf
        f = 260.0 + (360.0 - 260.0) * exp(-t / 0.016)
        phase += _TWO_PI * f / rf
        skin = 0.65 * sin(phase) * exp(-t / 0.055) + 0.30 * sin(1.59 * phase) * exp(-t / 0.032)
        seed, r = _lcg(seed)
        rim = (0.58 * sin(_TWO_PI * rim1 * t) * exp(-t / 0.014)
               + 0.38 * sin(_TWO_PI * rim2 * t) * exp(-t / 0.010)
               + 0.95 * bp_ka.run(r) * exp(-t / 0.012))
        out.append(skin + rim)
    _tail_fade(out, _samples(0.018, rate))
    return _normalize(out, 0.78)


_KANE_PARTIALS = ((1850.0, 1.00), (2920.0, 0.75), (4410.0, 0.50))


def _taiko_kane(rate: int, secs: float, decay: float, damped: bool, peak: float) -> array:
    """Kane / Chappa bronze gong-bell & small cymbals: 1850/2920/4410 Hz bronze shimmer."""
    rf = float(rate)
    nyq = 0.45 * rf
    parts = [(f, a) for f, a in _KANE_PARTIALS if f < nyq]
    if not parts:
        parts = [(0.34 * rf, 1.0), (0.42 * rf, 0.6)]
    seed = 0x7A13 if damped else 0x7A14
    bp_clash = _BandPass(min(3600.0, 0.38 * rf), 1.0, rate)
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(secs, rate)):
        t = i / rf
        bronze = 0.0
        for f, a in parts:
            bronze += a * (sin(_TWO_PI * f * t) + 0.38 * sin(_TWO_PI * (f * 1.004) * t))
        bronze *= exp(-t / decay)
        seed, r = _lcg(seed)
        clash_decay = 0.008 if damped else 0.028
        clash = (0.55 if damped else 0.35) * bp_clash.run(r) * exp(-t / clash_decay)
        out.append(bronze * min(t / 0.0005, 1.0) + clash)
    _tail_fade(out, _samples(0.012, rate))
    return _normalize(out, peak)


def _taiko_hyoshigi(rate: int, hz: float, peak: float) -> array:
    """Hyoshigi sharp hardwood clappers: resonant dual-wood crack."""
    rf = float(rate)
    nyq = 0.45 * rf
    f1 = min(hz, nyq)
    f2 = f1 * 1.07 if f1 * 1.07 < nyq else 0.0
    f3 = f1 * 1.54 if f1 * 1.54 < nyq else 0.0
    seed = 0x7A15
    exp, sin = math.exp, math.sin
    out = []
    for i in range(_samples(0.034, rate)):
        t = i / rf
        s = sin(_TWO_PI * f1 * t) * exp(-t / 0.0095)
        if f2 > 0.0 and t >= 0.0012:
            dt = t - 0.0012
            s += 0.72 * sin(_TWO_PI * f2 * dt) * exp(-dt / 0.0085)
        if f3 > 0.0:
            s += 0.40 * sin(_TWO_PI * f3 * t) * exp(-t / 0.0055)
        if t < 0.0022:
            seed, r = _lcg(seed)
            s += 0.55 * r * (1.0 - t / 0.0022)
        out.append(s * min(t / 0.0003, 1.0))
    _tail_fade(out, _samples(0.005, rate))
    return _normalize(out, peak)


_DRUM_CACHE: dict[tuple[int, str], dict[str, array]] = {}
_STRUM_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()
_STRUM_CACHE_SIZE = 8


def _cached_drum_sounds(rate: int, kit: str) -> dict[str, array] | None:
    with _CACHE_LOCK:
        return _DRUM_CACHE.get((rate, kit))


def _render_kit(rate: int, kit: str) -> dict[str, array]:
    if kit == "acoustic":
        return {
            "kick": kick(rate),
            "snare": snare(rate),
            "hat_closed": hat(rate, 0.040, 0.011),
            "hat_open": hat(rate, 0.260, 0.085),
            "click_accent": click(rate, ((1500.0, 1.0), (2800.0, 0.6)), 0.65),
            "click_beat": click(rate, ((1000.0, 1.0), (2000.0, 0.15)), 0.5),
            "click_sub": click(rate, ((720.0, 1.0), (1440.0, 0.1)), 0.32),
        }
    if kit == "cajon":
        return {
            "kick": _cajon_kick(rate),
            "snare": _cajon_snare(rate),
            "hat_closed": _cajon_shaker(rate, 0.065, 0.020, 0.008, 0.36),
            "hat_open": _cajon_shaker(rate, 0.220, 0.075, 0.014, 0.38),
            "click_accent": click(rate, ((2450.0, 1.0), (3200.0, 0.45), (1225.0, 0.25)), 0.62),
            "click_beat": click(rate, ((1900.0, 1.0), (2650.0, 0.35), (950.0, 0.20)), 0.48),
            "click_sub": click(rate, ((1380.0, 1.0), (2050.0, 0.25)), 0.32),
        }
    if kit == "latin":
        return {
            "kick": _latin_conga(rate),
            "snare": _latin_bongo(rate),
            "hat_closed": _latin_cabasa(rate, 0.055, 0.015, 0.004, 0.36),
            "hat_open": _latin_cabasa(rate, 0.210, 0.068, 0.010, 0.38),
            "click_accent": _clave_click(rate, ((2550.0, 1.0), (3450.0, 0.50)), 0.66),
            "click_beat": _clave_click(rate, ((2100.0, 1.0), (2950.0, 0.35)), 0.50),
            "click_sub": _clave_click(rate, ((1600.0, 1.0), (2350.0, 0.25)), 0.34),
        }
    if kit == "jazz":
        return {
            "kick": _jazz_kick(rate),
            "snare": _jazz_brush(rate),
            "hat_closed": _jazz_ride(rate, 0.140, 0.042, 0.85, 0.45, 0.36),
            "hat_open": _jazz_ride(rate, 0.420, 0.160, 0.55, 0.90, 0.38),
            "click_accent": click(rate, ((920.0, 1.0), (1680.0, 0.55), (420.0, 0.35)), 0.60),
            "click_beat": click(rate, ((780.0, 1.0), (1420.0, 0.40), (360.0, 0.30)), 0.46),
            "click_sub": click(rate, ((620.0, 1.0), (1120.0, 0.30)), 0.30),
        }
    if kit == "electronic":
        return {
            "kick": _electronic_kick(rate),
            "snare": _electronic_snare(rate),
            "hat_closed": _electronic_hat(rate, 0.036, 0.009, 0.36),
            "hat_open": _electronic_hat(rate, 0.300, 0.105, 0.38),
            "click_accent": _electronic_click(rate, 2200.0, 0.62),
            "click_beat": _electronic_click(rate, 1400.0, 0.48),
            "click_sub": _electronic_click(rate, 960.0, 0.32),
        }
    if kit == "woodblock":
        return {
            "kick": _woodblock_kick(rate),
            "snare": _woodblock_snare(rate),
            "hat_closed": _woodblock_rim(rate, 0.032, ((1180.0, 1.0), (2150.0, 0.45)), 0.007, 0.36),
            "hat_open": _woodblock_rim(rate, 0.075, ((1180.0, 1.0), (2150.0, 0.55), (3100.0, 0.25)), 0.022, 0.40),
            "click_accent": _metronome_tick(rate, ((1850.0, 1.0), (3100.0, 0.70)), 0.68),
            "click_beat": _metronome_tick(rate, ((1280.0, 1.0), (2400.0, 0.45)), 0.52),
            "click_sub": _metronome_tick(rate, ((880.0, 1.0), (1760.0, 0.25)), 0.34),
        }
    if kit == "tabla":
        return {
            "kick": _tabla_baya(rate),
            "snare": _tabla_daya(rate),
            "hat_closed": _tabla_manjira(rate, 0.048, 0.012, 0.36),
            "hat_open": _tabla_manjira(rate, 0.380, 0.145, 0.40),
            "click_accent": _tabla_click(rate, 2600.0, 0.62),
            "click_beat": _tabla_click(rate, 2100.0, 0.48),
            "click_sub": _tabla_click(rate, 1600.0, 0.32),
        }
    if kit == "djembe":
        return {
            "kick": _djembe_bass(rate),
            "snare": _djembe_slap(rate),
            "hat_closed": _djembe_shekere(rate, 0.068, 0.018, False, 0.36),
            "hat_open": _djembe_shekere(rate, 0.250, 0.088, True, 0.40),
            "click_accent": _djembe_agogo(rate, 1320.0, 0.62),
            "click_beat": _djembe_agogo(rate, 1050.0, 0.48),
            "click_sub": _djembe_agogo(rate, 780.0, 0.34),
        }
    if kit == "darbuka":
        return {
            "kick": _darbuka_doum(rate),
            "snare": _darbuka_tek(rate),
            "hat_closed": _darbuka_riq(rate, 0.055, 0.015, 0.36),
            "hat_open": _darbuka_riq(rate, 0.340, 0.125, 0.40),
            "click_accent": _darbuka_zill_click(rate, 3400.0, 0.60),
            "click_beat": _darbuka_zill_click(rate, 2700.0, 0.46),
            "click_sub": _darbuka_zill_click(rate, 2150.0, 0.32),
        }
    if kit == "taiko":
        return {
            "kick": _taiko_odaiko(rate),
            "snare": _taiko_shime(rate),
            "hat_closed": _taiko_kane(rate, 0.060, 0.016, True, 0.38),
            "hat_open": _taiko_kane(rate, 0.400, 0.155, False, 0.42),
            "click_accent": _taiko_hyoshigi(rate, 2350.0, 0.68),
            "click_beat": _taiko_hyoshigi(rate, 1880.0, 0.52),
            "click_sub": _taiko_hyoshigi(rate, 1480.0, 0.36),
        }
    raise ValueError(f"unknown drum kit: {kit!r}")


def drum_sounds(rate: int, kit: str = DEFAULT_KIT) -> dict[str, array]:
    """Kick, snare, hats and clicks for ``kit`` at ``rate`` (cached per ``(rate, kit)``)."""
    if kit not in DRUM_KITS:
        raise ValueError(f"unknown drum kit: {kit!r}")
    key = (rate, kit)
    with _CACHE_LOCK:
        got = _DRUM_CACHE.get(key)
    if got is not None:
        return got
    sounds = _render_kit(rate, kit)
    with _CACHE_LOCK:
        _DRUM_CACHE[key] = sounds
    return sounds


def strum_sounds(chord, rate: int) -> dict[str, array]:
    """The three strums over ``chord`` at ``rate`` (a small LRU cache)."""
    key = (rate, tuple(float(f) for f in chord))
    with _CACHE_LOCK:
        got = _STRUM_CACHE.get(key)
        if got is not None:
            _STRUM_CACHE.move_to_end(key)
            return got
    sounds = {"strum_d": strum("D", chord, rate), "strum_u": strum("U", chord, rate),
              "strum_x": strum("X", chord, rate)}
    with _CACHE_LOCK:
        _STRUM_CACHE[key] = sounds
        while len(_STRUM_CACHE) > _STRUM_CACHE_SIZE:
            _STRUM_CACHE.popitem(last=False)
    return sounds


@dataclass(frozen=True)
class Bank:
    """All one-shots at one output rate (drums for ``kit``, strums over ``chord``, low to high)."""

    rate: int
    chord: tuple[float, ...]
    pcm: dict
    kit: str = DEFAULT_KIT

    @classmethod
    def new(cls, rate: int, chord=None, kit: str = DEFAULT_KIT) -> "Bank":
        chord = tuple(chord) if chord else DEFAULT_CHORD
        return cls(rate, chord, {**drum_sounds(rate, kit), **strum_sounds(chord, rate)}, kit)

    def with_strums(self, chord, strums: dict) -> "Bank":
        """This bank with the strums replaced (drums shared)."""
        return Bank(self.rate, tuple(chord), {**self.pcm, **strums}, self.kit)

    def with_drums(self, kit: str, drums: dict) -> "Bank":
        """This bank with the drums replaced (strums shared)."""
        return Bank(self.rate, self.chord, {**self.pcm, **drums}, kit)

    def get(self, sound: str) -> array:
        return self.pcm[sound]


# ---------------------------------------------------------------- pattern

@dataclass
class Step:
    """One sequencer step: a strum (``""``, ``"D"``, ``"U"``, ``"X"``) and drum /
    click velocities (0…1). ``accent``: velocities × 1.25 and the accent click."""

    strum: str = ""
    kick: float = 0.0
    snare: float = 0.0
    hat: float = 0.0
    hat_open: float = 0.0
    click: float = 0.0
    accent: bool = False


@dataclass
class RhythmConfig:
    """A validated ``rhythm_start``."""

    bpm: float
    steps: list
    beats_per_bar: int = 4
    beat_unit: int = 4
    subdivision: int = 1
    swing: float = 0.0
    count_in_bars: int = 0
    volume: float = DEFAULT_VOLUME
    ramp_bars: int = 0
    ramp_step_bpm: float = 0.0
    ramp_max_bpm: float = MAX_BPM
    mutes: dict = field(default_factory=lambda: dict.fromkeys(CHANNELS, False))
    volumes: dict = field(default_factory=lambda: dict.fromkeys(CHANNELS, 1.0))
    chord_freqs: tuple | None = None
    kit: str = DEFAULT_KIT

    def steps_per_bar(self) -> int:
        return max(1, self.beats_per_bar * self.subdivision)

    def gain(self, channel: str) -> float:
        if self.mutes.get(channel, False):
            return 0.0
        return self.volumes.get(channel, 1.0) * self.volume

    def ramp_active(self) -> bool:
        return self.ramp_bars > 0 and self.ramp_step_bpm > 0.0

    def reply(self) -> dict:
        return {"bpm": self.bpm, "total_steps": len(self.steps), "steps_per_bar": self.steps_per_bar(),
                "time_signature": f"{self.beats_per_bar}/{self.beat_unit}", "kit": self.kit}


# ---------------------------------------------------------------- validation

def _bad(msg: str) -> EngineError:
    return EngineError(BAD_REQUEST, msg)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _num(p: dict, name: str) -> float | None:
    v = p.get(name)
    if v is None:
        return None
    if _is_num(v) and math.isfinite(float(v)):
        return float(v)
    raise _bad(f"`{name}` must be a number")


def _ranged(p: dict, name: str, lo: float, hi: float) -> float | None:
    x = _num(p, name)
    if x is not None and not (lo <= x <= hi):
        raise _bad(f"`{name}` must be in {lo:g}..{hi:g}")
    return x


def _int(p: dict, name: str, allowed) -> int | None:
    x = _num(p, name)
    if x is None:
        return None
    if x != math.floor(x) or int(x) not in allowed:
        lo, hi = min(allowed), max(allowed)
        raise _bad(f"`{name}` must be a whole number in {lo}..{hi}")
    return int(x)


def _velocity(v: Any, name: str) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if _is_num(v) and 0.0 <= float(v) <= 1.0:
        return float(v)
    raise _bad(f"`{name}` must be a velocity in 0.0..1.0 (or a boolean)")


def parse_steps(v: Any) -> list:
    if not isinstance(v, list):
        raise _bad("`steps` must be an array")
    if not 1 <= len(v) <= MAX_STEPS:
        raise _bad(f"`steps` must have 1..{MAX_STEPS} entries")
    out = []
    for i, it in enumerate(v):
        if not isinstance(it, dict):
            raise _bad(f"`steps[{i}]` must be an object")
        s = it.get("strum")
        if s is None or s in ("", "-"):
            s = ""
        elif not isinstance(s, str):
            raise _bad(f"`steps[{i}].strum` must be a string")
        elif s not in STRUMS:
            raise _bad(f'`steps[{i}].strum` must be "", "D", "U" or "X"')

        def f(k: str) -> float:
            return _velocity(it.get(k), f"steps[{i}].{k}")

        out.append(Step(strum=s, kick=f("kick"), snare=f("snare"), hat=f("hat"), hat_open=f("hat_open"),
                        click=f("click"), accent=f("accent") > 0.0))
    return out


def parse_mutes(v: Any) -> dict:
    if not isinstance(v, dict):
        raise _bad("`mutes` must be an object")
    out = {}
    for k, b in v.items():
        if k not in CHANNELS:
            raise _bad(f"unknown channel `{k}` in `mutes`")
        if not isinstance(b, bool):
            raise _bad(f"`mutes.{k}` must be true or false")
        out[k] = b
    return out


def parse_volumes(v: Any) -> dict:
    if not isinstance(v, dict):
        raise _bad("`volumes` must be an object")
    out = {}
    for k, x in v.items():
        if k not in CHANNELS:
            raise _bad(f"unknown channel `{k}` in `volumes`")
        if not (_is_num(x) and 0.0 <= float(x) <= 1.0):
            raise _bad(f"`volumes.{k}` must be in 0.0..1.0")
        out[k] = float(x)
    return out


def parse_chord(v: Any) -> tuple:
    if not isinstance(v, list):
        raise _bad("`chord_freqs` must be an array of frequencies")
    if not 1 <= len(v) <= MAX_CHORD_FREQS:
        raise _bad(f"`chord_freqs` must have 1..{MAX_CHORD_FREQS} frequencies")
    out = []
    for f in v:
        if not (_is_num(f) and MIN_HZ <= float(f) <= MAX_HZ):
            raise _bad("`chord_freqs` entries must be in 25..2000 Hz")
        out.append(float(f))
    return tuple(out)


def parse_kit(v: Any) -> str:
    if not isinstance(v, str) or v not in DRUM_KITS:
        raise _bad(f"`kit` must be one of {', '.join(DRUM_KITS)}")
    return v


def parse_update(p: dict) -> dict:
    """The fields present in a ``rhythm_update`` (all optional), validated.

    The tempo ramp is flat ``ramp_bars`` / ``ramp_step_bpm`` / ``ramp_max_bpm``; an older client's
    nested ``ramp`` (``{"bars", "step_bpm", "max_bpm"}`` or ``null`` = off) is read too, the flat
    keys winning."""
    ramp = p.get("ramp", ...)
    if ramp is not ... and not any(k in p for k in ("ramp_bars", "ramp_step_bpm", "ramp_max_bpm")):
        if ramp is None:
            p = {**p, "ramp_bars": 0}
        elif isinstance(ramp, dict):
            flat = {"ramp_bars": ramp.get("bars", ramp.get("every_bars", ramp.get("ramp_bars"))),
                    "ramp_step_bpm": ramp.get("step_bpm", ramp.get("ramp_step_bpm")),
                    "ramp_max_bpm": ramp.get("max_bpm", ramp.get("target_bpm", ramp.get("ramp_max_bpm")))}
            p = {**p, **{k: v for k, v in flat.items() if v is not None}}
        else:
            raise _bad("`ramp` must be an object or null")
    u: dict = {}
    for name, val in (
        ("bpm", _ranged(p, "bpm", MIN_BPM, MAX_BPM)),
        ("beats_per_bar", _int(p, "beats_per_bar", range(MIN_BEATS_PER_BAR, MAX_BEATS_PER_BAR + 1))),
        ("beat_unit", _int(p, "beat_unit", BEAT_UNITS)),
        ("subdivision", _int(p, "subdivision", SUBDIVISIONS)),
        ("swing", _ranged(p, "swing", 0.0, MAX_SWING)),
        ("count_in_bars", _int(p, "count_in_bars", range(0, MAX_COUNT_IN_BARS + 1))),
        ("volume", _ranged(p, "volume", 0.0, 1.0)),
        ("ramp_bars", _int(p, "ramp_bars", range(0, MAX_RAMP_BARS + 1))),
        ("ramp_step_bpm", _ranged(p, "ramp_step_bpm", 0.0, MAX_RAMP_STEP_BPM)),
        ("ramp_max_bpm", _ranged(p, "ramp_max_bpm", MIN_BPM, MAX_BPM)),
    ):
        if val is not None:
            u[name] = val
    if p.get("steps") is not None:
        u["steps"] = parse_steps(p["steps"])
    if p.get("mutes") is not None:
        u["mutes"] = parse_mutes(p["mutes"])
    if p.get("volumes") is not None:
        u["volumes"] = parse_volumes(p["volumes"])
    if p.get("chord_freqs") is not None:
        u["chord_freqs"] = parse_chord(p["chord_freqs"])
    if p.get("kit") is not None:
        u["kit"] = parse_kit(p["kit"])
    return u


def parse_start(p: dict) -> RhythmConfig:
    """Parse and validate a ``rhythm_start`` (``bpm`` and ``steps`` required)."""
    u = parse_update(p)
    for need in ("bpm", "steps"):
        if need not in u:
            raise _bad(f"rhythm_start needs `{need}`")
    cfg = RhythmConfig(bpm=u["bpm"], steps=u["steps"])
    _apply(cfg, u)
    return cfg


def _apply(cfg: RhythmConfig, u: dict) -> None:
    """Every field of an update except the grid / steps bookkeeping."""
    for k in ("bpm", "beats_per_bar", "beat_unit", "subdivision", "swing", "count_in_bars", "volume",
              "ramp_bars", "ramp_step_bpm", "ramp_max_bpm", "chord_freqs", "kit"):
        if k in u:
            setattr(cfg, k, u[k])
    if u.get("steps"):
        cfg.steps = u["steps"]
    if "mutes" in u:
        cfg.mutes = {**cfg.mutes, **u["mutes"]}
    if "volumes" in u:
        cfg.volumes = {**cfg.volumes, **u["volumes"]}


@dataclass(frozen=True)
class PreviewHit:
    sound: str
    volume: float = DEFAULT_VOLUME
    chord_freqs: tuple | None = None
    kit: str | None = None


def parse_preview(p: dict) -> PreviewHit:
    kind = p.get("kind")
    if isinstance(kind, str):
        kind = SOUND_ALIASES.get(kind, kind)
    if kind not in SOUNDS:
        raise _bad(f"`kind` must be one of {', '.join(SOUNDS)}")
    vol = p.get("volume", p.get("velocity"))
    volume = DEFAULT_VOLUME if vol is None else _velocity(vol, "volume")
    chord = parse_chord(p["chord_freqs"]) if p.get("chord_freqs") is not None else None
    kit = parse_kit(p["kit"]) if p.get("kit") is not None else None
    return PreviewHit(kind, volume, chord, kit)


# ---------------------------------------------------------------- sequencer

class Seq:
    """The running pattern: configuration plus the clock."""

    __slots__ = ("cfg", "pos", "count_in", "clock", "cur_len", "pending", "ramp_count", "serial")

    def __init__(self, cfg: RhythmConfig, rate: int):
        self.cfg = cfg
        #: Step position relative to bar 1, step 0; negative while counting in.
        self.count_in = cfg.count_in_bars * cfg.steps_per_bar()
        self.pos = -self.count_in
        #: Frames into the current step (fractional: no drift).
        self.clock = 0.0
        self.cur_len = 1.0
        #: The current step has not sounded yet.
        self.pending = True
        #: Completed bars since the last ramp move.
        self.ramp_count = 0
        #: Increments on every step (``rhythm_tick`` on step boundaries).
        self.serial = 0
        self.cur_len = self.step_len(rate)

    def spb(self) -> int:
        return self.cfg.steps_per_bar()

    def step_len(self, rate: int) -> float:
        """Frames of the current step: swing lengthens even and shortens odd
        steps of each pair within the bar (an unpaired last step stays plain,
        so the bar length never changes)."""
        base = rate * 60.0 / self.cfg.bpm / max(1, self.cfg.subdivision)
        spb = self.spb()
        idx = self.pos % spb
        s = self.cfg.swing
        if idx % 2 == 1:
            k = 1.0 - s
        elif idx + 1 < spb:
            k = 1.0 + s
        else:
            k = 1.0
        return max(base * k, 1.0)

    def where(self) -> tuple[int, int, int]:
        """(bar, beat, step-in-bar) of the current position, 1-based bar and
        beat; during the count-in counted within the count-in."""
        c = self.pos + self.count_in if self.pos < 0 else self.pos
        spb = self.spb()
        idx = c % spb
        return c // spb + 1, idx // max(1, self.cfg.subdivision) + 1, idx

    def advance(self, rate: int) -> None:
        self.pos += 1
        self.serial += 1
        cfg = self.cfg
        if self.pos > 0 and self.pos % self.spb() == 0 and cfg.ramp_active():
            # A bar is complete: the BPM trainer may move the tempo.
            self.ramp_count += 1
            if self.ramp_count >= cfg.ramp_bars:
                self.ramp_count = 0
                d = cfg.ramp_max_bpm - cfg.bpm
                if abs(d) <= cfg.ramp_step_bpm:
                    bpm = cfg.ramp_max_bpm
                else:
                    bpm = cfg.bpm + math.copysign(cfg.ramp_step_bpm, d)
                cfg.bpm = min(max(bpm, MIN_BPM), MAX_BPM)
        self.cur_len = self.step_len(rate)

    def hits(self) -> list[tuple[str, float]]:
        """The sounds of the current step with the mix applied."""
        cfg = self.cfg
        _, _, idx = self.where()
        sub = max(1, cfg.subdivision)
        on_beat = idx % sub == 0
        if self.pos < 0:
            # Count-in: a click on every beat, the accent on beat 1. Played
            # even when the click channel is muted (only the volume applies).
            g = cfg.volume
            if on_beat and g > 0.0:
                return [("click_accent" if idx == 0 else "click_beat", min(g, 1.0))]
            return []
        if not cfg.steps:
            return []
        st = cfg.steps[self.pos % len(cfg.steps)]
        out = []

        def acc(v: float) -> float:
            return min(v * 1.25, 1.0) if st.accent else v

        def push(s: str, v: float) -> None:
            g = v * cfg.gain(_CHANNEL_OF[s])
            if g > 0.0:
                out.append((s, min(g, 1.0)))

        if st.strum in STRUMS:
            push(STRUMS[st.strum], acc(1.0 if st.accent else 0.8))
        if st.kick > 0.0:
            push("kick", acc(st.kick))
        if st.snare > 0.0:
            push("snare", acc(st.snare))
        if st.hat_open > 0.0:
            push("hat_open", acc(st.hat_open))
        elif st.hat > 0.0:
            push("hat_closed", acc(st.hat))
        if st.click > 0.0:
            # Bar line (or accent) → accent; beats → click (compound x/8: the
            # dotted-quarter pulse, other eighths sub); off-beats → sub.
            bpb = cfg.beats_per_bar
            compound = cfg.beat_unit == 8 and bpb % 3 == 0 and bpb > 3
            beat = idx // sub
            if idx == 0 or st.accent:
                s = "click_accent"
            elif on_beat and (not compound or beat % 3 == 0):
                s = "click_beat"
            else:
                s = "click_sub"
            push(s, acc(st.click))
        return out


# ---------------------------------------------------------------- mixing

class Voice:
    __slots__ = ("pcm", "sound", "pos", "gain", "fade")

    def __init__(self):
        self.pcm: array | None = None
        self.sound: str | None = None
        self.pos = 0
        self.gain = 0.0
        #: Fading out: [frames left, fade length].
        self.fade: list | None = None

    def active(self) -> bool:
        return (self.pcm is not None and self.pos < len(self.pcm)
                and (self.fade is None or self.fade[0] > 0))

    def mix_into(self, out: list, start: int, frames: int) -> None:
        pcm = self.pcm
        pos = self.pos
        k = min(frames, len(pcm) - pos)
        if k <= 0:
            return
        g = self.gain
        if self.fade is None:
            seg = pcm[pos:pos + k]
            out[start:start + k] = map(add, out[start:start + k], map(mul, seg, repeat(g)))
            self.pos = pos + k
            return
        left, total = self.fade
        k = min(k, left)
        for i in range(k):
            out[start + i] += pcm[pos + i] * g * ((left - i) / total)
        self.fade[0] = left - k
        self.pos = pos + k
        if self.fade[0] <= 0:
            self.pos = len(pcm)


def soft_limit(x: float) -> float:
    """Transparent below the knee, then bends smoothly towards ±1; 0.0 for
    a non-finite sample."""
    if not math.isfinite(x):
        return 0.0
    a = abs(x)
    if a <= LIMIT_KNEE:
        return x
    r = 1.0 - LIMIT_KNEE
    return math.copysign(LIMIT_KNEE + r * math.tanh((a - LIMIT_KNEE) / r), x)


def _idle_snapshot() -> dict:
    return {"playing": False, "counting_in": False, "bar": 0, "beat": 0, "step": 0,
            "step_progress": 0.0, "bpm": 0.0, "serial": 0}


#: Number of trigger records kept (for the tests).
TRACE = 256


class RhythmState:
    """The sequencer and the voice pool (rhythm thread only; also usable
    offline: :meth:`render` returns the next frames)."""

    def __init__(self, rate: int = TONE_RATE):
        self.rate = rate
        self.bank: Bank | None = None
        self.voices = [Voice() for _ in range(MAX_VOICES)]
        self.seq: Seq | None = None
        self.snapshot = _idle_snapshot()
        #: Frames rendered since the output opened.
        self.frames = 0
        #: Triggers (frame, sound, gain), the first :data:`TRACE` ones.
        self.trace: list = []

    def fade_frames(self) -> int:
        return max(1, int(max(self.rate, 1) * FADE_S))

    def set_bank(self, bank: Bank) -> None:
        self.bank = bank

    def is_playing(self) -> bool:
        return self.seq is not None

    def is_active(self) -> bool:
        """Anything audible: the sequencer or a ringing (or fading) voice."""
        return self.seq is not None or any(v.active() for v in self.voices)

    def _fade_voices(self) -> None:
        """Fade every sounding voice out over 10 ms (voices already fading
        keep their shorter fade)."""
        n = self.fade_frames()
        for v in self.voices:
            if v.active() and v.fade is None:
                v.fade = [n, n]

    def start(self, cfg: RhythmConfig) -> None:
        """Start (or restart) at bar 1 (after the count-in); the voices of a
        running pattern fade out over 10 ms."""
        self._fade_voices()
        self.seq = Seq(cfg, max(self.rate, 1))
        self._update_snapshot()

    def stop(self) -> bool:
        """Stop at once: no further steps, the ringing voices fade out over
        10 ms. ``True`` if the sequencer ran."""
        if self.seq is None:
            return False
        self.seq = None
        self._fade_voices()
        self._update_snapshot()
        return True

    def clear(self) -> None:
        """Drop the sequencer and silence every voice at once (dead output, shutdown)."""
        self.seq = None
        for v in self.voices:
            v.pcm = None
            v.sound = None
            v.fade = None
            v.pos = 0
        self._update_snapshot()

    def update(self, u: dict) -> bool:
        """Live update without losing the position: the current step keeps
        its progress (fraction) and the bar keeps its place. ``False`` when
        stopped."""
        seq = self.seq
        if seq is None:
            return False
        rate = max(self.rate, 1)
        frac = min(max(seq.clock / seq.cur_len, 0.0), 1.0)
        old_spb = seq.spb()
        c = seq.cfg
        _apply_live(c, u)
        if any(k.startswith("ramp_") for k in u):
            seq.ramp_count = 0
        if "beats_per_bar" in u or "subdivision" in u:
            new_spb = seq.spb()

            def remap(p: int) -> int:
                bar, idx = divmod(p, old_spb)
                return bar * new_spb + min(idx * new_spb // old_spb, new_spb - 1)

            if seq.pos < 0:
                c_in = seq.pos + seq.count_in
                new_count_in = c.count_in_bars * new_spb
                seq.pos = remap(c_in) - new_count_in
                seq.count_in = new_count_in
            else:
                seq.pos = remap(seq.pos)
        if "count_in_bars" in u:
            c.count_in_bars = u["count_in_bars"]  # the next start
        seq.cur_len = seq.step_len(rate)
        seq.clock = frac * seq.cur_len
        self._update_snapshot()
        return True

    def preview(self, sound: str, volume: float, pcm: array | None = None) -> None:
        """A one-shot voice at ``volume``. Never touches the sequencer: a
        preview while a stop fades out only adds its voice."""
        self._trigger(sound, volume, pcm)

    def _trigger(self, sound: str, gain: float, pcm_override: array | None = None) -> None:
        """Start a voice: a strum chokes the ringing strums, a hat the open
        hat (10 ms fades); a full pool steals the voice furthest along."""
        bank = self.bank
        if (bank is None and pcm_override is None) or gain <= 0.0:
            return
        pcm = pcm_override if pcm_override is not None else bank.get(sound)
        n = self.fade_frames()
        is_strum = sound in _STRUM_SOUNDS
        is_hat = sound in ("hat_closed", "hat_open")
        for v in self.voices:
            if v.fade is not None or not v.active():
                continue
            if (is_strum and v.sound in _STRUM_SOUNDS) or (is_hat and v.sound == "hat_open"):
                v.fade = [n, n]
        slot = None
        for v in self.voices:
            if not v.active():
                slot = v
                break
        if slot is None:
            slot = max(self.voices, key=lambda v: v.pos / max(1, len(v.pcm) if v.pcm is not None else 1))
        slot.pcm = pcm
        slot.sound = sound
        slot.pos = 0
        slot.gain = gain
        slot.fade = None
        if len(self.trace) < TRACE:
            self.trace.append((self.frames, sound, gain))

    def render(self, frames: int) -> array:
        """The next ``frames`` mono frames; sequencer steps fire on their exact frame."""
        out = [0.0] * frames
        rate = max(self.rate, 1)
        voices = self.voices
        i = 0
        while i < frames:
            chunk = frames - i
            seq = self.seq
            if seq is not None:
                if seq.pending:
                    seq.pending = False
                    for s, g in seq.hits():
                        self._trigger(s, g)
                left = max(1, int(math.ceil(seq.cur_len - seq.clock)))
                chunk = min(chunk, left)
            for v in voices:
                if v.pcm is not None and v.active():
                    v.mix_into(out, i, chunk)
            if seq is not None:
                seq.clock += chunk
                if seq.clock >= seq.cur_len - 1e-9:
                    seq.clock -= seq.cur_len
                    seq.advance(rate)
                    seq.pending = True
            self.frames += chunk
            i += chunk
        try:
            clean = math.isfinite(math.fsum(out)) and (not out or (max(out) <= LIMIT_KNEE and min(out) >= -LIMIT_KNEE))
        except (OverflowError, ValueError):
            clean = False
        self._update_snapshot()
        return array("f", out if clean else map(soft_limit, out))

    def _update_snapshot(self) -> None:
        seq = self.seq
        if seq is None:
            self.snapshot = {**_idle_snapshot(), "serial": self.snapshot.get("serial", 0)}
            return
        bar, beat, idx = seq.where()
        counting_in = seq.pos < 0
        if counting_in:
            # Bar 0 with the step in the count-in bar.
            bar, step = 0, idx
        else:
            # The step of the whole pattern (0…total_steps - 1, across its bars).
            step = seq.pos % max(1, len(seq.cfg.steps))
        self.snapshot = {
            "playing": True,
            "counting_in": counting_in,
            "bar": bar,
            "beat": beat,
            "step": step,
            "step_progress": min(max(seq.clock / seq.cur_len, 0.0), 1.0),
            "bpm": seq.cfg.bpm,
            "serial": seq.serial,
        }


def _apply_live(c: RhythmConfig, u: dict) -> None:
    """:func:`_apply` for a running pattern; ``count_in_bars`` only applies
    to the next start, ``chord_freqs`` once the new strums are rendered."""
    _apply(c, {k: v for k, v in u.items() if k not in ("count_in_bars", "chord_freqs")})


def tick_json(snap: dict) -> dict:
    """The ``rhythm_tick`` event of a snapshot."""
    return event("rhythm_tick", {
        "playing": bool(snap["playing"]),
        "counting_in": bool(snap["counting_in"]),
        "bar": int(snap["bar"]),
        "beat": int(snap["beat"]),
        "step": int(snap["step"]),
        "step_progress": math.floor(min(max(snap["step_progress"], 0.0), 1.0) * 1000.0 + 0.5) / 1000.0,
        "bpm": math.floor(snap["bpm"] * 10.0 + 0.5) / 10.0,
    })


# ---------------------------------------------------------------- thread

class _LatestOnlyWorker:
    """Runs submitted jobs on at most one background thread; a job submitted while one runs replaces
    any job still waiting, so a burst of live updates renders only the newest (no thread per update)."""

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self._pending = None
        self._busy = False

    def submit(self, job) -> None:
        with self._lock:
            self._pending = job
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=self._run, name=self.name, daemon=True).start()

    def _run(self) -> None:
        while True:
            with self._lock:
                job, self._pending = self._pending, None
                if job is None:
                    self._busy = False
                    return
            try:
                job()
            except Exception as e:  # noqa: BLE001 - a render error never ends the worker loop
                print(f"chords engine: {self.name} failed: {e}", file=sys.stderr)


class RhythmPlayer:
    """The rhythm thread. Messages (:meth:`send`): ``("start", id, RhythmConfig)``,
    ``("update", id, dict)``, ``("stop", id | None, reason)`` (answers
    ``{"stopped": bool}`` when an id is given; a running pattern sends
    ``rhythm_stopped`` with ``reason``), ``("preview", id, PreviewHit)``,
    ``("shutdown", deadline)``."""

    def __init__(self, out: Out, device_factory=None):
        self.out = out
        self.device_factory = device_factory or (lambda: GstToneDevice())
        self.q: queue.Queue = queue.Queue()
        self._closed = False
        #: The thread has ended: :meth:`send` answers by itself (no black hole).
        self._dead = False
        self._lock = threading.Lock()
        self._strum_worker = _LatestOnlyWorker("rhythm-strums")
        self._drum_worker = _LatestOnlyWorker("rhythm-drums")
        self._thread = threading.Thread(target=self._run, name="rhythm", daemon=True)
        self._thread.start()

    def send(self, *msg) -> None:
        with self._lock:
            if not self._dead:
                self.q.put(msg)
                return
        self._reject(msg)

    def is_alive(self) -> bool:
        with self._lock:
            return not self._dead and self._thread.is_alive()

    def shutdown(self, wait: float = 2.0) -> None:
        """Stop the rhythm thread and close the output (idempotent, no events)."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self.q.put(("shutdown",))
        if self._thread is not threading.current_thread():
            self._thread.join(wait)

    # ------------------------------------------------------------ thread
    def _run(self) -> None:
        self.device = None
        self.state = RhythmState()
        self.token = 0
        self._drum_token = 0
        self._idle_since = None
        self._last_tick = None  # (monotonic, serial) of the last tick while playing
        self._history: deque = deque(maxlen=128)  # (frame at chunk end, snapshot)
        failures = 0
        try:
            self.device = self.device_factory()
            while True:
                try:
                    if self._step():
                        break
                    failures = 0
                except Exception as e:  # noqa: BLE001 - one bad step must not end the thread
                    failures += 1
                    print(f"chords engine: rhythm thread failed: {type(e).__name__}: {e}", file=sys.stderr)
                    self._recover()
                    if failures >= MAX_FAILURES:
                        break
                    time.sleep(0.02)
        except Exception as e:  # noqa: BLE001 - never take the engine down
            print(f"chords engine: rhythm thread failed: {type(e).__name__}: {e}", file=sys.stderr)
        finally:
            try:
                # Silence before the output goes away.
                self.state.clear()
                if self.device is not None:
                    try:
                        self.device.close()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                with self._lock:
                    self._dead = True
                self._answer_leftovers()

    def _step(self) -> bool:
        """One turn of the loop; ``True`` on shutdown."""
        busy = self.device.is_open() and (self.state.is_active() or self._last_tick is not None)
        try:
            msg = self.q.get(timeout=CHUNK_S / 2 if busy or self.device.is_open() else 0.1)
        except queue.Empty:
            msg = None
        if msg is not None:
            if msg[0] == "shutdown":
                return True
            self._handle_safe(msg)
        if not self.device.is_open():
            self._idle_since = None
            return False
        if self._handle_stream_error():
            return False
        self._feed()
        self._tick()
        if self.state.is_active():
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = time.monotonic()
        elif time.monotonic() - self._idle_since >= IDLE_CLOSE_S:
            self.device.close()
            self._idle_since = None
        return False

    def _recover(self) -> None:
        was = False
        try:
            was = self.state.is_playing()
            self.state.clear()
        except Exception:  # noqa: BLE001
            self.state = RhythmState()
        self._idle_since = None
        self._last_tick = None
        try:
            if self.device is not None:
                self.device.close()
        except Exception:  # noqa: BLE001
            pass
        if was:
            self.out.send(event("rhythm_stopped", {"reason": "error"}))

    def _handle_safe(self, msg) -> None:
        try:
            self._handle(msg)
        except Exception as e:  # noqa: BLE001 - a failure still answers the request
            print(f"chords engine: rhythm request failed: {type(e).__name__}: {e}", file=sys.stderr)
            self._recover()
            kind, rid = msg[0], (msg[1] if len(msg) > 1 else None)
            if kind == "stop" and rid is not None:
                self.out.reply_ok(rid, {"stopped": False})
            elif kind == "update" and rid is not None:
                self.out.reply_ok(rid, {"updated": False})
            elif kind in ("start", "preview") and rid is not None:
                self.out.reply_err(rid, EngineError(INTERNAL, f"internal error in the rhythm: {e}"))

    def _reject(self, msg) -> None:
        """A request the thread will not handle (shutdown or ended): its one reply."""
        kind = msg[0]
        rid = msg[1] if len(msg) > 1 else None
        if rid is None:
            return
        if kind in ("start", "preview"):
            err = (EngineError(CANCELLED, "the engine is shutting down") if self._closed
                   else EngineError(INTERNAL, "the rhythm thread has ended"))
            self.out.reply_err(rid, err)
        elif kind == "stop":
            self.out.reply_ok(rid, {"stopped": False})
        elif kind == "update":
            self.out.reply_ok(rid, {"updated": False})

    def _answer_leftovers(self) -> None:
        while True:
            try:
                m = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                if m[0] not in ("shutdown", "strums_done", "drums_done"):
                    self._reject(m)
            except Exception:  # noqa: BLE001 - the output itself is gone
                pass

    # ------------------------------------------------------------ output
    def _feed(self) -> None:
        chunk = max(1, int(self.state.rate * CHUNK_S))
        free = self.device.free_frames()
        while free >= chunk:
            self.device.write(self.state.render(chunk))
            self._history.append((self.state.frames, self.state.snapshot))
            free -= chunk
        self._queued = max(0, int(self.state.rate * AHEAD_S) - free)

    def _heard_snapshot(self) -> dict:
        """The snapshot of the frame being heard now (the output runs ~60 ms
        behind the rendering)."""
        h = self._history
        if not h:
            return self.state.snapshot
        heard = self.state.frames - getattr(self, "_queued", 0)
        while len(h) > 1 and h[0][0] < heard:
            h.popleft()
        return h[0][1]

    def _tick(self) -> None:
        """``rhythm_tick`` on every new step and at least every 25 ms while playing."""
        if not self.state.is_playing():
            self._last_tick = None
            return
        snap = self._heard_snapshot()
        if not snap["playing"]:
            return
        now = time.monotonic()
        last = self._last_tick
        if last is None or last[1] != snap["serial"] or now - last[0] >= TICK_EVERY_S:
            self.out.send(tick_json(snap))
            self._last_tick = (now, snap["serial"])

    def _take_stream_error(self) -> bool | None:
        """A pending output error: drop everything and close the dead output.
        ``None`` without an error, else whether the sequencer was playing."""
        err = self.device.poll_error()
        if err is None:
            return None
        print(f"chords engine: rhythm output failed: {err}", file=sys.stderr)
        was = self.state.is_playing()
        self.state.clear()
        self.device.close()
        return was

    def _handle_stream_error(self) -> bool:
        """:meth:`_take_stream_error` that also tells the app (``rhythm_stopped``
        ``audio_error`` when the sequencer was playing). ``True`` on an error."""
        if not self.device.is_open():
            return False
        was = self._take_stream_error()
        if was is None:
            return False
        self._last_tick = None
        self._idle_since = None
        self._history.clear()
        if was:
            self.out.send(event("rhythm_stopped", {"reason": "audio_error"}))
        return True

    def _ensure_ready(self, chord, open_: bool, kit: str | None = None) -> bool:
        """Open the output if needed (only with ``open_``) and make sure the
        bank matches its rate, ``chord`` and ``kit`` (rendered here, synchronously).
        ``False``: closed and not reopened. Raises :class:`EngineError`."""
        # An error reported before this request belongs to the old stream.
        self._handle_stream_error()
        if not self.device.is_open():
            if not open_:
                return False
            self.device.poll_error()  # leftovers of an earlier failed open
            try:
                rate = self.device.open()
            except EngineError:
                raise
            except Exception as e:  # noqa: BLE001
                raise EngineError(NO_AUDIO_DEVICE, f"cannot start the rhythm: {e}") from None
            if not (8000 <= rate <= 384_000):
                self.device.close()
                raise EngineError(NO_AUDIO_DEVICE, f"output rate {rate} Hz is not supported")
            self.state.rate = rate
            self.state.frames = 0
            self._history.clear()
        rate = self.state.rate
        bank = self.state.bank
        want_chord = tuple(chord) if chord else (bank.chord if bank is not None else DEFAULT_CHORD)
        want_kit = kit if kit is not None else (bank.kit if bank is not None else DEFAULT_KIT)
        if bank is None or bank.rate != rate:
            self.state.set_bank(Bank.new(rate, want_chord, want_kit))
        else:
            if bank.kit != want_kit:
                bank = bank.with_drums(want_kit, drum_sounds(rate, want_kit))
                self.state.set_bank(bank)
            if bank.chord != want_chord:
                bank = bank.with_strums(want_chord, strum_sounds(want_chord, rate))
                self.state.set_bank(bank)
        return True

    # ------------------------------------------------------------ requests
    def _handle(self, msg) -> None:
        kind = msg[0]
        if kind == "start":
            _, rid, cfg = msg
            self._start(rid, cfg)
        elif kind == "update":
            _, rid, u = msg
            self.out.reply_ok(rid, {"updated": self._update(u)})
        elif kind == "stop":
            rid = msg[1]
            reason = msg[2] if len(msg) > 2 else "stopped"
            stopped = self.state.stop()
            self.token += 1  # a strum render still running for the stopped pattern is stale now
            self._drum_token = getattr(self, "_drum_token", 0) + 1
            self._last_tick = None
            self._history.clear()
            if rid is not None:
                self.out.reply_ok(rid, {"stopped": stopped})
            if stopped:
                self.out.send(event("rhythm_stopped", {"reason": reason}))
        elif kind == "preview":
            _, rid, p = msg
            chord = p.chord_freqs
            kit = p.kit
            bank = self.state.bank
            pcm_override = None
            if self.state.is_playing() and bank is not None:
                if chord is not None and bank.chord != tuple(chord):
                    # never a synchronous strum synthesis on this (audio-feeding) thread while a
                    # pattern plays, nor a swap of its bank: the preview uses the playing strums
                    chord = None
                if kit is not None and bank.kit != kit:
                    # never block the audio-feeding thread or swap the playing pattern's bank:
                    # use the cached kit sound for this one-shot if already cached, else play from
                    # the active bank.
                    cached = _cached_drum_sounds(self.state.rate, kit)
                    if cached is not None:
                        pcm_override = cached.get(p.sound)
                    kit = None
            try:
                before = self.state.bank
                self._ensure_ready(chord, True, kit)
                if self.state.bank is not before:
                    self.token += 1  # the bank switched: an older async render is stale
                    self._drum_token = getattr(self, "_drum_token", 0) + 1
            except EngineError as e:
                self.out.reply_err(rid, e)
                return
            self.state.preview(p.sound, p.volume, pcm_override)
            self.out.reply_ok(rid, {"played": True})
        elif kind == "strums_done":
            _, token, rate, chord, strums = msg
            bank = self.state.bank
            if token == self.token and bank is not None and bank.rate == rate:
                self.state.set_bank(bank.with_strums(chord, strums))
        elif kind == "drums_done":
            _, drum_token, rate, kit, drums = msg
            bank = self.state.bank
            if drum_token == getattr(self, "_drum_token", 0) and bank is not None and bank.rate == rate:
                self.state.set_bank(bank.with_drums(kit, drums))

    def _start(self, rid, cfg: RhythmConfig) -> None:
        if self.state.is_playing() and self.device.is_open():
            # The old pattern fades out (and is heard) before a strum render.
            self.state.stop()
            self._feed()
        try:
            self._ensure_ready(cfg.chord_freqs, True, cfg.kit)
        except EngineError as e:
            self.out.reply_err(rid, e)
            return
        self.token += 1  # a strum render for the old pattern is stale now
        self._drum_token = getattr(self, "_drum_token", 0) + 1
        self.state.start(replace(cfg, steps=list(cfg.steps)))
        self._last_tick = None
        self._history.clear()
        self._idle_since = None
        self.out.reply_ok(rid, cfg.reply())

    def _update(self, u: dict) -> bool:
        # A dead output first: the app hears `rhythm_stopped`; never reopened here.
        if self._handle_stream_error() or not self.state.is_playing() or not self.device.is_open():
            return False
        updated = self.state.update(u)
        chord = u.get("chord_freqs")
        kit = u.get("kit")
        bank = self.state.bank
        if updated and chord is not None and bank is not None and bank.chord != tuple(chord):
            # New strums are rendered off the thread; the old ones play meanwhile.
            self.token += 1
            token, rate, q = self.token, self.state.rate, self.q
            self.state.seq.cfg.chord_freqs = tuple(chord)

            def render():
                try:
                    strums = strum_sounds(chord, rate)
                except Exception as e:  # noqa: BLE001
                    print(f"chords engine: strum synthesis failed: {e}", file=sys.stderr)
                    return
                q.put(("strums_done", token, rate, tuple(chord), strums))

            self._strum_worker.submit(render)
        if updated and kit is not None and bank is not None:
            self._drum_token = getattr(self, "_drum_token", 0) + 1
            if bank.kit != kit:
                rate = self.state.rate
                cached = _cached_drum_sounds(rate, kit)
                if cached is not None:
                    self.state.set_bank(bank.with_drums(kit, cached))
                else:
                    drum_token, q = self._drum_token, self.q

                    def render_drums():
                        try:
                            drums = drum_sounds(rate, kit)
                        except Exception as e:  # noqa: BLE001
                            print(f"chords engine: drum kit synthesis failed: {e}", file=sys.stderr)
                            return
                        q.put(("drums_done", drum_token, rate, kit, drums))

                    self._drum_worker.submit(render_drums)
        return updated
