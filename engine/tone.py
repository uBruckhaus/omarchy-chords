"""Reference tones for the tuner: a synthesized guitar, violin or bass note
played on the default output, independent of the loaded track (port of
``tone.rs``).

- :func:`synthesize`: pure synthesis into ``array('f')`` (Karplus–Strong
  plucked strings for guitar and bass, an additive bowed string for violin);
- :class:`ToneState`: the voices that are mixed into the output (a replaced or
  stopped tone fades out in 10 ms: no click, no lasting overlap);
- :class:`TonePlayer`: the tone thread that owns the output
  (:class:`GstToneDevice` = ``appsrc ! audioconvert ! audioresample ! sink``
  for real, the sink being ``autoaudiosink`` unless ``CHORDS_ENGINE_AUDIO_SINK``
  names another, e.g. a silent ``fakesink`` in tests), answers ``play_tone`` /
  ``stop_tone`` and closes the output again after a second without sound.

The output is fed in 10 ms chunks and kept ~60 ms ahead, so a stop or a
replacement is heard almost at once. A note is synthesized on a helper thread
(pure Python takes ~0.1 s for a guitar note); the tone thread keeps feeding the
output meanwhile and applies later requests strictly in order.
"""

from __future__ import annotations

import math
import os
import queue
import sys
import threading
import time
from array import array
from dataclasses import dataclass
from itertools import accumulate, repeat
from operator import add, mul

from .protocol import CANCELLED, INTERNAL, NO_AUDIO_DEVICE, EngineError, Out

MIN_HZ = 25.0
MAX_HZ = 2000.0
DEFAULT_DURATION = 2.2
MIN_DURATION = 0.2
MAX_DURATION = 5.0
#: Peak level of a reference tone (−6 dBFS).
TONE_PEAK = 0.5
#: Fade-out of a replaced or stopped tone.
SWAP_FADE_S = 0.010
#: End fade of the guitar and bass tones.
END_FADE_S = 0.030
#: The output closes after this long without sound.
IDLE_CLOSE_S = 1.0
#: Unexpected failures in a row after which the tone thread gives up (the
#: engine starts a new one with the next ``play_tone``).
MAX_FAILURES = 20
#: Output rate of the tone pipeline (``audioresample`` adapts it to the device).
TONE_RATE = 48000
#: Chunk the output is fed with, and how far ahead of playback it is kept.
CHUNK_S = 0.010
AHEAD_S = 0.060
SINK_ENV = "CHORDS_ENGINE_AUDIO_SINK"
INSTRUMENTS = ("guitar", "violin", "bass", "ukulele")

_TWO_PI = 2.0 * math.pi


# ---------------------------------------------------------------- synthesis

def _lcg(seed: int) -> tuple[int, float]:
    """Deterministic noise in −1…1 (the u32 LCG of ``tone.rs``)."""
    seed = (seed * 1_664_525 + 1_013_904_223) & 0xFFFF_FFFF
    return seed, (seed >> 8) / float(1 << 24) * 2.0 - 1.0


