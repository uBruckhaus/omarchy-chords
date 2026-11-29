"""Decoding and resampling with GStreamer (port of ``decode.rs``).

``filesrc ! decodebin ! audioconvert ! tee`` with two branches
(``audioconvert ! audioresample ! appsink``): mono 22050 Hz for the analysis
and, for stereo sources, an interleaved stereo copy at 22050 Hz (pan cues for
the analysis and the mixer). The original rate and channel count come from
the decoded caps; frames are counted at the original rate, so ``duration`` is
exact.
"""

from __future__ import annotations

import math
import os
import stat
import threading
import time
from array import array
from dataclasses import dataclass

from .protocol import CANCELLED, INTERNAL, IO, TOO_LONG, UNSUPPORTED_FORMAT, EngineError

#: Sample rate used for analysis.
ANALYSIS_RATE = 22050
#: Rate of the stereo copy handed to the analysis / mixer.
STEREO_RATE = 22050
#: Default maximum track length when the caller omits ``max_seconds`` (30 minutes).
DEFAULT_MAX_SECONDS = 30.0 * 60.0
#: Hard ceiling for ``max_seconds`` (120 minutes).
MAX_SECONDS = 120.0 * 60.0
MIN_RATE = 8000
MAX_RATE = 384_000

#: File extensions announced in ``hello``.
FORMATS = ["wav", "flac", "mp3", "ogg", "oga", "m4a", "mp4", "aac"]

_gst_lock = threading.Lock()
_Gst = None


def gst():
    """The initialised ``Gst`` module (imported lazily, once)."""
    global _Gst
    if _Gst is not None:
        return _Gst
    with _gst_lock:
        if _Gst is None:
            try:
                import gi
                gi.require_version("Gst", "1.0")
                gi.require_version("GstApp", "1.0")
                from gi.repository import Gst, GstApp  # noqa: F401
            except (ImportError, ValueError) as e:
                raise EngineError(INTERNAL, f"GStreamer (PyGObject) is not available: {e}") from None
            Gst.init(None)
            _Gst = Gst
    return _Gst


def make(factory: str, name: str | None = None):
    Gst = gst()
    el = Gst.ElementFactory.make(factory, name)
    if el is None:
        raise EngineError(INTERNAL, f"GStreamer element `{factory}` is missing")
    return el


@dataclass
class Decoded:
    """Decoded audio.

    - ``mono_22050``: mono float32 at :data:`ANALYSIS_RATE`, sanitised.
    - ``stereo``: interleaved stereo float32 at ``stereo_rate`` (``None`` for mono sources).
    - ``duration``: seconds at the original rate; ``sample_rate``/``channels``: of the
      source (channels at most 2: mono stays mono, more channels are mixed to L/R).
    """

    mono_22050: array
    stereo: array | None
    stereo_rate: int
    duration: float
    sample_rate: int
    channels: int
    title: str | None = None
    #: the file's genre tag (ID3 ``TCON``, Vorbis ``GENRE``, MP4 ``©gen`` …): trimmed, control
    #: characters dropped, at most :data:`MAX_GENRE_CHARS` characters; None when it has none
    genre: str | None = None

    def frames(self) -> int:
        return int(round(self.duration * self.sample_rate))


#: The longest genre text a ``load`` reply carries.
MAX_GENRE_CHARS = 80


#: How much of a tag value ``clean_tag`` looks at (a crafted file may carry megabytes in one tag).
MAX_TAG_SCAN_CHARS = 4096


def clean_tag(raw, limit: int) -> str | None:
    """A tag value fit for a reply: control characters removed, whitespace trimmed, at most
    ``limit`` characters; None when nothing is left. Only the first ``MAX_TAG_SCAN_CHARS`` of
    ``raw`` are read, and the scan stops once ``limit`` characters are kept."""
    if not isinstance(raw, str) or limit <= 0:
        return None
    kept: list[str] = []
    for c in raw[:MAX_TAG_SCAN_CHARS]:
        o = ord(c)
        if o < 0x20 or 0x7f <= o <= 0x9f:
            continue
        if not kept and c.isspace():                     # leading whitespace
            continue
        kept.append(c)
        if len(kept) >= limit:
            break
    return "".join(kept).rstrip() or None


def check_rate(rate: int) -> None:
    if not (MIN_RATE <= rate <= MAX_RATE):
        raise EngineError(UNSUPPORTED_FORMAT, f"unsupported sample rate {rate} Hz")


