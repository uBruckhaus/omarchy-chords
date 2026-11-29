""""Listen": record what the desktop plays (the monitor of the default sink)
and save it as WAV (port of ``capture.rs``).

Three parts, so the logic is testable without a sound server:
- :class:`Recorder`: state machine fed with interleaved float32 blocks
  (levels, silence detection, auto-stop, trimming);
- a backend: where blocks come from (:class:`GstBackend` records the default
  sink's monitor with ``pipewiresrc`` (``stream.capture.sink=true``), falling
  back to ``pulsesrc device=@DEFAULT_MONITOR@``; tests use a fake one);
- :func:`run_session`: the session thread that joins both and talks protocol.
"""

from __future__ import annotations

import math
import operator
import os
import queue
import struct
import sys
import threading
import time
from array import array
from dataclasses import dataclass

from . import fsutil
from .decode import MAX_RATE, MIN_RATE, gst, make
from .protocol import CANCELLED, INTERNAL, IO, NO_AUDIO_DEVICE, NOTHING_CAPTURED, EngineError

DEFAULT_CAPTURE_SECONDS = 30.0 * 60.0
MAX_CAPTURE_SECONDS = 120.0 * 60.0
#: Level window: 200 ms → ~5 ``capture`` events per second.
LEVEL_WINDOW_S = 0.2
#: RMS below this (−60 dBFS) counts as silence.
SILENCE_RMS = 0.001
SILENCE_STOP_S = 10.0
#: Kept before the first and after the last sound when trimming.
LEAD_S = 0.5
TAIL_S = 1.0
AUDIO_FILE = "audio.wav"
CAPTURE_RATE = 48000
CAPTURE_CHANNELS = 2
NODE_NAME = "chords-listen"

MAX_SECONDS_REASON = "max_seconds"
SILENCE_REASON = "silence"
SOURCE_ENDED_REASON = "source_ended"


@dataclass(frozen=True)
class Format:
    rate: int
    channels: int


@dataclass
class Level:
    seconds: float
    rms: float
    silent: bool


@dataclass
class Stop:
    reason: str


def _sanitize_into(dst: array, src) -> None:
    """Append ``src`` to ``dst`` with NaN/Inf → 0 and clamping to −1…1."""
    start = len(dst)
    dst.extend(src)
    sl = dst[start:]
    if sl:
        s = sum(sl)
        if math.isfinite(s) and min(sl) >= -1.0 and max(sl) <= 1.0:
            return
    for k in range(start, len(dst)):
        v = dst[k]
        if v != v or v in (math.inf, -math.inf):
            dst[k] = 0.0
        elif v > 1.0:
            dst[k] = 1.0
        elif v < -1.0:
            dst[k] = -1.0


def pcm16(chunk: array) -> bytes:
    """16-bit little-endian PCM of float samples already clamped to −1…1."""
    a = array("h", [round(v * 32767.0) for v in chunk])
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


class PcmSpool:
    """The recording on disk while it runs (CR M5 / agy M5): a private
    ``.part`` file next to ``audio.wav`` with raw 16-bit PCM of at most two
    channels, so an hour of Listen never sits in RAM. Registered with
    :mod:`fsutil`, so an exit removes it."""

    def __init__(self, dest_dir: str, channels: int, rate: int):
        self.dest_dir = fsutil.clean_dir(dest_dir)
        self.src_channels = max(1, channels)
        self.channels = min(self.src_channels, 2)
        self.rate = rate
        self.fd, self.path = fsutil.create_temp(os.path.join(self.dest_dir, ".listen.pcm"))
        self.error: EngineError | None = None

    def write(self, chunk: array) -> None:
        if self.error is not None or self.fd < 0:
            return
        ch = self.src_channels
        if ch > 2:  # keep L/R only (playback has at most two channels)
            n = len(chunk) // ch
            st = array("f", bytes(8 * n))
            st[0::2] = chunk[0:n * ch:ch]
            st[1::2] = chunk[1:n * ch:ch]
            chunk = st
        try:
            fsutil.write_all(self.fd, pcm16(chunk))
        except OSError as e:
            self.error = EngineError(IO, f"cannot write the recording: {e.strerror or e}")

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def discard(self) -> None:
        self.close()
        fsutil.discard(self.path)