def karplus_strong(hz: float, secs: float, rate: int, brightness: float, t60: float, mellow: bool,
                   seed: int) -> array:
    """Karplus–Strong plucked string, tuned exactly by a first-order allpass
    fractional delay. ``brightness`` (0…1) shapes the pluck (1 = raw noise
    mixed in, 0 = a smooth triangle pluck), ``t60`` is the decay time in
    seconds, ``mellow`` uses a stronger (3-tap) loop low-pass for bass. The
    excitation noise is low-passed relative to the note (~12–24 harmonics), so
    low notes get a darker pluck: their high partials, which ring long on low
    strings, stay weak. Not normalized; the peak is near 0.5."""
    rate_f = float(rate)
    length = max(0, int(math.floor(secs * rate_f + 0.5)))
    hz = _clamp(hz, 1.0, rate_f / 8.0)
    # Loop delay = N (delay line) + loop filter delay + allpass delay Δ.
    period = rate_f / hz
    filter_delay = 1.0 if mellow else 0.5
    n = max(int(math.floor(period - filter_delay - 0.1)), 2)
    frac = period - filter_delay - n
    c = (1.0 - frac) / (1.0 + frac)
    # Per-period gain for a −60 dB decay in t60 seconds.
    g = 0.001 ** (1.0 / (hz * max(t60, 0.05)))
    # Excitation: a triangle pluck at 1/5 of the string plus low-passed noise.
    brightness = _clamp(brightness, 0.0, 1.0)
    cutoff = min(hz * 12.0 * (1.0 + brightness), 0.25 * rate_f)
    a = 1.0 - math.exp(-_TWO_PI * cutoff / rate_f)
    seed = (seed | 1) & 0xFFFF_FFFF
    lp1 = lp2 = 0.0
    line = []
    for i in range(n):
        x = i / n
        tri = x / 0.2 if x < 0.2 else (1.0 - x) / 0.8
        seed, r = _lcg(seed)
        lp1 += a * (r - lp1)
        lp2 += a * (lp1 - lp2)
        line.append(tri + brightness * lp2)
    mean = math.fsum(line) / n
    peak = max(1e-9, max(abs(v - mean) for v in line))
    k = 0.5 / peak
    line = [(v - mean) * k for v in line]
    out = array("f")
    y1 = y2 = 0.0
    ap_in1 = ap_out1 = 0.0
    done = 0
    # The output is the delay line read in order: one period at a time.
    while done < length:
        take = min(n, length - done)
        out.extend(line[:take] if take < n else line)
        done += take
        if done >= length:
            break
        new = []
        append = new.append
        if mellow:
            for y in line:
                filtered = 0.25 * y + 0.5 * y1 + 0.25 * y2
                y2 = y1
                y1 = y
                ap = c * filtered + ap_in1 - c * ap_out1
                ap_in1 = filtered
                ap_out1 = ap
                append(g * ap)
        else:
            for y in line:
                filtered = 0.5 * (y + y1)
                y1 = y
                ap = c * filtered + ap_in1 - c * ap_out1
                ap_in1 = filtered
                ap_out1 = ap
                append(g * ap)
        line = new
    return out


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def _ramp(i: int, n: int) -> float:
    """Raised-cosine ramp 0→1 over ``n`` samples."""
    if n == 0 or i >= n:
        return 1.0
    return 0.5 - 0.5 * math.cos(math.pi * i / n)