def sanitize(a: array, start: int = 0) -> None:
    """Replace NaN/Inf by silence and clamp to −1…1 (in place, from ``start``)."""
    n = len(a)
    step = 4096
    i = start
    while i < n:
        j = min(n, i + step)
        sl = a[i:j]
        s = sum(sl)
        if math.isfinite(s) and (not sl or (min(sl) >= -1.0 and max(sl) <= 1.0)):
            i = j
            continue
        for k in range(i, j):
            v = a[k]
            if v != v or v in (math.inf, -math.inf):
                a[k] = 0.0
            elif v > 1.0:
                a[k] = 1.0
            elif v < -1.0:
                a[k] = -1.0
        i = j


def _limit_minutes(limit: float) -> int:
    return int(math.floor(limit / 60.0 + 0.5))


def decode_file(path: str, cancel: threading.Event | None = None, progress=None) -> Decoded:
    """Decode a whole file using :data:`DEFAULT_MAX_SECONDS` (30 minutes)."""
    return decode_file_with_limit(path, DEFAULT_MAX_SECONDS, cancel, progress)


def decode_file_with_limit(path: str, max_seconds: float, cancel: threading.Event | None = None,
                           progress=None) -> Decoded:
    """Decode a whole file up to ``max_seconds`` (clamped to 60…:data:`MAX_SECONDS`).

    ``progress(fraction)`` is called now and then; ``cancel`` is checked all the time."""
    cancel = cancel or threading.Event()
    progress = progress or (lambda _f: None)
    limit = min(max(max_seconds, 60.0), MAX_SECONDS)
    limit_min = _limit_minutes(limit)
    if cancel.is_set():
        raise EngineError(CANCELLED, "cancelled")
    _check_regular(path)

    Gst = gst()
    run = _DecodeRun(Gst, path, limit, cancel, progress)
    try:
        return run.run(limit_min)
    finally:
        run.close()


def _check_regular(path: str) -> None:
    """A non-empty regular file (a FIFO or device is refused without blocking)."""
    try:
        # O_NONBLOCK: opening a FIFO must not hang the job thread (and cancel).
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError as e:
        raise EngineError(IO, f"cannot open {path}: {e.strerror or e}") from None
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if stat.S_ISDIR(st.st_mode):
        raise EngineError(IO, f"cannot open {path}: Is a directory")
    if not stat.S_ISREG(st.st_mode):
        raise EngineError(IO, f"cannot open {path}: not a regular file")
    if st.st_size == 0:
        raise EngineError(UNSUPPORTED_FORMAT, "no audio samples decoded")


