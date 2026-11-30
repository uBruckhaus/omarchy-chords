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
#: YIN absolute threshold: the first CMND dip below it is the period.
YIN_THRESHOLD = 0.15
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
    """YIN pitch detector over a rolling mono window."""

    def __init__(self, rate: int, a4_hz: float = DEFAULT_A4_HZ):
        rate = max(int(rate), 4000)
        self.rate = rate
        self.a4_hz = _clamp(float(a4_hz), MIN_A4_HZ, MAX_A4_HZ)
        window = max(int(math.floor(rate * WINDOW_SECONDS + 0.5)), 64)
        self.window = window
        self.tau_max = min(math.ceil(rate / MIN_HZ), window // 2)
        self.tau_min = max(math.floor(rate / MAX_HZ), 2)
        self.w = window - self.tau_max  # integration window
        fft_len = 1 << (window - 1).bit_length()
        self.fft_len = fft_len
        self._fft = ComplexFft(fft_len)
        self._pad = [0.0] * (fft_len - window)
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
        found = self.yin(x)
        if found is None:
            return Reading.unpitched(0.0, rms)
        tau, cmnd_min = found
        clarity = _clamp(1.0 - cmnd_min, 0.0, 1.0)
        hz = self.rate / tau
        if clarity < MIN_CLARITY or not (MIN_HZ * 0.97 <= hz <= MAX_HZ * 1.03):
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

    def yin(self, x: list):
        """YIN on the mean-free window ``x``: the period in samples
        (sub-sample) and its CMND value, or ``None``."""
        tau_max, tau_min, w = self.tau_max, self.tau_min, self.w
        r = self.correlation(x)
        prefix = list(accumulate(map(mul, x, x), initial=0.0))
        e0 = prefix[w]
        # d(τ) = e0 + e_τ − 2·r(τ), energies of the shifted windows from prefix sums.
        diff = [0.0] + [max(0.0, e0 + prefix[t + w] - prefix[t] - 2.0 * r[t]) for t in range(1, tau_max + 1)]
        # Cumulative mean normalized difference.
        running = list(accumulate(diff))
        cmnd = [1.0] + [diff[t] * t / running[t] if running[t] > 0.0 else 1.0 for t in range(1, tau_max + 1)]
        # Absolute threshold: the first dip below it, then down to its minimum.
        best = None
        t = tau_min
        while t < tau_max:
            if cmnd[t] < YIN_THRESHOLD:
                while t + 1 < tau_max and cmnd[t + 1] < cmnd[t]:
                    t += 1
                best = t
                break
            t += 1
        if best is None:  # the global minimum; the clarity gate decides
            if tau_min >= tau_max:
                return None
            best = min(range(tau_min, tau_max), key=cmnd.__getitem__)
        refined = float(best)
        if 1 < best < tau_max:
            refined += parabolic_offset(diff[best - 1], diff[best], diff[best + 1])
        return refined, cmnd[best]


class TunerMeter:
    """Feeds a detector with interleaved blocks; a reading every ~45 ms of audio."""

    def __init__(self, fmt: Format, a4_hz: float = DEFAULT_A4_HZ):
        self.detector = PitchDetector(fmt.rate, a4_hz)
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
                sink: TunerSink):
    """Run one tuner session until a message arrives on ``ctl`` or the source
    ends (blocking; call on its own thread). ``blocks`` is the queue the
    already started ``backend`` writes to. The backend is always stopped.

    Returns the ``ctl`` message that stopped the session, or ``None`` when it
    ended by itself (then ``sink.stopped`` has been called)."""
    try:
        meter = TunerMeter(fmt, a4_hz)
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