def envelope(x: array, attack: int, release: int) -> None:
    """Fade in over ``attack`` and out over ``release`` samples (raised cosine), in place."""
    length = len(x)
    release = min(release, length // 2)
    attack = min(attack, length // 2)
    for i in range(attack):
        x[i] *= _ramp(i, attack)
    for i in range(length - release, length):
        x[i] *= _ramp(length - 1 - i, release)


def normalize(x: array, peak: float) -> None:
    if not x:
        return
    m = max(max(x), -min(x))
    if m > 1e-9:
        k = peak / m
        x[:] = array("f", map(mul, x, repeat(k)))


VIOLIN_WEIGHTS = (1.0, 0.55, 0.42, 0.28, 0.22, 0.16, 0.12, 0.09)


def violin(hz: float, secs: float, rate: int) -> array:
    """Violin: 8 bowed-string harmonics (sawtooth-like weights with a gentle
    body shaping, only those below 0.45·rate), 120 ms bow swell, ±4 cent
    vibrato at 5.5 Hz fading in after 250 ms, 120 ms release."""
    rate_f = float(rate)
    length = int(math.floor(secs * rate_f + 0.5))
    nyquist = 0.45 * rate_f
    vib_start, vib_ramp = 0.25, 0.3
    sin, pw = math.sin, math.pow
    inc = []
    for i in range(length):
        t = i / rate_f
        if t <= vib_start:
            inc.append(hz / rate_f)
        else:
            depth = min((t - vib_start) / vib_ramp, 1.0) * 4.0
            cents = depth * sin(_TWO_PI * 5.5 * (t - vib_start))
            inc.append(hz * pw(2.0, cents / 1200.0) / rate_f)
    # Phase (in cycles) at sample i is the sum of the increments before it.
    phase = list(accumulate(inc[:-1], initial=0.0)) if length else []
    s = [0.0] * length
    for k, w in enumerate(VIOLIN_WEIGHTS):
        h = k + 1
        if h * hz < nyquist:
            s = list(map(add, s, map(mul, map(sin, map(mul, phase, repeat(_TWO_PI * h))), repeat(w))))
    out = array("f", s)
    env = int(0.120 * rate_f)
    envelope(out, env, env)
    return out


def bass(hz: float, secs: float, rate: int) -> array:
    """Bass: a mellow plucked string with its fundamental and 2nd harmonic
    reinforced (each only below 0.45·rate: no aliasing on low-rate outputs)."""
    rate_f = float(rate)
    nyquist = 0.45 * rate_f
    x = karplus_strong(hz, secs, rate, 0.3, 5.0, True, 0x0BAD_5EED)
    normalize(x, 1.0)
    w1 = 0.6 if hz < nyquist else 0.0
    w2 = 0.2 if 2.0 * hz < nyquist else 0.0
    if w1 or w2:
        sin, exp = math.sin, math.exp
        w = _TWO_PI * hz
        body = [exp(-(i / rate_f) / 2.2) * (w1 * sin(w * i / rate_f) + w2 * sin(2.0 * w * i / rate_f))
                for i in range(len(x))]
        x = array("f", map(add, x, body))
    envelope(x, int(0.008 * rate_f), int(END_FADE_S * rate_f))
    return x


def guitar(hz: float, secs: float, rate: int) -> array:
    x = karplus_strong(hz, secs, rate, 0.6, 3.5, False, 0x5EED_1234)
    envelope(x, int(0.005 * rate), int(END_FADE_S * rate))
    return x


def ukulele(hz: float, secs: float, rate: int) -> array:
    """Ukulele: a bright, quick-decaying nylon plucked string."""
    x = karplus_strong(hz, secs, rate, 0.72, 2.2, False, 0x5EED_4C4E)
    envelope(x, int(0.004 * rate), int(END_FADE_S * rate))
    return x


def synthesize(instrument: str, hz: float, secs: float, rate: int = TONE_RATE) -> array:
    """One reference note, mono at ``rate``, peak :data:`TONE_PEAK`, exactly
    ``round(secs · rate)`` samples long."""
    if instrument == "violin":
        x = violin(hz, secs, rate)
    elif instrument == "bass":
        x = bass(hz, secs, rate)
    elif instrument == "guitar":
        x = guitar(hz, secs, rate)
    elif instrument == "ukulele":
        x = ukulele(hz, secs, rate)
    else:
        raise ValueError(f"unknown instrument {instrument!r}")
    normalize(x, TONE_PEAK)
    return x


# ---------------------------------------------------------------- mixing

class Voice:
    __slots__ = ("pcm", "pos", "fade")

    def __init__(self, pcm: array):
        self.pcm = pcm
        self.pos = 0
        #: Fading out: [frames left, fade length].
        self.fade: list | None = None

    def done(self) -> bool:
        return self.pos >= len(self.pcm) or (self.fade is not None and self.fade[0] <= 0)

    def mix_into(self, out: list) -> None:
        frames = len(out)
        if self.fade is None:
            seg = self.pcm[self.pos:self.pos + frames]
            self.pos += len(seg)
            out[:len(seg)] = map(add, out[:len(seg)], seg)
            return
        left, total = self.fade
        k = min(frames, left, len(self.pcm) - self.pos)
        pcm, pos = self.pcm, self.pos
        for i in range(k):
            out[i] += pcm[pos + i] * ((left - i) / total)
        self.pos += k
        self.fade[0] = left - k


class ToneState:
    """The voices that are mixed into the output (tone thread only)."""

    def __init__(self, rate: int = TONE_RATE):
        self.rate = rate
        self.voice: Voice | None = None
        self.fading: list[Voice] = []

    def fade_frames(self) -> int:
        return max(1, int(max(self.rate, 1) * SWAP_FADE_S))

    def _fade_out(self, v: Voice) -> None:
        if v.done():
            return
        n = self.fade_frames()
        v.fade = [n, n]
        self.fading.append(v)
        if len(self.fading) > 4:  # bounded even under a flood of play_tone calls
            self.fading.pop(0)

    def start(self, pcm: array) -> None:
        """Start a tone; the one playing fades out over 10 ms."""
        if self.voice is not None:
            self._fade_out(self.voice)
        self.voice = Voice(pcm)

    def stop(self) -> bool:
        """Stop the tone (10 ms fade); ``True`` if one was playing."""
        v, self.voice = self.voice, None
        if v is not None and not v.done():
            self._fade_out(v)
            return True
        return False

    def clear(self) -> None:
        self.voice = None
        self.fading.clear()

    def is_playing(self) -> bool:
        return self.voice is not None and not self.voice.done()

    def is_active(self) -> bool:
        """Anything still audible (a tone or a fade)."""
        return self.is_playing() or bool(self.fading)

    def render(self, frames: int) -> array:
        """The next ``frames`` mono frames, clamped to −1…1."""
        out = [0.0] * frames
        if self.voice is not None:
            self.voice.mix_into(out)
            if self.voice.done():
                self.voice = None
        for v in self.fading:
            v.mix_into(out)
        self.fading = [v for v in self.fading if not v.done()]
        if out and (max(out) > 1.0 or min(out) < -1.0):
            out = [_clamp(v, -1.0, 1.0) for v in out]
        return array("f", out)


# ---------------------------------------------------------------- output

class ToneDevice:
    """Where tones are played. Created and used on the tone thread only."""

    def open(self) -> int:  # pragma: no cover - interface
        """Open the output; returns its sample rate. Raises :class:`EngineError`."""
        raise NotImplementedError

    def is_open(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def free_frames(self) -> int:  # pragma: no cover - interface
        """How many frames can be written now without running ahead of playback."""
        raise NotImplementedError

    def write(self, pcm: array) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def poll_error(self) -> str | None:
        return None

    def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class GstToneDevice(ToneDevice):
    """``appsrc ! audioconvert ! audioresample ! <sink>`` with the sink from
    ``CHORDS_ENGINE_AUDIO_SINK`` (default ``autoaudiosink``)."""

    def __init__(self, sink_factory: str | None = None, rate: int = TONE_RATE):
        self.sink_factory = sink_factory or os.environ.get(SINK_ENV) or "autoaudiosink"
        self.rate = rate
        self.pipe = None
        self.src = None
        self.frames = 0

    def open(self) -> int:
        from .decode import gst
        try:
            Gst = gst()
        except EngineError as e:
            raise EngineError(NO_AUDIO_DEVICE, e.message) from None
        pipe = Gst.Pipeline.new("chords-tone")
        src = Gst.ElementFactory.make("appsrc", "tone-src")
        conv = Gst.ElementFactory.make("audioconvert")
        rs = Gst.ElementFactory.make("audioresample")
        sink = Gst.ElementFactory.make(self.sink_factory, "tone-out")
        if None in (src, conv, rs):
            raise EngineError(NO_AUDIO_DEVICE, "GStreamer appsrc/audioconvert/audioresample is missing")
        if sink is None:
            raise EngineError(NO_AUDIO_DEVICE, f"audio output `{self.sink_factory}` is missing")
        src.set_property("caps", Gst.Caps.from_string(
            f"audio/x-raw,format=F32LE,layout=interleaved,rate={self.rate},channels=1"))
        src.set_property("format", Gst.Format.TIME)
        src.set_property("is-live", False)
        src.set_property("block", False)
        if self.sink_factory == "fakesink":
            sink.set_property("sync", True)  # paced like a real device, silent
        # A short device buffer: a stop is heard at once.
        pipe.connect("deep-element-added", _small_device_buffer)
        for e in (src, conv, rs, sink):
            pipe.add(e)
        if not (src.link(conv) and conv.link(rs) and rs.link(sink)):
            raise EngineError(NO_AUDIO_DEVICE, "the tone output could not be linked")
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            msg = _bus_error(Gst, pipe) or "no audio output device"
            pipe.set_state(Gst.State.NULL)
            raise EngineError(NO_AUDIO_DEVICE, f"cannot start the tone: {msg}")
        self.pipe, self.src, self.frames = pipe, src, 0
        return self.rate

    def is_open(self) -> bool:
        return self.pipe is not None

    def free_frames(self) -> int:
        if self.src is None:
            return 0
        queued = self.src.get_property("current-level-bytes") // 4
        return max(0, int(self.rate * AHEAD_S) - queued)

    def write(self, pcm: array) -> None:
        from .decode import gst
        Gst = gst()
        if self.src is None or not pcm:
            return
        data = pcm.tobytes() if sys.byteorder == "little" else _le_bytes(pcm)
        buf = Gst.Buffer.new_wrapped(data)
        buf.pts = self.frames * Gst.SECOND // self.rate
        buf.duration = len(pcm) * Gst.SECOND // self.rate
        self.frames += len(pcm)
        self.src.emit("push-buffer", buf)

    def poll_error(self) -> str | None:
        if self.pipe is None:
            return None
        from .decode import gst
        return _bus_error(gst(), self.pipe)

    def close(self) -> None:
        pipe, self.pipe, self.src = self.pipe, None, None
        if pipe is not None:
            from .decode import gst
            try:
                pipe.set_state(gst().State.NULL)
            except Exception:  # noqa: BLE001
                pass


def _le_bytes(pcm: array) -> bytes:
    a = array("f", pcm)
    a.byteswap()
    return a.tobytes()


def _small_device_buffer(_bin, _sub, element) -> None:
    try:
        if element.find_property("buffer-time") is not None and element.find_property("latency-time") is not None:
            element.set_property("buffer-time", 60_000)   # µs
            element.set_property("latency-time", 10_000)
    except Exception:  # noqa: BLE001 - only a tuning hint
        pass


def _bus_error(Gst, pipe) -> str | None:
    msg = pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
    if msg is None:
        return None
    err, _ = msg.parse_error()
    return err.message if err is not None else "audio output error"


# ---------------------------------------------------------------- thread

@dataclass(frozen=True)
class ToneRequest:
    """A validated ``play_tone`` request."""

    hz: float
    instrument: str = "guitar"
    duration: float = DEFAULT_DURATION

    def reply(self) -> dict:
        return {"hz": self.hz, "instrument": self.instrument, "duration": self.duration}


class TonePlayer:
    """The tone thread. Messages (:meth:`send`): ``("play", id, ToneRequest)``,
    ``("stop", id | None)`` (answers ``{"stopped": bool}`` when an id is given),
    ``("shutdown",)``."""

    def __init__(self, out: Out, device_factory=None):
        self.out = out
        self.device_factory = device_factory or (lambda: GstToneDevice())
        self.q: queue.Queue = queue.Queue()
        self._closed = False
        #: The thread has ended: :meth:`send` answers by itself (no black hole).
        self._dead = False
        self._shutting_down = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="tone", daemon=True)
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
        """Stop the tone thread and close the output (idempotent). A note being
        synthesized may finish within ``wait``; the output is closed before
        this returns (unless the thread is stuck in the device itself)."""
        with self._lock:
            if not self._closed:
                self._closed = True
                # Leave a margin so the thread closes the device inside `wait`.
                grace = max(0.0, wait - min(0.5, wait * 0.25))
                self.q.put(("shutdown", time.monotonic() + grace))
        if self._thread is not threading.current_thread():
            self._thread.join(wait)

    # ------------------------------------------------------------ thread
    def _run(self) -> None:
        self.device = None
        self.state = ToneState()
        self.pending = None   # (token, rid, req) while a note is being synthesized
        self.backlog: list = []
        self.token = 0
        self._idle_since = None
        self._answering = None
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
                    print(f"chords engine: tone thread failed: {type(e).__name__}: {e}", file=sys.stderr)
                    self._recover()
                    if failures >= MAX_FAILURES:
                        break  # dead for good: the engine starts a new tone thread
                    time.sleep(0.02)
        except Exception as e:  # noqa: BLE001 - never take the engine down
            print(f"chords engine: tone thread failed: {type(e).__name__}: {e}", file=sys.stderr)
        finally:
            try:
                if self.device is not None:
                    try:
                        self.device.close()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                with self._lock:
                    self._dead = True  # from now on send() answers by itself
                self._answer_leftovers()

    def _step(self) -> bool:
        """One turn of the loop; ``True`` on shutdown."""
        is_open = self.device.is_open()
        try:
            msg = self.q.get(timeout=CHUNK_S / 2 if is_open else 0.1)
        except queue.Empty:
            msg = None
        if msg is not None:
            if msg[0] == "shutdown":
                self._shutting_down = True
                self._finish_pending(msg[1] if len(msg) > 1 else time.monotonic() + 1.0)
                return True
            self._handle_safe(msg)
        if not self.device.is_open():
            self._idle_since = None
            return False
        if self._take_error():
            self._idle_since = None
            return False
        self._feed()
        if self.state.is_active() or self.pending is not None:
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = time.monotonic()
        elif time.monotonic() - self._idle_since >= IDLE_CLOSE_S:
            self.device.close()
            self._idle_since = None
        return False

    def _recover(self) -> None:
        """After an unexpected failure: silence and close the output (reopened
        on the next play)."""
        self._idle_since = None
        try:
            self.state.clear()
        except Exception:  # noqa: BLE001
            self.state = ToneState()
        try:
            if self.device is not None:
                self.device.close()
        except Exception:  # noqa: BLE001
            pass

    def _handle_safe(self, msg) -> None:
        """:meth:`_handle`, but a failure still answers the request."""
        try:
            self._handle(msg)
        except Exception as e:  # noqa: BLE001
            print(f"chords engine: tone request failed: {type(e).__name__}: {e}", file=sys.stderr)
            kind = msg[0]
            rid = None
            if kind == "play":
                rid = msg[1]
                if self.pending is not None and self.pending[1] is rid:
                    self.pending = None  # its synthesis never started
            elif kind == "synth_done":
                rid = self._answering
            self._answering = None
            self._recover()
            if kind == "stop" and msg[1] is not None:
                self.out.reply_ok(msg[1], {"stopped": False})
            elif rid is not None:
                self.out.reply_err(rid, EngineError(INTERNAL, f"cannot play the tone: {e}"))

    def _reject(self, msg) -> None:
        """A request the thread will not handle (shutdown or ended): its one reply."""
        if msg[0] == "play":
            err = (EngineError(CANCELLED, "the engine is shutting down") if self._closed
                   else EngineError(INTERNAL, "the tone thread has ended"))
            self.out.reply_err(msg[1], err)
        elif msg[0] == "stop" and msg[1] is not None:
            self.out.reply_ok(msg[1], {"stopped": False})

    def _finish_pending(self, deadline: float) -> None:
        """Shutdown: let a note being synthesized finish (until ``deadline``),
        so the requests sent before the shutdown are answered in order. The
        backlog starts nothing new: it is cancelled by :meth:`_answer_leftovers`."""
        while self.pending is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            try:
                m = self.q.get(timeout=left)
            except queue.Empty:
                return
            if m[0] == "synth_done":
                self._handle_safe(m)
            elif m[0] != "shutdown":
                self.backlog.append(m)

    def _feed(self) -> None:
        chunk = max(1, int(self.state.rate * CHUNK_S))
        free = self.device.free_frames()
        while free >= chunk:
            self.device.write(self.state.render(chunk))
            free -= chunk

    def _take_error(self) -> bool:
        """A failed output: drop the voices and close it (reopened on the next play)."""
        err = self.device.poll_error()
        if err is None:
            return False
        print(f"chords engine: tone output failed: {err}", file=sys.stderr)
        self.state.clear()
        self.device.close()
        return True

    def _handle(self, msg) -> None:
        kind = msg[0]
        if kind == "synth_done":
            _, token, result = msg
            if self.pending is None or self.pending[0] != token:
                return
            _, rid, req = self.pending
            self.pending = None
            self._answering = rid  # answered by _handle_safe if this fails
            # A stream error during the synthesis: report it now, not after an ok.
            if self.device.is_open():
                self._take_error()
            if isinstance(result, BaseException):
                self.out.reply_err(rid, EngineError(INTERNAL, f"tone synthesis failed: {result}"))
            elif not self.device.is_open():
                self.out.reply_err(rid, EngineError(NO_AUDIO_DEVICE, "the audio output failed"))
            else:
                self.state.start(result)
                self.out.reply_ok(rid, req.reply())
            self._answering = None
            # Requests that arrived meanwhile, in order. On shutdown nothing new
            # starts: a play is cancelled (no synthesis, no reopened output).
            while self.backlog and self.pending is None:
                m = self.backlog.pop(0)
                if self._shutting_down and m[0] == "play":
                    self._reject(m)
                else:
                    self._handle_safe(m)
            return
        if self.pending is not None:
            self.backlog.append(msg)
            return
        if kind == "play":
            _, rid, req = msg
            self._play(rid, req)
        elif kind == "stop":
            stopped = self.state.stop()
            if msg[1] is not None:
                self.out.reply_ok(msg[1], {"stopped": stopped})

    def _play(self, rid, req: ToneRequest) -> None:
        # An error from before this request belongs to the old stream: reopen.
        if self.device.is_open():
            self._take_error()
        if not self.device.is_open():
            # Leftovers of an earlier failed open must not hit the new output.
            self.device.poll_error()
            try:
                rate = self.device.open()
            except EngineError as e:
                self.out.reply_err(rid, e)
                return
            except Exception as e:  # noqa: BLE001
                self.out.reply_err(rid, EngineError(NO_AUDIO_DEVICE, f"cannot start the tone: {e}"))
                return
            if not (8000 <= rate <= 384_000):
                self.device.close()
                self.out.reply_err(rid, EngineError(NO_AUDIO_DEVICE, f"output rate {rate} Hz is not supported"))
                return
            self.state.rate = rate
        self.token += 1
        token, rate, q = self.token, self.state.rate, self.q
        self.pending = (token, rid, req)

        def synth():
            try:
                result = synthesize(req.instrument, req.hz, req.duration, rate)
            except Exception as e:  # noqa: BLE001
                result = e
            q.put(("synth_done", token, result))

        threading.Thread(target=synth, name="tone-synth", daemon=True).start()

    def _answer_leftovers(self) -> None:
        """Shutdown: every request still waiting gets its one reply."""
        waiting = []
        if self.pending is not None:
            waiting.append(("play", self.pending[1], self.pending[2]))
            self.pending = None
        waiting.extend(self.backlog)
        self.backlog = []
        while True:
            try:
                waiting.append(self.q.get_nowait())
            except queue.Empty:
                break
        for m in waiting:
            try:
                self._reject(m)
            except Exception:  # noqa: BLE001 - the output itself is gone
                pass