def stream_mono(path: str, rate: int, max_seconds: float, cancel: threading.Event | None = None):
    """Decode ``path`` again as mono float32 at ``rate`` Hz, block by block
    (a generator of little-endian F32 ``bytes``), at most ``max_seconds``.

    For the neural tagger: it needs the track at 32 kHz like ``tagger.rs``
    (which resamples the original PCM), and streaming keeps that copy out of
    RAM (CR H2). Same file checks as :func:`decode_file_with_limit`; the
    pipeline stops when the generator is closed. Errors are ``EngineError``.

    Like :class:`_DecodeRun`, only the first decoded audio stream is used;
    every other pad (video, cover art, a second audio stream) ends in a
    ``fakesink``, so it never stalls the pipeline with ``not-linked``. A
    file without audio fails at once (``unsupported_format``), not after the
    30 s start timeout (agy NM6). Samples are cleaned like the analysis copy:
    NaN/Inf → 0, clamped to −1…1 (agy L4)."""
    cancel = cancel or threading.Event()
    if cancel.is_set():
        raise EngineError(CANCELLED, "cancelled")
    _check_regular(path)
    Gst = gst()
    max_bytes = 4 * int(math.ceil(max(0.0, min(max_seconds, MAX_SECONDS)) * rate))
    pipe = Gst.Pipeline.new("decode-mono")
    src = make("filesrc")
    src.set_property("location", path)
    dec = make("decodebin")
    try:
        dec.set_property("caps", Gst.Caps.from_string("audio/x-raw"))
        dec.set_property("expose-all-streams", False)
    except TypeError:
        pass
    conv = make("audioconvert")
    rs = make("audioresample")
    rs.set_property("quality", 10)
    cf = make("capsfilter")
    cf.set_property("caps", Gst.Caps.from_string(
        f"audio/x-raw,format=F32LE,layout=interleaved,rate={rate},channels=1"))
    sink = make("appsink")
    sink.set_property("sync", False)
    sink.set_property("max-buffers", 16)
    sink.set_property("drop", False)
    for e in (src, dec, conv, rs, cf, sink):
        pipe.add(e)
    src.link(dec)
    conv.link(rs)
    rs.link(cf)
    cf.link(sink)
    lock = threading.Lock()
    state = {"linked": False, "no_more_pads": False, "fail": None}

    def to_fakesink(pad):
        fs = make("fakesink")
        fs.set_property("sync", False)
        fs.set_property("async", False)
        pipe.add(fs)
        fs.sync_state_with_parent()
        pad.link(fs.get_static_pad("sink"))

    def pad_added(_dec, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        st = caps.get_structure(0) if caps and caps.get_size() > 0 else None
        with lock:  # decodebin may add pads from several streaming threads
            claim = st is not None and st.get_name().startswith("audio/x-raw") and not state["linked"]
            if claim:
                state["linked"] = True
        if not claim:
            to_fakesink(pad)
            return
        if pad.link(conv.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            with lock:
                state["fail"] = EngineError(UNSUPPORTED_FORMAT, "cannot link the audio stream")

    def no_more_pads(_dec):
        with lock:
            state["no_more_pads"] = True

    dec.connect("pad-added", pad_added)
    dec.connect("no-more-pads", no_more_pads)
    no_audio = EngineError(UNSUPPORTED_FORMAT, "no audio samples decoded")
    bus = pipe.get_bus()
    done = 0
    eos = False
    try:
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise EngineError(UNSUPPORTED_FORMAT, "cannot decode: the pipeline did not start")
        idle = 0.0
        while done < max_bytes:
            if cancel.is_set():
                raise EngineError(CANCELLED, "cancelled")
            with lock:
                fail, linked, all_pads = state["fail"], state["linked"], state["no_more_pads"]
            if fail is not None:
                raise fail
            if all_pads and not linked:
                raise no_audio  # every stream is exposed and none is audio
            msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    err, _dbg = msg.parse_error()
                    raise _map_error(Gst, err)
                eos = True  # every sink has its EOS: drain the appsink, then stop
                with lock:
                    linked = state["linked"]
                if not linked:
                    raise no_audio
            smp = sink.emit("try-pull-sample", 50 * Gst.MSECOND)
            if smp is None:
                if eos or sink.get_property("eos"):
                    break
                idle += 0.05
                if idle > 30.0:
                    raise EngineError(UNSUPPORTED_FORMAT, "cannot decode: the file did not start")
                continue
            idle = 0.0
            b = smp.get_buffer()
            data = b.extract_dup(0, b.get_size())
            data = data[: min(len(data) - (len(data) % 4), max_bytes - done)]
            if data:
                blk = array("f")
                blk.frombytes(data)
                sanitize(blk)
                done += len(data)
                yield blk.tobytes()
        if done == 0 and max_bytes > 0:
            raise no_audio  # an audio stream that ended without one sample
    finally:
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception:  # noqa: BLE001
            pass


class _DecodeRun:
    def __init__(self, Gst, path, limit, cancel, progress):
        self.Gst = Gst
        self.path = path
        self.limit = limit
        self.cancel = cancel
        self.progress = progress
        self.lock = threading.Lock()
        self.mono = array("f")
        self.stereo: array | None = None
        self.frames = 0          # at the original rate
        self.rate = 0
        self.channels = 0
        self.linked = False
        self.fail: EngineError | None = None
        self.duration_ns = -1
        self.last_report = 0.0
        self.title: str | None = None
        self.genre: str | None = None
        self.sanitized_upto = 0
        self.pipeline = Gst.Pipeline.new("decode")
        src = make("filesrc")
        src.set_property("location", path)
        dec = make("decodebin")
        try:
            dec.set_property("caps", Gst.Caps.from_string("audio/x-raw"))
            dec.set_property("expose-all-streams", False)
        except TypeError:
            pass
        self.pipeline.add(src)
        self.pipeline.add(dec)
        src.link(dec)
        dec.connect("pad-added", self._pad_added)
        dec.connect("no-more-pads", self._no_more_pads)
        self.no_more_pads = False

    # ------------------------------------------------------------ callbacks
    def _set_fail(self, e: EngineError):
        with self.lock:
            if self.fail is None:
                self.fail = e

    def _pad_added(self, _dec, pad):
        Gst = self.Gst
        caps = pad.get_current_caps() or pad.query_caps(None)
        s = caps.get_structure(0) if caps and caps.get_size() > 0 else None
        if s is None or not s.get_name().startswith("audio/x-raw"):
            self._link_fakesink(pad)
            return
        # decodebin may add pads from several streaming threads: claim the
        # one analysis branch under the lock.
        with self.lock:
            claim = not self.linked
            self.linked = True
        if not claim:
            self._link_fakesink(pad)
            return
        ok_r, rate = s.get_int("rate")
        ok_c, ch = s.get_int("channels")
        if not ok_r or not ok_c or ch < 1:
            self._set_fail(EngineError(UNSUPPORTED_FORMAT, "unknown audio format"))
            self._link_fakesink(pad)
            return
        if not (MIN_RATE <= rate <= MAX_RATE):
            self._set_fail(EngineError(UNSUPPORTED_FORMAT, f"unsupported sample rate {rate} Hz"))
            self._link_fakesink(pad)
            return
        self.rate = rate
        self._src_ch = ch
        self.channels = min(ch, 2)
        if self.channels == 2:
            self.stereo = array("f")
        conv = make("audioconvert")
        cf = make("capsfilter")
        cf.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=F32LE,layout=interleaved"))
        tee = make("tee")
        elems = [conv, cf, tee]
        branches = [(1, self.mono, True)]
        if self.stereo is not None:
            branches.append((2, self.stereo, False))
        sinks = []
        for nch, buf, is_mono in branches:
            q = make("queue")
            q.set_property("max-size-buffers", 0)
            q.set_property("max-size-bytes", 0)
            q.set_property("max-size-time", 2 * Gst.SECOND)
            c2 = make("audioconvert")
            rs = make("audioresample")
            cf2 = make("capsfilter")
            cf2.set_property("caps", Gst.Caps.from_string(
                f"audio/x-raw,format=F32LE,layout=interleaved,rate={ANALYSIS_RATE},channels={nch}"))
            sink = make("appsink")
            sink.set_property("sync", False)
            sink.set_property("emit-signals", True)
            sink.set_property("max-buffers", 64)
            sink.set_property("drop", False)
            sink.connect("new-sample", self._new_sample, buf, is_mono)
            elems += [q, c2, rs, cf2, sink]
            sinks.append((q, c2, rs, cf2, sink))
        for e in elems:
            self.pipeline.add(e)
        conv.link(cf)
        cf.link(tee)
        for q, c2, rs, cf2, sink in sinks:
            tee.link(q)
            q.link(c2)
            c2.link(rs)
            rs.link(cf2)
            cf2.link(sink)
        cf.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._count_probe)
        for e in elems:
            e.sync_state_with_parent()
        if pad.link(conv.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            self._set_fail(EngineError(UNSUPPORTED_FORMAT, "cannot link the audio stream"))

    def _no_more_pads(self, _dec):
        self.no_more_pads = True

    def _link_fakesink(self, pad):
        fs = make("fakesink")
        fs.set_property("sync", False)
        fs.set_property("async", False)
        self.pipeline.add(fs)
        fs.sync_state_with_parent()
        pad.link(fs.get_static_pad("sink"))

    def _count_probe(self, _pad, info):
        Gst = self.Gst
        if self.cancel.is_set():
            return Gst.PadProbeReturn.DROP
        buf = info.get_buffer()
        if buf is not None:
            n = buf.get_size() // (4 * max(1, self._src_channels()))
            self.frames += n
            if self.rate > 0 and self.frames / self.rate > self.limit:
                self._set_fail(EngineError(TOO_LONG, f"track is longer than {_limit_minutes(self.limit)} minutes"))
                return Gst.PadProbeReturn.DROP
            if self.duration_ns > 0 and self.rate > 0:
                f = min(1.0, (self.frames / self.rate) / (self.duration_ns / 1e9))
                if f - self.last_report >= 0.02:
                    self.last_report = f
                    try:
                        self.progress(f)
                    except Exception:  # noqa: BLE001 - progress must never stop decoding
                        pass
        return Gst.PadProbeReturn.OK

    _src_ch = 0

    def _src_channels(self) -> int:
        if self._src_ch:
            return self._src_ch
        return self.channels

    def _new_sample(self, sink, buf_arr, is_mono):
        Gst = self.Gst
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        if self.cancel.is_set() or self.fail is not None:
            return Gst.FlowReturn.EOS
        b = sample.get_buffer()
        data = b.extract_dup(0, b.get_size())
        start = len(buf_arr)
        buf_arr.frombytes(data[: len(data) - (len(data) % 4)])
        sanitize(buf_arr, start)
        return Gst.FlowReturn.OK

    # ------------------------------------------------------------ main loop
    def run(self, limit_min: int) -> Decoded:
        Gst = self.Gst
        bus = self.pipeline.get_bus()
        # Channel count of the source stream for the frame counter.
        self.pipeline.set_state(Gst.State.PAUSED)
        deadline = time.monotonic() + 30.0
        prerolled = False
        while True:
            if self.cancel.is_set():
                raise EngineError(CANCELLED, "cancelled")
            if self.fail is not None:
                raise self.fail
            msg = bus.timed_pop_filtered(
                20 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS | Gst.MessageType.TAG
                | Gst.MessageType.ASYNC_DONE)
            if msg is None:
                if not prerolled and time.monotonic() > deadline:
                    raise EngineError(UNSUPPORTED_FORMAT, "cannot decode: the file did not start")
                continue
            t = msg.type
            if t == Gst.MessageType.TAG:
                self._take_tags(msg)
            elif t == Gst.MessageType.ASYNC_DONE and not prerolled:
                prerolled = True
                self._after_preroll()
                if self.fail is not None:
                    raise self.fail
                self.pipeline.set_state(Gst.State.PLAYING)
            elif t == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                if self.fail is not None:
                    raise self.fail
                if self.frames > 0 and len(self.mono) > 0 and prerolled:
                    # A broken tail ends the stream (what was decoded is kept).
                    break
                raise _map_error(Gst, err)
            elif t == Gst.MessageType.EOS:
                break
        # Stop the streaming threads before the buffers are read: after a
        # broken-tail ERROR an appsink may still be appending.
        self.close()
        if self.fail is not None:
            raise self.fail
        if self.cancel.is_set():
            raise EngineError(CANCELLED, "cancelled")
        if not self.mono or self.rate == 0 or self.channels == 0 or self.frames == 0:
            raise EngineError(UNSUPPORTED_FORMAT, "no audio samples decoded")
        try:
            self.progress(1.0)
        except Exception:  # noqa: BLE001
            pass
        stereo = self.stereo
        if stereo is not None and len(stereo) % 2:
            stereo.pop()
        return Decoded(self.mono, stereo, STEREO_RATE, self.frames / self.rate, self.rate,
                       self.channels, self.title, self.genre)

    def _after_preroll(self):
        Gst = self.Gst
        ok, dur = self.pipeline.query_duration(Gst.Format.TIME)
        if ok and dur > 0:
            self.duration_ns = dur
            if dur / 1e9 > self.limit + 1e-6:
                self._set_fail(EngineError(TOO_LONG, f"track is longer than {_limit_minutes(self.limit)} minutes"))

    def _take_tags(self, msg):
        tags = msg.parse_tag()
        ok, title = tags.get_string(self.Gst.TAG_TITLE)
        if ok and title and title.strip():
            self.title = title
        if self.genre is None:  # the first genre wins (ID3 may list several)
            ok, genre = tags.get_string(self.Gst.TAG_GENRE)
            if ok and genre:
                self.genre = clean_tag(genre, MAX_GENRE_CHARS)

    def close(self):
        try:
            self.pipeline.set_state(self.Gst.State.NULL)
        except Exception:  # noqa: BLE001
            pass


def _map_error(Gst, err) -> EngineError:
    msg = err.message if err is not None else "unknown error"
    try:
        if err.matches(Gst.ResourceError.quark(), Gst.ResourceError.NOT_FOUND) or \
                err.matches(Gst.ResourceError.quark(), Gst.ResourceError.OPEN_READ) or \
                err.matches(Gst.ResourceError.quark(), Gst.ResourceError.READ):
            return EngineError(IO, f"read error: {msg}")
    except Exception:  # noqa: BLE001
        pass
    return EngineError(UNSUPPORTED_FORMAT, f"cannot decode: {msg}")


def to_mono(samples: array, channels: int) -> array:
    """Mix interleaved audio down to mono (slow path; small inputs only)."""
    if channels <= 1:
        return array("f", samples)
    out = array("f", bytes(4 * (len(samples) // channels)))
    for i in range(len(out)):
        base = i * channels
        out[i] = sum(samples[base:base + channels]) / channels
    return out
