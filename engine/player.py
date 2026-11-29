"""Playback with GStreamer on a player thread that owns the pipeline (port of
``player.rs`` + ``wsola.rs``).

``playbin3`` plays the track's file; its audio filter is
``audioconvert ! equalizer-nbands ! audiopanorama ! audioconvert ! scaletempo``:
the equalizer and the panorama carry the per-instrument mutes of ``set_mix``
(see :mod:`engine.mixer`), ``scaletempo`` keeps the pitch at speeds 0.4…1.2
(the speed is the seek rate, also above 1). The A–B loop uses segment seeks,
so the jump from B back to A needs no flush; the reported position is the
stream time, so it runs ahead of the clock at a rate above 1. The output is opened on the first ``play``
of a track (like the Rust engine); seeks before that only move the position.

The output sink is ``autoaudiosink`` unless ``CHORDS_ENGINE_AUDIO_SINK`` names
another element (tests use ``fakesink``, which never makes a sound).
"""

from __future__ import annotations

import os
import queue
import threading
import time

from .protocol import BAD_REQUEST, NO_AUDIO_DEVICE, NO_TRACK, EngineError, Out, event, round3

POSITION_INTERVAL = 0.030
#: The ``speed`` factor range (the protocol's, shared with Maprisma Chords).
MIN_SPEED = 0.4
MAX_SPEED = 1.2
#: Number of equalizer bands (band 0 low shelf, last band high shelf, peaks in between).
EQ_BANDS = 32
SINK_ENV = "CHORDS_ENGINE_AUDIO_SINK"