class Spooled:
    """The trimmed recording: frames ``start…end`` of a :class:`PcmSpool`.
    ``len()`` counts samples like the in-memory ``array``."""

    def __init__(self, spool: PcmSpool, start: int, end: int):
        self.spool = spool
        self.start = start
        self.end = end

    @property
    def channels(self) -> int:
        return self.spool.channels

    def __len__(self) -> int:
        return (self.end - self.start) * self.spool.channels

    def discard(self) -> None:
        self.spool.discard()


def save_spooled(d: str, rec: Spooled, rate: int, cancel: threading.Event | None = None) -> tuple[int, str]:
    """Copy the trimmed range of the spool into a fresh private temp file next
    to ``d/audio.wav`` with a WAV header, in 1 MiB pieces (cancel is checked
    between them). Returns ``(fd, temp path)`` still open and not committed;
    the caller commits with :func:`fsutil.commit` or discards."""
    d = fsutil.clean_dir(d)
    fsutil.check_real_dir(d)
    spool = rec.spool
    spool.close()
    bpf = 2 * spool.channels
    data_len = (rec.end - rec.start) * bpf
    fd, tmp = fsutil.create_temp(os.path.join(d, AUDIO_FILE))
    try:
        src = os.open(spool.path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        try:
            fsutil.write_all(fd, wav_header(data_len, spool.channels, rate))
            pos = rec.start * bpf
            left = data_len
            while left > 0:
                if cancel is not None and cancel.is_set():
                    raise EngineError(CANCELLED, "cancelled")
                piece = os.pread(src, min(left, 1 << 20), pos)
                if not piece:
                    raise EngineError(IO, "the recording is shorter than expected")
                fsutil.write_all(fd, piece)
                pos += len(piece)
                left -= len(piece)
        finally:
            os.close(src)
        os.fsync(fd)
    except OSError as e:
        os.close(fd)
        fsutil.discard(tmp)
        raise EngineError(IO, f"write error: {e.strerror or e}") from None
    except BaseException:
        os.close(fd)
        fsutil.discard(tmp)
        raise
    return fd, tmp


class Recorder:
    """Recording state machine. With a ``spool`` the samples go to disk as
    they arrive (the engine's Listen); without one they stay in ``samples``
    (unit tests, short recordings)."""

    def __init__(self, rate: int, channels: int, max_seconds: float, stop_on_silence: bool,
                 spool: PcmSpool | None = None):
        self.rate = rate
        self.channels = max(1, channels)
        self.samples = array("f")
        self.spool = spool
        #: True once ``finish()``'s result went to the sink (it owns the spool then).
        self.handed_over = False
        self._frames = 0
        self.max_frames = int(min(max(max_seconds, 0.0), MAX_CAPTURE_SECONDS) * rate)
        self.stop_on_silence = stop_on_silence
        self.window = max(1, int(rate * LEVEL_WINDOW_S))
        self.win_sumsq = 0.0
        self.win_n = 0
        self.heard = False
        self.silent_run = 0
        self.first_sound: int | None = None
        self.last_sound_end = 0
        self.stopped: str | None = None

    def frames(self) -> int:
        return self._frames

    def seconds(self) -> float:
        return self.frames() / self.rate

    def stop(self, reason: str) -> None:
        if self.stopped is None:
            self.stopped = reason

    def push(self, block) -> list:
        """Feed interleaved samples; returns level and stop events."""
        ev: list = []
        if self.stopped is not None:
            return ev
        ch = self.channels
        nframes = len(block) // ch
        i = 0
        while i < nframes:
            if self.frames() >= self.max_frames:
                self.stopped = MAX_SECONDS_REASON
                ev.append(Stop(MAX_SECONDS_REASON))
                return ev
            take = min(nframes - i, self.window - self.win_n, self.max_frames - self.frames())
            sl = array("f")
            _sanitize_into(sl, block[i * ch:(i + take) * ch])
            if self.spool is not None:
                self.spool.write(sl)
            else:
                self.samples.extend(sl)
            self._frames += take
            self.win_sumsq += math.fsum(map(operator.mul, sl, sl))
            self.win_n += take
            i += take
            if self.win_n >= self.window:
                rms = math.sqrt(self.win_sumsq / (self.win_n * ch))
                silent = rms < SILENCE_RMS
                end = self.frames()
                if silent:
                    self.silent_run += self.win_n
                else:
                    self.silent_run = 0
                    self.heard = True
                    if self.first_sound is None:
                        self.first_sound = end - self.win_n
                    self.last_sound_end = end
                self.win_sumsq = 0.0
                self.win_n = 0
                ev.append(Level(self.seconds(), rms, silent))
                if self.stop_on_silence and self.heard and self.silent_run >= SILENCE_STOP_S * self.rate:
                    self.stopped = SILENCE_REASON
                    ev.append(Stop(SILENCE_REASON))
                    return ev
        return ev

    def finish(self):
        """The recording without leading/trailing silence (0.5 s / 1 s kept):
        an ``array`` in memory, or a :class:`Spooled` range with a spool."""
        if self.spool is not None and self.spool.error is not None:
            raise self.spool.error
        if self.first_sound is None:
            raise EngineError(NOTHING_CAPTURED, "nothing was heard: the desktop played no sound")
        lead = int(LEAD_S * self.rate)
        tail = int(TAIL_S * self.rate)
        start = max(0, self.first_sound - lead)
        end = min(self.last_sound_end + tail, self.frames())
        if self.spool is not None:
            return Spooled(self.spool, start, end)
        ch = self.channels
        return self.samples[start * ch:end * ch]

    def discard(self) -> None:
        """Drop the recording (cancel, quit, failure)."""
        self.samples = array("f")
        if self.spool is not None:
            self.spool.discard()


def validate_format(f: Format) -> Format:
    """Accept only formats the recorder and the player can handle."""
    if f.channels == 0 or f.channels > 8:
        raise EngineError(NO_AUDIO_DEVICE, f"capture has {f.channels} channels")
    if not (MIN_RATE <= f.rate <= MAX_RATE):
        raise EngineError(NO_AUDIO_DEVICE, f"capture rate {f.rate} Hz is not supported")
    return f


# ---------------------------------------------------------------- backends

class Backend:
    """A source of interleaved float32 blocks. ``start(blocks)`` begins putting
    ``array('f')`` blocks into the queue (never blocking: a block is dropped when
    it is full) and returns the :class:`Format`; ``None`` in the queue means the
    source ended. ``stop()`` ends the delivery."""

    def start(self, blocks: queue.Queue) -> Format:  # pragma: no cover - interface
        raise NotImplementedError

    def stop(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


def capture_pipeline(source: str):
    """The capture pipeline for ``pipewiresrc`` or ``pulsesrc`` (not started)."""
    Gst = gst()
    pipe = Gst.Pipeline.new("chords-listen")
    if source == "pipewiresrc":
        src = make("pipewiresrc", "src")
        # (string)true: as a boolean GLib turns it into "TRUE", which PipeWire's
        # own spa_atob does not accept (only WirePlumber lowercases it).
        props = Gst.Structure.new_from_string(
            "props,stream.capture.sink=(string)true,media.type=Audio,media.category=Capture,"
            f"media.role=Music,node.name={NODE_NAME},application.name=Chords")
        src.set_property("stream-properties", props)
        try:
            src.set_property("client-name", "Chords")
        except TypeError:
            pass
    elif source == "pulsesrc":
        src = make("pulsesrc", "src")
        src.set_property("device", "@DEFAULT_MONITOR@")
        try:
            src.set_property("client-name", "Chords")
        except TypeError:
            pass
    else:  # any other live source (tests: audiotestsrc is-live=true)
        src = make(source, "src")
        if source == "audiotestsrc":
            src.set_property("is-live", True)
    conv = make("audioconvert")
    rs = make("audioresample")
    cf = make("capsfilter")
    cf.set_property("caps", Gst.Caps.from_string(
        f"audio/x-raw,format=F32LE,layout=interleaved,rate={CAPTURE_RATE},channels={CAPTURE_CHANNELS}"))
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


class GstBackend(Backend):
    """Records the monitor of the default sink (``pipewiresrc``, else ``pulsesrc``)."""

    def __init__(self, sources=("pipewiresrc", "pulsesrc")):
        self.sources = sources
        self.pipe = None
        self._stop = threading.Event()
        self._bus_thread: threading.Thread | None = None
        self._blocks: queue.Queue | None = None

    def start(self, blocks: queue.Queue) -> Format:
        Gst = gst()
        self._blocks = blocks
        problems = []
        for name in self.sources:
            if Gst.ElementFactory.find(name) is None:
                problems.append(f"{name} is missing")
                continue
            pipe, sink = capture_pipeline(name)
            sink.connect("new-sample", self._on_sample)
            ret = pipe.set_state(Gst.State.PLAYING)
            if ret != Gst.StateChangeReturn.FAILURE:
                ret, _c, _p = pipe.get_state(5 * Gst.SECOND)
            if ret in (Gst.StateChangeReturn.SUCCESS, Gst.StateChangeReturn.NO_PREROLL):
                self.pipe = pipe
                self._bus_thread = threading.Thread(target=self._watch_bus, name="capture-bus", daemon=True)
                self._bus_thread.start()
                return Format(CAPTURE_RATE, CAPTURE_CHANNELS)
            msg = _pop_error(Gst, pipe) or "the capture stream did not start"
            problems.append(f"{name}: {msg}")
            pipe.set_state(Gst.State.NULL)
        raise EngineError(NO_AUDIO_DEVICE, "no capture stream (" + "; ".join(problems) + ")")

    def _on_sample(self, sink):
        Gst = gst()
        sample = sink.emit("pull-sample")
        if sample is None or self._stop.is_set():
            return Gst.FlowReturn.EOS if sample is None else Gst.FlowReturn.OK
        b = sample.get_buffer()
        data = b.extract_dup(0, b.get_size())
        blk = array("f")
        blk.frombytes(data[: len(data) - len(data) % 4])
        try:
            self._blocks.put_nowait(blk)
        except queue.Full:
            pass  # never block the streaming thread; drop the block
        return Gst.FlowReturn.OK

    def _watch_bus(self):
        Gst = gst()
        pipe = self.pipe
        bus = pipe.get_bus()
        while not self._stop.is_set():
            msg = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is None:
                continue
            # The sound server went away or the stream ended: the session sees source_ended.
            try:
                self._blocks.put(None, timeout=1.0)
            except queue.Full:
                pass
            return

    def stop(self) -> None:
        self._stop.set()
        pipe, self.pipe = self.pipe, None
        if pipe is not None:
            try:
                pipe.set_state(gst().State.NULL)
            except Exception:  # noqa: BLE001
                pass
        if self._bus_thread is not None:
            self._bus_thread.join(1.0)
            self._bus_thread = None


def _pop_error(Gst, pipe) -> str | None:
    msg = pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
    if msg is None:
        return None
    err, _ = msg.parse_error()
    return err.message if err is not None else None


# ---------------------------------------------------------------- WAV file

def wav_header(data_len: int, channels: int, rate: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + data_len) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
            + b"data" + struct.pack("<I", data_len))


def pcm16_bytes(samples: array, channels: int, rate: int) -> bytes:
    """16-bit little-endian PCM of float samples in −1…1 (GStreamer converts,
    without dither, so it is fast for hours of audio)."""
    if not samples:
        return b""
    Gst = gst()
    pipe = Gst.Pipeline.new("wav16")
    src = make("appsrc")
    src.set_property("caps", Gst.Caps.from_string(
        f"audio/x-raw,format=F32LE,layout=interleaved,rate={rate},channels={channels}"))
    src.set_property("format", Gst.Format.TIME)
    conv = make("audioconvert")
    conv.set_property("dithering", 0)
    conv.set_property("noise-shaping", 0)
    cf = make("capsfilter")
    cf.set_property("caps", Gst.Caps.from_string(
        f"audio/x-raw,format=S16LE,layout=interleaved,rate={rate},channels={channels}"))
    sink = make("appsink")
    sink.set_property("sync", False)
    for e in (src, conv, cf, sink):
        pipe.add(e)
    src.link(conv)
    conv.link(cf)
    cf.link(sink)
    out = bytearray()
    pipe.set_state(Gst.State.PLAYING)
    try:
        raw = memoryview(samples.tobytes())
        step = 4 * channels * 8192
        frames_done = 0
        pos = 0
        while pos < len(raw):
            piece = bytes(raw[pos:pos + step])
            buf = Gst.Buffer.new_wrapped(piece)
            n = len(piece) // (4 * channels)
            buf.pts = frames_done * Gst.SECOND // rate
            buf.duration = n * Gst.SECOND // rate
            frames_done += n
            src.emit("push-buffer", buf)
            pos += step
            while True:
                s = sink.emit("try-pull-sample", 0)
                if s is None:
                    break
                b = s.get_buffer()
                out += b.extract_dup(0, b.get_size())
        src.emit("end-of-stream")
        while True:
            s = sink.emit("try-pull-sample", 5 * Gst.SECOND)
            if s is None:
                break
            b = s.get_buffer()
            out += b.extract_dup(0, b.get_size())
        msg = pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
        if msg is not None:
            err, _ = msg.parse_error()
            raise EngineError(INTERNAL, f"WAV conversion failed: {err.message if err else 'error'}")
    finally:
        pipe.set_state(Gst.State.NULL)
    return bytes(out)


def wav_bytes(samples: array, channels: int, rate: int) -> bytes:
    """16-bit PCM WAV bytes."""
    data = pcm16_bytes(samples, channels, rate)
    return wav_header(len(data), channels, rate) + data


def write_wav(d: str, samples: array, channels: int, rate: int) -> str:
    """Write ``d/audio.wav`` atomically: a fresh temporary file (``O_EXCL|O_NOFOLLOW``,
    mode 0600) renamed over the target. ``d`` itself must be a real directory."""
    d = fsutil.clean_dir(d)
    fsutil.check_real_dir(d)
    target = os.path.join(d, AUDIO_FILE)
    fsutil.write_atomic(target, wav_bytes(samples, channels, rate))
    return target


# ---------------------------------------------------------------- session

class SessionSink:
    """What the session reports to the engine."""

    def level(self, seconds: float, rms: float, silent: bool) -> None: ...
    def auto_stopped(self, reason: str, seconds: float) -> None: ...
    def finished(self, rid, result) -> None: ...   # result: (array, Format) or EngineError
    def cancelled(self, rid) -> None: ...


def run_session(backend: Backend, blocks: queue.Queue, fmt: Format, max_seconds: float,
                stop_on_silence: bool, ctl: queue.Queue, sink: SessionSink,
                spool_dir: str | None = None, spool: PcmSpool | None = None) -> None:
    """Run one capture session until ``("stop", id)`` or ``("cancel", id)`` arrives
    on ``ctl`` (blocking; call on its own thread). With ``spool`` (or
    ``spool_dir``, where one is made) the recording is written to a temp file
    while it runs and ``finished`` gets a :class:`Spooled` (the sink saves or
    discards it).

    The session owns the started ``backend``: however it ends (stop, cancel,
    a failing spool, an unexpected error), the backend is stopped, i.e. the
    live pipeline is set to NULL and released (agy NM5). ``Backend.stop`` is
    idempotent, so the loop's own stops are not doubled up."""
    rec: Recorder | None = None
    try:
        if spool is None and spool_dir is not None:
            spool = PcmSpool(spool_dir, fmt.channels, fmt.rate)
        rec = Recorder(fmt.rate, fmt.channels, max_seconds, stop_on_silence, spool)
        _session_loop(backend, blocks, fmt, rec, ctl, sink)
    finally:
        try:
            stop_backend(backend)
        finally:
            if rec is not None:
                if not rec.handed_over:
                    rec.discard()
            elif spool is not None:
                spool.discard()


def stop_backend(backend: Backend) -> None:
    """``backend.stop()`` that never raises (cleanup paths)."""
    try:
        backend.stop()
    except Exception as e:  # noqa: BLE001 - cleanup must go on
        print(f"chords engine: stopping the capture failed: {e}", file=sys.stderr)


def _session_loop(backend: Backend, blocks: queue.Queue, fmt: Format, rec: Recorder, ctl: queue.Queue,
                  sink: SessionSink) -> None:
    backend_running = True
    while True:
        # Control first, so stop/cancel are never starved by data.
        try:
            kind, rid = ctl.get_nowait()
        except queue.Empty:
            kind = None
        if kind == "stop":
            if backend_running:
                backend.stop()
            while True:  # take what is still queued
                try:
                    b = blocks.get_nowait()
                except queue.Empty:
                    break
                if b is not None:
                    rec.push(b)
            try:
                result = (rec.finish(), fmt)
            except EngineError as e:
                result = e
                rec.discard()  # before the reply: no spool left when it arrives
            else:
                rec.handed_over = True  # the sink saves or discards the spool now
                rec.samples = array("f")  # the trimmed copy is all that is needed
            sink.finished(rid, result)
            return
        if kind == "cancel":
            if backend_running:
                backend.stop()
            rec.discard()
            sink.cancelled(rid)
            return
        if kind == "quit":
            backend.stop()
            return
        if not backend_running:
            time.sleep(0.02)
            continue
        try:
            b = blocks.get(timeout=0.02)
        except queue.Empty:
            continue
        if b is None:
            backend_running = False
            rec.stop(SOURCE_ENDED_REASON)
            sink.auto_stopped(SOURCE_ENDED_REASON, rec.seconds())
            continue
        for e in rec.push(b):
            if isinstance(e, Level):
                sink.level(e.seconds, e.rms, e.silent)
            else:
                backend.stop()
                backend_running = False
                sink.auto_stopped(e.reason, rec.seconds())