class Player:
    """Owns the playback pipeline on its own thread. Commands are queued with
    :meth:`send`; replies and events go to ``out``."""

    def __init__(self, out: Out, sink_factory: str | None = None):
        self.out = out
        self.sink_factory = sink_factory or os.environ.get(SINK_ENV) or "autoaudiosink"
        self.q: queue.Queue = queue.Queue()
        # Track state (player thread only).
        self.track_id = 0
        self.path: str | None = None
        self.duration = 0.0
        self.pos = 0.0
        self.playing = False
        self.speed = 1.0
        self.ab: tuple[float, float] | None = None
        self.mix = None            # mixer.MixPlan or None
        self.applied_mix_seq = 0
        self.pipeline = None
        self.eq = None
        self.pan = None
        self.last_emit = 0.0
        self._eq_state = None
        # Guards ``mix``, ``eq`` and ``_eq_state``: the buffer probe runs on a
        # GStreamer streaming thread, set_mix/teardown on the player thread.
        self._eq_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="player", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ public API
    def send(self, *msg) -> None:
        self.q.put(msg)

    def shutdown(self, wait: float = 2.0) -> None:
        self.q.put(("shutdown",))
        self._thread.join(wait)

    # ------------------------------------------------------------ thread
    def _run(self) -> None:
        while True:
            timeout = 0.010 if (self.playing and self.ab) else POSITION_INTERVAL
            try:
                msg = self.q.get(timeout=timeout)
            except queue.Empty:
                msg = None
            if msg is not None:
                if msg[0] == "shutdown":
                    self._teardown()
                    return
                try:
                    self._handle(msg)
                except Exception as e:  # noqa: BLE001 - the player thread must survive
                    rid = msg[1] if len(msg) > 1 and msg[0] in ("play", "pause", "seek", "speed", "loop") else None
                    if rid is not None:
                        self.out.reply_err(rid, EngineError("internal", f"player error: {e}"))
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                pass

    def _position_event(self) -> None:
        if self.path is None:
            return
        self.out.send(event("position", {"t": round3(self._seconds()), "playing": self.playing}))
        self.last_emit = time.monotonic()

    def _seconds(self) -> float:
        if self.playing and self.pipeline is not None:
            Gst = _gst()
            ok, p = self.pipeline.query_position(Gst.Format.TIME)
            if ok and p >= 0:
                self.pos = min(max(p / 1e9, 0.0), self.duration)
        return self.pos

    def _tick(self) -> None:
        if self.pipeline is not None:
            self._poll_bus()
        if self.playing and time.monotonic() - self.last_emit >= POSITION_INTERVAL:
            self._position_event()

    def _poll_bus(self) -> None:
        Gst = _gst()
        bus = self.pipeline.get_bus()
        while self.pipeline is not None:
            msg = bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS | Gst.MessageType.SEGMENT_DONE)
            if msg is None:
                return
            t = msg.type
            if t == Gst.MessageType.ERROR:
                err, _dbg = msg.parse_error()
                message = err.message if err is not None else "playback failed"
                self._seconds()
                self.playing = False
                self._teardown()
                self._position_event()
                self.out.send(event("playback_error", {"error": {"code": NO_AUDIO_DEVICE, "message": message}}))
                return
            if t == Gst.MessageType.SEGMENT_DONE:
                if self.ab is not None and self.playing:
                    a, b = self.ab
                    self.pos = a
                    self._seek(a, flush=False)
                elif self.playing:
                    # A loop was cleared while its segment ran out: go on to the end.
                    self._seek(self._seconds(), flush=True)
                continue
            if t == Gst.MessageType.EOS:
                if not self.playing:
                    continue
                self.playing = False
                self.pos = self.duration
                self.pipeline.set_state(Gst.State.PAUSED)
                self._position_event()
                self.out.send(event("ended", {}))

    # ------------------------------------------------------------ messages
    def _handle(self, msg) -> None:
        kind = msg[0]
        if kind == "set_track":
            _, track_id, path, duration = msg
            self._teardown()
            self.track_id = track_id
            self.path = path
            self.duration = float(duration)
            self.pos = 0.0
            self.playing = False
            self.ab = None
            with self._eq_lock:
                self.mix = None
            self.applied_mix_seq = 0
        elif kind == "set_mix":
            _, track_id, seq, plan = msg
            if track_id != self.track_id or seq < self.applied_mix_seq:
                return
            self.applied_mix_seq = seq
            with self._eq_lock:
                self.mix = plan
            self._apply_static_mix()
        elif kind == "play":
            rid = msg[1]
            try:
                fields = self._play()
            except EngineError as e:
                self.out.reply_err(rid, e)
                return
            self.out.reply_ok(rid, fields)
            self._position_event()
        elif kind == "pause":
            rid = msg[1]
            if self.path is None:
                self.out.reply_err(rid, EngineError(NO_TRACK, "no track loaded"))
                return
            self._pause()
            self.out.reply_ok(rid, {"position": round3(self.pos)})
            self._position_event()
        elif kind == "pause_quiet":
            was = self.playing
            if self.path is not None:
                self._pause()
            if was:
                self._position_event()
        elif kind == "seek":
            _, rid, t = msg
            if self.path is None:
                self.out.reply_err(rid, EngineError(NO_TRACK, "no track loaded"))
                return
            t = min(max(t, 0.0), self.duration)
            self.pos = t
            if self.playing:
                target = t
                if self.ab is not None and t >= self.ab[1]:
                    target = self.ab[0]
                self._seek(target, flush=True)
            self.out.reply_ok(rid, {"position": round3(t)})
            self.last_emit = 0.0
            self.out.send(event("position", {"t": round3(t), "playing": self.playing}))
            self.last_emit = time.monotonic()
        elif kind == "speed":
            _, rid, f = msg
            self.speed = f
            if self.playing:
                self._seek(self._seconds(), flush=True)
            self.out.reply_ok(rid, {"factor": f})
        elif kind == "loop":
            _, rid, ab = msg
            if self.path is None:
                self.out.reply_err(rid, EngineError(NO_TRACK, "no track loaded"))
                return
            if ab is None:
                self.ab = None
                if self.playing:
                    self._seek(self._seconds(), flush=True)
                self.out.reply_ok(rid, {"loop": None})
                return
            a, b = ab
            dur = self.duration
            a = min(max(a, 0.0), dur)
            b = min(max(b, 0.0), dur)
            if b - a < 0.05:
                self.out.reply_err(rid, EngineError(BAD_REQUEST, "loop needs b > a"))
                return
            self.ab = (a, b)
            t = self._seconds()
            if t < a or t >= b:
                self.pos = a
                t = a
            if self.playing:
                self._seek(t, flush=True)
            self.out.reply_ok(rid, {"loop": {"a": a, "b": b}})

    # ------------------------------------------------------------ actions
    def _play(self) -> dict:
        Gst = _gst()
        if self.path is None:
            raise EngineError(NO_TRACK, "no track loaded")
        if self.pos >= self.duration - 1e-6:
            self.pos = self.ab[0] if self.ab else 0.0
        if self.ab is not None and self.pos >= self.ab[1]:
            self.pos = self.ab[0]
        if self.pipeline is None:
            self._build()
        if not self._seek(self.pos, flush=True):
            # Seeking may fail on odd files; play from where the pipeline is.
            pass
        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            msg = self._bus_error() or "the audio output could not be started"
            self._teardown()
            raise EngineError(NO_AUDIO_DEVICE, f"cannot start playback: {msg}")
        self.playing = True
        return {"position": round3(self.pos)}

    def _pause(self) -> None:
        Gst = _gst()
        if self.playing:
            self._seconds()
        self.playing = False
        if self.pipeline is not None:
            self.pipeline.set_state(Gst.State.PAUSED)

    def _seek(self, t: float, flush: bool) -> bool:
        Gst = _gst()
        if self.pipeline is None:
            return False
        flags = Gst.SeekFlags.ACCURATE
        if flush:
            flags |= Gst.SeekFlags.FLUSH
        start_ns = int(max(0.0, t) * Gst.SECOND)
        if self.ab is not None:
            flags |= Gst.SeekFlags.SEGMENT
            stop_type, stop_ns = Gst.SeekType.SET, int(self.ab[1] * Gst.SECOND)
            if start_ns >= stop_ns:
                start_ns = int(self.ab[0] * Gst.SECOND)
        else:
            # SET to "none" (not SeekType.NONE, which would keep an old loop end).
            stop_type, stop_ns = Gst.SeekType.SET, -1
        return bool(self.pipeline.seek(self.speed, Gst.Format.TIME, flags, Gst.SeekType.SET, start_ns,
                                       stop_type, stop_ns))

    def _build(self) -> None:
        Gst = _gst()
        pb = Gst.ElementFactory.make("playbin3", "chords-player") or Gst.ElementFactory.make("playbin", "chords-player")
        if pb is None:
            raise EngineError(NO_AUDIO_DEVICE, "GStreamer playbin is missing")
        pb.set_property("uri", Gst.filename_to_uri(self.path))
        try:
            pb.set_property("flags", 0x2)  # audio only: never a video window, no subtitles
        except TypeError:
            pass
        sink = Gst.ElementFactory.make(self.sink_factory, "chords-out")
        if sink is None:
            raise EngineError(NO_AUDIO_DEVICE, f"audio output `{self.sink_factory}` is missing")
        if self.sink_factory == "fakesink":
            sink.set_property("sync", True)
        pb.set_property("audio-sink", sink)
        filt = Gst.parse_bin_from_description(
            "audioconvert ! equalizer-nbands name=eq num-bands=%d ! audiopanorama name=pan method=simple "
            "! audioconvert ! scaletempo name=st ! audioconvert" % EQ_BANDS, True)
        with self._eq_lock:
            self.eq = filt.get_by_name("eq")
            self._eq_state = None
        self.pan = filt.get_by_name("pan")
        self.eq.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._eq_probe)
        pb.set_property("audio-filter", filt)
        self.pipeline = pb
        self._apply_static_mix()
        ret = pb.set_state(Gst.State.PAUSED)
        if ret != Gst.StateChangeReturn.FAILURE:
            ret, _cur, _pend = pb.get_state(5 * Gst.SECOND)
        if ret == Gst.StateChangeReturn.FAILURE or ret == Gst.StateChangeReturn.ASYNC:
            msg = self._bus_error() or ("the audio output did not start" if ret == Gst.StateChangeReturn.ASYNC
                                        else "no audio output device")
            self._teardown()
            raise EngineError(NO_AUDIO_DEVICE, f"audio device: {msg}")

    def _bus_error(self) -> str | None:
        Gst = _gst()
        if self.pipeline is None:
            return None
        bus = self.pipeline.get_bus()
        msg = bus.pop_filtered(Gst.MessageType.ERROR)
        if msg is None:
            return None
        err, _ = msg.parse_error()
        return err.message if err is not None else None

    def _teardown(self) -> None:
        if self.pipeline is not None:
            Gst = _gst()
            p = self.pipeline
            self.pipeline = None
            # Never hold the lock across set_state(NULL): that waits for the
            # streaming thread, which may be waiting for the lock in the probe.
            with self._eq_lock:
                self.eq = None
                self._eq_state = None
            self.pan = None
            try:
                p.set_state(Gst.State.NULL)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ mixer
    def _apply_static_mix(self) -> None:
        with self._eq_lock:
            plan = self.mix
            if self.pan is not None:
                self.pan.set_property("panorama", float(plan.pan) if plan is not None else 0.0)
            if self.eq is not None and (plan is None or not plan.time_varying):
                self._set_bands_locked(plan.bands_at(0.0) if plan is not None else None)

    def _set_bands(self, bands) -> None:
        with self._eq_lock:
            self._set_bands_locked(bands)

    def _set_bands_locked(self, bands) -> None:
        """``bands`` = (low_shelf_gain, high_shelf_gain, [(freq, bandwidth, gain)…]) or None.
        The caller holds ``_eq_lock``."""
        eq = self.eq
        if eq is None:
            return
        key = bands
        if key == self._eq_state:
            return
        self._eq_state = key
        low, high, peaks = bands if bands is not None else (0.0, 0.0, ())
        b0 = eq.get_child_by_index(0)
        b0.set_property("freq", 180.0)
        b0.set_property("gain", float(low))
        bl = eq.get_child_by_index(EQ_BANDS - 1)
        bl.set_property("freq", 5000.0)
        bl.set_property("gain", float(high))
        for i in range(1, EQ_BANDS - 1):
            band = eq.get_child_by_index(i)
            if i - 1 < len(peaks):
                f, bw, g = peaks[i - 1]
                band.set_property("freq", float(f))
                band.set_property("bandwidth", float(bw))
                band.set_property("gain", float(g))
            else:
                band.set_property("gain", 0.0)

    def _eq_probe(self, pad, info):
        Gst = _gst()
        plan = self.mix
        if plan is None or not plan.time_varying:
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if buf is None or buf.pts == Gst.CLOCK_TIME_NONE:
            return Gst.PadProbeReturn.OK
        ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        t_ns = buf.pts
        if ev is not None:
            seg = ev.parse_segment()
            st = seg.to_stream_time(Gst.Format.TIME, buf.pts)
            if st != Gst.CLOCK_TIME_NONE and st >= 0:
                t_ns = st
        try:
            bands = plan.bands_at(t_ns / 1e9)
            with self._eq_lock:
                # set_mix may have replaced (or cleared) the plan meanwhile:
                # then its own bands win and this stale result is dropped.
                if self.mix is plan:
                    self._set_bands_locked(bands)
        except Exception:  # noqa: BLE001 - never break the stream
            pass
        return Gst.PadProbeReturn.OK


def _gst():
    from .decode import gst
    return gst()
