"""Command dispatch (port of ``engine.rs``). The stdin loop calls
:meth:`Engine.handle_line`, which never blocks: load/analyse/melody/band run
on a job thread (one at a time), playback on the player thread, a capture on
its own session thread, ``set_mix`` and ``youtube_search`` on short-lived
threads. The tuner (microphone pitch) runs on its own session thread and the
reference tones on the tone thread (started with the first ``play_tone``).

The rhythm trainer runs on the rhythm thread (started with the first
``rhythm_start`` / ``rhythm_preview_hit``).

Mutual exclusion: ``tuner_start`` pauses the song, stops the rhythm and is
``busy`` while Listen or the tuner runs; ``capture_start`` pauses the song,
stops a reference tone and the rhythm and is ``busy`` while the tuner runs;
``play`` stops a reference tone and the rhythm; ``play_tone`` stops the rhythm
and is ``busy`` while Listen runs; ``rhythm_start`` pauses the song, stops a
reference tone and the tuner and is ``busy`` (like ``rhythm_preview_hit``)
while Listen runs. ``quit``/EOF (:meth:`Engine.close`) stop the tuner, the tone
and the rhythm and join their threads.
"""

from __future__ import annotations

import importlib
import inspect
import itertools
import os
import queue
import sys
import threading
import time
from array import array
from dataclasses import dataclass, field

from . import capture, decode, fsutil, mixer, rhythm, tone, tuner, youtube
from .decode import ANALYSIS_RATE, FORMATS
from .player import MAX_SPEED, MIN_SPEED, Player
from .protocol import (BAD_REQUEST, BUSY, CANCELLED, INTERNAL, IO, NO_TRACK, NOT_CAPTURING, UNKNOWN_CMD,
                       BadLine, EngineError, Out, Request, event, parse_request, round3, round_to)

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read_version() -> str:
    raw = fsutil.read_bounded(os.path.join(_REPO_ROOT, "manifest.json"), 64 * 1024)
    if raw:
        try:
            import json
            v = json.loads(raw).get("version")
            if isinstance(v, str) and v.strip():
                return v.strip()
        except (ValueError, AttributeError):
            pass
    return "0.0.0"


#: ``hello.version`` = the plugin version (manifest.json).
VERSION = _read_version()

_next_track_id = itertools.count(1)

CONTINUE = "continue"
QUIT = "quit"

CAPTURE_LEVELS = ("standard", "high", "max")
SHARP_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
FLAT_NAMES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")
MAX_BEATS = 5000
MAX_CHORDS = 5000
MAX_SECTIONS = 5000
MAX_CONCURRENT_SEARCHES = 2


@dataclass
class Track:
    """The loaded track."""

    mono: array
    stereo: array | None
    stereo_rate: int
    duration: float
    sample_rate: int
    channels: int
    audio_path: str
    title: str | None = None
    #: Local files only: the file's genre tag (at most 80 characters), for the Library's style.
    genre: str | None = None
    #: YouTube only: True when ``audio.m4a`` already existed (no download).
    reused: bool | None = None
    #: ``"capture"`` for a Listen recording.
    source: str | None = None
    id: int = field(default_factory=lambda: next(_next_track_id))
    analysis: dict | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    #: The instrument tag track, computed once per track (``Track::get_or_compute_tag``).
    tag: object = None
    tag_done: bool = False

    def stereo_tuple(self):
        return (self.stereo, 2, self.stereo_rate) if self.stereo is not None else None


#: Rate of the neural tagger's input (``tagger.rs`` TAGGER_RATE).
TAGGER_RATE = 32_000


def track_tag(track: Track, cancel: threading.Event):
    """The track's instrument tag track, computed once and cached (port of
    ``Track::get_or_compute_tag``; ``None`` under 12 s).

    With the neural tagger the file is decoded again at 32 kHz and streamed
    into the model, like ``tagger.rs`` resamples the original PCM (the
    analysis copy is only 22 050 Hz, so its top octave would be missing).
    One fallback, never a second model run (agy NM7): when the file cannot
    be read (gone, broken), the analysis copy is tagged instead (neural or
    the hand-made classifier); when the model itself cannot run, the
    hand-made classifier tags the analysis copy directly. A cancel raises
    the analysis' ``Cancelled`` or ``EngineError(cancelled)``."""
    if track.duration < 12.0:
        return None
    with track.lock:
        if track.tag_done:
            return track.tag
    mod = _analysis_module()
    tag = None
    model_failed = False
    if mod.tagger.tagger_kind() == "neural":
        try:
            neural = importlib.import_module(".analysis.tagger_neural", __package__)
        except ImportError:
            neural = None
        if neural is not None:
            blocks = decode.stream_mono(track.audio_path, TAGGER_RATE, track.duration, cancel)
            try:
                tag = neural.tag_blocks(blocks, cancel, int(track.duration * TAGGER_RATE))
                model_failed = tag is None  # the input was fine: the copy would fail the same way
            except EngineError as e:  # the file could not be decoded (a cancel there is Cancelled)
                if e.code == CANCELLED:
                    raise
                print(f"chords engine: tagging from the file failed ({e.message}); using the analysis copy",
                      file=sys.stderr)
            finally:
                blocks.close()
    if cancel.is_set():
        raise EngineError(CANCELLED, "cancelled")
    if tag is None:
        if model_failed:
            tag = mod.tagger.tag_audio_approximate(track.mono, ANALYSIS_RATE, cancel)
        else:
            tag = mod.tagger.tag_audio(track.mono, ANALYSIS_RATE, cancel)
    with track.lock:
        track.tag = tag
        track.tag_done = True
    return tag


def beats_per_bar_of(ts) -> int | None:
    """Beats per bar of an analysis ``time_signature`` (``"5/4"`` → 5);
    ``None`` when missing or malformed."""
    if not isinstance(ts, str):
        return None
    num, sep, den = ts.strip().partition("/")
    if not (sep and num.isascii() and num.isdigit() and den.isascii() and den.isdigit()):
        return None
    n, d = int(num), int(den)
    if not 1 <= n <= 16 or d not in (2, 4, 8, 16):
        return None
    return n


class Job:
    def __init__(self):
        self.cancel = threading.Event()


def progress_sender(out: Out, stage: str):
    """Throttled ``progress`` events for one stage: every 1 % step, and at
    least every 250 ms while the stage reports."""
    state = {"last": -1.0, "t": time.monotonic()}
    lock = threading.Lock()

    def send(f: float) -> None:
        try:
            f = float(f)
        except (TypeError, ValueError):
            return
        if f != f:
            return
        f = min(max(f, 0.0), 1.0)
        with lock:
            last = state["last"]
            if f >= 1.0 and last >= 1.0:
                return
            if f - last >= 0.01 or f >= 1.0 or time.monotonic() - state["t"] >= 0.25:
                state["last"] = f
                state["t"] = time.monotonic()
                out.send(event("progress", {"stage": stage, "fraction": round3(f)}))

    return send


def tagger_kind() -> str:
    """``"neural"`` (EfficientAT on onnxruntime) or ``"approximate"`` (the
    hand-made classifier): the extra ``hello`` field."""
    try:
        return _analysis_module().tagger.tagger_kind()
    except Exception:  # noqa: BLE001 - hello must always answer
        return "approximate"


def _analysis_module():
    try:
        analysis = importlib.import_module(".analysis", __package__)
    except ImportError as e:
        raise EngineError(INTERNAL, f"the analysis module (engine/analysis) is not available: {e}") from None
    return analysis


def _call_filtered(fn, *args, **kwargs):
    """Call ``fn`` with the keyword arguments it accepts (optional extras are
    dropped for an analysis module that does not know them yet)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    params = sig.parameters
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def _analysis_progress(out: Out, default_stage: str):
    senders: dict = {}

    def cb(*args):
        if len(args) >= 2:
            stage, fraction = args[0], args[1]
        elif len(args) == 1:
            stage, fraction = default_stage, args[0]
        else:
            return
        if stage not in ("analyse", "melody", "band"):
            stage = default_stage
        s = senders.get(stage)
        if s is None:
            s = senders[stage] = progress_sender(out, stage)
        s(fraction)

    return cb


def _run_analysis(work):
    """Run an analysis call, mapping its ``Cancelled`` to the ``cancelled`` error."""
    mod = _analysis_module()
    cancelled_cls = getattr(mod, "Cancelled", None)
    try:
        return work(mod)
    except EngineError:
        raise
    except Exception as e:  # noqa: BLE001
        if cancelled_cls is not None and isinstance(e, cancelled_cls):
            raise EngineError(CANCELLED, "cancelled") from None
        raise


class _TunerSession:
    """The running tuner: its control queue and session thread."""

    def __init__(self):
        self.ctl: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        #: A stop has been queued (later stops answer ``stopped: false``).
        self.stopping = False


class _TunerEvents(tuner.TunerSink):
    def __init__(self, out: Out, release=None):
        self.out = out
        #: Frees the tuner slot when the source ends by itself; ``False`` when a
        #: ``tuner_stop``/``quit`` already asked for the stop (no event then).
        self.release = release

    def reading(self, r) -> None:
        self.out.send(event("tuner", r.to_json()))

    def stopped(self, reason: str) -> None:
        if self.release is not None and not self.release():
            return
        self.out.send(event("tuner_stopped", {"reason": reason}))


class Engine:
    def __init__(self, out: Out, backend_factory=None, player: Player | None = None,
                 tuner_backend_factory=None, tone_device_factory=None, rhythm_device_factory=None):
        self.out = out
        self.player = player or Player(out)
        self._track: Track | None = None
        self._track_lock = threading.Lock()
        self._job: Job | None = None
        self._job_lock = threading.Lock()
        # None | ("running", ctl queue) | ("finishing", None)
        self._capture = None
        self._capture_lock = threading.Lock()
        self._capture_job: Job | None = None
        self._capture_job_lock = threading.Lock()
        self._mix_seq = 0
        self._mix_lock = threading.Lock()
        self._mix_cancel: threading.Event | None = None
        self._searches = 0
        self._search_lock = threading.Lock()
        self.backend_factory = backend_factory or (lambda: capture.GstBackend())
        self.tuner_backend_factory = tuner_backend_factory or (lambda: tuner.GstTunerBackend())
        self._tuner: _TunerSession | None = None
        self._tuner_lock = threading.Lock()
        # The tone thread starts with the first play_tone (no output before).
        self.tone_device_factory = tone_device_factory
        self._tone: tone.TonePlayer | None = None
        self._tone_lock = threading.Lock()
        # The rhythm thread starts with the first rhythm_start / preview.
        self.rhythm_device_factory = rhythm_device_factory
        self._rhythm: rhythm.RhythmPlayer | None = None
        self._rhythm_lock = threading.Lock()
        self._closed = False

    # ------------------------------------------------------------ helpers
    def _get_track(self) -> Track | None:
        with self._track_lock:
            return self._track

    def capturing(self) -> bool:
        with self._capture_lock:
            return self._capture is not None

    def _reply(self, rid, fields=None, error: EngineError | None = None) -> None:
        if error is not None:
            self.out.reply_err(rid, error)
        else:
            self.out.reply_ok(rid, fields or {})

    # ------------------------------------------------------------ dispatch
    def handle_line(self, line: str) -> str:
        if not line.strip():
            return CONTINUE
        try:
            req = parse_request(line)
        except BadLine as b:
            self.out.send(b.reply)
            return CONTINUE
        try:
            return self._dispatch(req)
        except EngineError as e:
            self.out.reply_err(req.id, e)
        except Exception as e:  # noqa: BLE001 - one bad command must not end the engine
            self.out.reply_err(req.id, EngineError(INTERNAL, f"internal error in the engine: {e}"))
        return CONTINUE

    def _dispatch(self, req: Request) -> str:
        cmd = req.cmd
        rid = req.id
        if cmd == "hello":
            self._reply(rid, {"version": VERSION, "formats": list(FORMATS), "youtube": True,
                              "tagger": tagger_kind()})
        elif cmd == "load":
            self.start_load(req)
        elif cmd == "melody":
            self.start_melody(req)
        elif cmd == "band":
            self.start_band(req)
        elif cmd in ("analyse", "analyze"):
            self.start_analyse(req)
        elif cmd == "play":
            if self.capturing():
                raise EngineError(BUSY, "a capture is running; stop it before playing")
            # The song replaces a reference tone and the rhythm trainer.
            self.stop_tone_quiet()
            self.stop_rhythm_quiet()
            self.player.send("play", rid)
        elif cmd == "rhythm_start":
            self.start_rhythm(req)
        elif cmd == "rhythm_update":
            u = rhythm.parse_update(req.params)
            rp = self._running_rhythm()
            if rp is None:
                self._reply(rid, {"updated": False})
            else:
                rp.send("update", rid, u)
        elif cmd == "rhythm_stop":
            rp = self._running_rhythm()
            if rp is None:
                self._reply(rid, {"stopped": False})
            else:
                rp.send("stop", rid, "stopped")
        elif cmd == "rhythm_preview_hit":
            p = rhythm.parse_preview(req.params)
            if self.capturing():
                raise EngineError(BUSY, "a capture is running; stop it before previewing a sound")
            self._rhythm_player().send("preview", rid, p)
        elif cmd == "tuner_start":
            self.start_tuner(req)
        elif cmd == "tuner_stop":
            self.tuner_stop(rid)
        elif cmd == "play_tone":
            self.play_tone(req)
        elif cmd == "stop_tone":
            with self._tone_lock:
                tp = self._tone
                if self._closed or tp is None or not tp.is_alive():
                    tp = None
            if tp is None:
                self._reply(rid, {"stopped": False})
            else:
                tp.send("stop", rid)
        elif cmd == "capture_start":
            self.start_capture(req)
        elif cmd in ("capture_stop", "capture_cancel"):
            self.capture_ctl(req)
        elif cmd == "pause":
            self.player.send("pause", rid)
        elif cmd == "seek":
            p = req.f64_param("position")
            if p is None:
                raise EngineError(BAD_REQUEST, "seek needs `position`")
            self.player.send("seek", rid, p)
        elif cmd == "speed":
            f = req.f64_param("factor")
            if f is None or not (MIN_SPEED - 1e-9 <= f <= MAX_SPEED + 1e-9):
                raise EngineError(BAD_REQUEST, f"speed needs `factor` between {MIN_SPEED} and {MAX_SPEED}")
            self.player.send("speed", rid, min(max(f, MIN_SPEED), MAX_SPEED))
        elif cmd == "loop":
            self.player.send("loop", rid, self.loop_params(req))
        elif cmd == "set_mix":
            self.handle_set_mix(req)
        elif cmd == "stems_status":
            t = self._get_track()
            stems = mixer.available_stems(t.audio_path) if t is not None else []
            self._reply(rid, {"available": len(stems) >= 4, "stems": stems})
        elif cmd == "youtube_search":
            self.handle_youtube_search(req)
        elif cmd == "cancel":
            # Set under the slot lock so a finishing job sees it (finish_job).
            with self._job_lock:
                running = self._job is not None
                if running:
                    self._job.cancel.set()
            self._reply(rid, {"cancelled": running})
        elif cmd == "quit":
            with self._tuner_lock, self._tone_lock, self._rhythm_lock:
                self._closed = True
            # Microphone, tone and rhythm outputs are closed (threads joined) before the reply.
            self.stop_tuner(wait=2.0)
            self.shutdown_tone(wait=2.0)
            self.shutdown_rhythm(wait=2.0)
            self._reply(rid, {})
            self.player.send("shutdown")
            return QUIT
        else:
            raise EngineError(UNKNOWN_CMD, f"unknown command `{cmd}`")
        return CONTINUE

    @staticmethod
    def loop_params(req: Request):
        """``{a, b}`` → loop; both missing / null → clear."""
        a, b = req.f64_param("a"), req.f64_param("b")
        if a is not None and b is not None:
            if b > a:
                return (a, b)
            raise EngineError(BAD_REQUEST, "loop needs b > a")
        if a is None and b is None:
            return None
        raise EngineError(BAD_REQUEST, "loop needs both `a` and `b`, or neither")

    # ------------------------------------------------------------ jobs
    def begin_job(self) -> Job:
        """Reserve the single job slot."""
        with self._job_lock:
            if self._job is not None:
                raise EngineError(BUSY, "another load or analyse is running")
            job = Job()
            self._job = job
            return job

    def _job_running(self) -> bool:
        with self._job_lock:
            return self._job is not None

    def finish_job(self, job: Job, result, commit):
        """Finish a job atomically with ``cancel``: a job that was cancelled
        answers ``cancelled`` (and ``commit`` is not run), otherwise ``commit``
        runs; the slot is freed either way. ``result`` is a value or an
        :class:`EngineError`. Returns the reply fields or raises."""
        with self._job_lock:
            try:
                if isinstance(result, EngineError):
                    raise result
                if job.cancel.is_set():
                    raise EngineError(CANCELLED, "cancelled")
                return commit(result)
            finally:
                if self._job is job:
                    self._job = None

    def spawn_job(self, name: str, job: Job, rid, work, commit) -> None:
        """Run ``work(job)`` on a job thread; any failure becomes an error
        reply and the job slot is always released."""

        def run():
            try:
                try:
                    r = work(job)
                except EngineError as e:
                    r = e
                except MemoryError:
                    r = EngineError(INTERNAL, "out of memory in the engine")
                except Exception as e:  # noqa: BLE001 - like the Rust panic guard
                    r = EngineError(INTERNAL, f"internal error in the engine: {type(e).__name__}: {e}")
                try:
                    fields = self.finish_job(job, r, commit)
                except EngineError as e:
                    self.out.reply_err(rid, e)
                    return
                except Exception as e:  # noqa: BLE001
                    self.out.reply_err(rid, EngineError(INTERNAL, f"internal error in the engine: {e}"))
                    return
                self.out.reply_ok(rid, fields)
            finally:
                with self._job_lock:
                    if self._job is job:
                        self._job = None

        try:
            threading.Thread(target=run, name=name, daemon=True).start()
        except RuntimeError as e:
            with self._job_lock:
                if self._job is job:
                    self._job = None
            raise EngineError(INTERNAL, f"thread: {e}") from None

    # ------------------------------------------------------------ load
    def start_load(self, req: Request) -> None:
        path = req.str_param("path")
        url = req.str_param("url")
        dest_dir = req.str_param("dest_dir")
        if path is not None and url is None:
            source = ("file", path)
        elif path is None and url is not None:
            youtube.video_id(url)
            if dest_dir is None:
                raise EngineError(BAD_REQUEST, "a YouTube load needs `dest_dir`")
            if not os.path.isabs(dest_dir):
                raise EngineError(BAD_REQUEST, "`dest_dir` must be an absolute path")
            source = ("youtube", url, fsutil.clean_dir(dest_dir))
        else:
            raise EngineError(BAD_REQUEST, "load needs either `path` or `url`")
        max_seconds = req.f64_param("max_seconds")
        if max_seconds is None:
            max_seconds = decode.DEFAULT_MAX_SECONDS
        if not (60.0 <= max_seconds <= decode.MAX_SECONDS):
            raise EngineError(BAD_REQUEST, "`max_seconds` must be in 60..7200")
        job = self.begin_job()

        def commit(track: Track):
            v = load_reply(track)
            self.install_track(track, v)
            return v

        self.spawn_job("load", job, req.id, lambda j: self.load_job(source, max_seconds, j.cancel), commit)

    def load_job(self, source, max_seconds: float, cancel: threading.Event) -> Track:
        """Download (YouTube) and decode."""
        if source[0] == "file":
            path, yt_title, reused = source[1], None, None
        else:
            _, url, d = source
            dl = youtube.download_with_limit(url, d, max_seconds, cancel, progress_sender(self.out, "download"))
            path, yt_title, reused = dl.path, dl.title, dl.reused
        progress = progress_sender(self.out, "decode")
        dec = decode.decode_file_with_limit(path, max_seconds, cancel, lambda f: progress(0.9 * f))
        if cancel.is_set():
            raise EngineError(CANCELLED, "cancelled")
        progress(1.0)
        try:
            audio_path = os.path.realpath(path, strict=True)
        except OSError:
            audio_path = path
        return Track(mono=dec.mono_22050, stereo=dec.stereo, stereo_rate=dec.stereo_rate,
                     duration=dec.duration, sample_rate=dec.sample_rate, channels=dec.channels,
                     audio_path=audio_path, title=yt_title or dec.title, reused=reused,
                     genre=dec.genre if source[0] == "file" else None)

    def install_track(self, track: Track, v: dict) -> None:
        """Make ``track`` the current one and hand it to the player. Adds the
        optional reply fields (``title``, ``genre``, ``reused``, ``source``) to ``v``."""
        with self._mix_lock:
            if self._mix_cancel is not None:
                self._mix_cancel.set()
                self._mix_cancel = None
        if track.title is not None:
            v["title"] = track.title
        if track.genre is not None:
            v["genre"] = track.genre
        if track.reused is not None:
            v["reused"] = track.reused
        if track.source is not None:
            v["source"] = track.source
        self.player.send("set_track", track.id, track.audio_path, track.duration)
        with self._track_lock:
            self._track = track

    # ------------------------------------------------------------ analysis
    @staticmethod
    def capture_param(req: Request) -> str:
        v = req.params.get("capture")
        if v is None:
            return "max"
        if isinstance(v, str) and v in CAPTURE_LEVELS:
            return v
        raise EngineError(BAD_REQUEST, '`capture` must be "standard", "high", or "max"')

    @staticmethod
    def beats_param(req: Request):
        """Optional ``beats`` (finite, non-negative, bounded; sorted, deduplicated)."""
        v = req.params.get("beats")
        if v is None:
            return None
        if not isinstance(v, list):
            raise EngineError(BAD_REQUEST, "`beats` must be an array of numbers")
        if len(v) > MAX_BEATS:
            raise EngineError(BAD_REQUEST, f"`beats` has too many entries (max {MAX_BEATS})")
        out = []
        for x in v:
            if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x \
                    and x not in (float("inf"), float("-inf")) and x >= 0:
                out.append(float(x))
            else:
                raise EngineError(BAD_REQUEST, "`beats` entries must be non-negative numbers")
        out = sorted(set(out))
        return out

    @staticmethod
    def parse_scale_key(v):
        if not isinstance(v, dict):
            return None
        root, mode = v.get("root"), v.get("mode")
        if not isinstance(root, str) or mode not in ("major", "minor"):
            return None
        if root in SHARP_NAMES or root in FLAT_NAMES:
            return {"root": root, "mode": mode}
        return None

    @classmethod
    def key_param(cls, req: Request):
        v = req.params.get("key")
        if v is None:
            return None
        k = cls.parse_scale_key(v)
        if k is None:
            raise EngineError(BAD_REQUEST, '`key` must be {"root":...,"mode":"major"|"minor"}')
        return k

    @staticmethod
    def parse_chords_value(v):
        if not isinstance(v, list):
            raise EngineError(BAD_REQUEST, "`chords` must be an array")
        if len(v) > MAX_CHORDS:
            raise EngineError(BAD_REQUEST, f"`chords` has too many entries (max {MAX_CHORDS})")
        out = []
        for item in v:
            item = item if isinstance(item, dict) else {}
            s, e, label = _f(item.get("start")), _f(item.get("end")), item.get("label")
            conf = item.get("confidence", 1.0)
            conf = _f(conf) if conf is not None else 1.0
            if s is not None and s >= 0 and e is not None and e >= s and isinstance(label, str) and conf is not None:
                out.append({"start": s, "end": e, "label": label, "confidence": min(max(conf, 0.0), 1.0)})
            else:
                raise EngineError(BAD_REQUEST, "invalid entry in `chords`")
        out.sort(key=lambda c: c["start"])
        return out

    @staticmethod
    def parse_sections_value(v):
        if not isinstance(v, list):
            raise EngineError(BAD_REQUEST, "`sections` must be an array")
        if len(v) > MAX_SECTIONS:
            raise EngineError(BAD_REQUEST, f"`sections` has too many entries (max {MAX_SECTIONS})")
        out = []
        for item in v:
            item = item if isinstance(item, dict) else {}
            s, e, kind = _f(item.get("start")), _f(item.get("end")), item.get("kind")
            if s is not None and s >= 0 and e is not None and e >= s and kind in ("solo", "speech", "rhythm"):
                out.append({"start": s, "end": e, "kind": kind})
            else:
                raise EngineError(BAD_REQUEST, "invalid entry in `sections`")
        return out

    @staticmethod
    def tuning_param(req: Request):
        v = req.params.get("tuning_cents")
        if v is None:
            return None
        x = _f(v)
        if x is None or not (-50.0 <= x <= 50.0):
            raise EngineError(BAD_REQUEST, "`tuning_cents` must be in -50..50")
        return x

    def _cached(self, track: Track):
        with track.lock:
            return track.analysis

    def start_analyse(self, req: Request) -> None:
        level = self.capture_param(req)
        # A running load/analyse comes first: the track may be replaced.
        if self._job_running():
            raise EngineError(BUSY, "another load or analyse is running")
        track = self._get_track()
        if track is None:
            raise EngineError(NO_TRACK, "no track loaded")
        cached = self._cached(track)
        if cached is not None:
            mel = cached.get("melody") if isinstance(cached.get("melody"), dict) else {}
            cached_level = mel.get("capture") if mel.get("capture") in CAPTURE_LEVELS else "max"
            if cached_level == level:
                self._reply(req.id, cached)
                return
        job = self.begin_job()

        def work(j: Job):
            def call(mod):
                return _call_filtered(mod.analyse, track.mono, ANALYSIS_RATE, stereo=track.stereo_tuple(),
                                      cancel=j.cancel, progress=_analysis_progress(self.out, "analyse"),
                                      capture_level=level, tag_provider=lambda: track_tag(track, j.cancel))
            a = _run_analysis(call)
            if not isinstance(a, dict):
                raise EngineError(INTERNAL, "the analysis returned no result")
            mel = a.get("melody")
            if isinstance(mel, dict) and "capture" not in mel:
                mel["capture"] = level
            return a

        def commit(a):
            with track.lock:
                track.analysis = a
            return a

        self.spawn_job("analyse", job, req.id, work, commit)

    def start_melody(self, req: Request) -> None:
        req_beats = self.beats_param(req)
        req_key = self.key_param(req)
        level = self.capture_param(req)
        if self._job_running():
            raise EngineError(BUSY, "another load or analyse is running")
        track = self._get_track()
        if track is None:
            raise EngineError(NO_TRACK, "no track loaded")
        cached = self._cached(track) or {}
        cached_beats = _float_list(cached.get("beats"))
        cached_key = self.parse_scale_key(cached.get("key"))
        # Sections in the track's detected metre (4 when unknown).
        beats_per_bar = beats_per_bar_of(cached.get("time_signature")) or 4
        beats = req_beats if req_beats is not None else cached_beats
        key = req_key if req_key is not None else cached_key
        job = self.begin_job()

        def work(j: Job):
            def call(mod):
                return _call_filtered(mod.analyse_melody, track.mono, ANALYSIS_RATE, beats=beats, key=key,
                                      cancel=j.cancel, progress=_analysis_progress(self.out, "melody"),
                                      stereo=track.stereo_tuple(), capture_level=level,
                                      tag_provider=lambda: track_tag(track, j.cancel),
                                      beats_per_bar=beats_per_bar)
            m = _run_analysis(call)
            if not isinstance(m, dict):
                raise EngineError(INTERNAL, "the melody step returned no result")
            m.setdefault("capture", level)
            return m

        def commit(m):
            with track.lock:
                if track.analysis is not None:
                    track.analysis["melody"] = m
            return m

        self.spawn_job("melody", job, req.id, work, commit)

    def start_band(self, req: Request) -> None:
        req_beats = self.beats_param(req)
        req_chords = self.parse_chords_value(req.params["chords"]) if req.params.get("chords") is not None else None
        req_sections = (self.parse_sections_value(req.params["sections"])
                        if req.params.get("sections") is not None else None)
        req_tuning = self.tuning_param(req)
        if self._job_running():
            raise EngineError(BUSY, "another load or analyse is running")
        track = self._get_track()
        if track is None:
            raise EngineError(NO_TRACK, "no track loaded")
        cached = self._cached(track) or {}
        cached_beats = _float_list(cached.get("beats"))
        cached_chords = _try(lambda: self.parse_chords_value(cached.get("chords")))
        mel = cached.get("melody") if isinstance(cached.get("melody"), dict) else {}
        cached_sections = _try(lambda: self.parse_sections_value(mel.get("sections")))
        ct = _f(cached.get("tuning_cents"))
        beats = req_beats if req_beats is not None else cached_beats
        chords = req_chords if req_chords is not None else cached_chords
        sections = req_sections if req_sections is not None else cached_sections
        tuning = req_tuning if req_tuning is not None else ct
        job = self.begin_job()

        def work(j: Job):
            def call(mod):
                return _call_filtered(mod.analyse_band, track.mono, ANALYSIS_RATE, beats=beats, cancel=j.cancel,
                                      progress=_analysis_progress(self.out, "band"), chords=chords,
                                      sections=sections, tuning_cents=tuning, stereo=track.stereo_tuple(),
                                      tag_provider=lambda: track_tag(track, j.cancel))
            b = _run_analysis(call)
            if not isinstance(b, dict):
                raise EngineError(INTERNAL, "the band step returned no result")
            return b

        def commit(b):
            with track.lock:
                if track.analysis is not None:
                    track.analysis["band"] = b
            return b

        self.spawn_job("band", job, req.id, work, commit)

    # ------------------------------------------------------------ mixer
    def handle_set_mix(self, req: Request) -> None:
        """Per-instrument mutes for playback. A newer ``set_mix`` (or a new
        track) supersedes one still being prepared."""
        track = self._get_track()
        if track is None:
            raise EngineError(NO_TRACK, "no track loaded")
        raw = req.params.get("muted")
        if raw is None:
            raw = []
        if not isinstance(raw, list):
            raise EngineError(BAD_REQUEST, "`muted` must be an array of strings")
        if not all(isinstance(x, str) for x in raw):
            raise EngineError(BAD_REQUEST, "`muted` entries must be instrument strings")
        muted = mixer.normalise_muted(raw)
        cancel = threading.Event()
        with self._mix_lock:
            self._mix_seq += 1
            seq = self._mix_seq
            if self._mix_cancel is not None:
                self._mix_cancel.set()
            self._mix_cancel = cancel
        analysis = self._cached(track)
        rid = req.id

        def run():
            try:
                plan = mixer.build_plan(muted, track.sample_rate, analysis, track.audio_path, track.stereo,
                                        track.stereo_rate, cancel)
            except Exception as e:  # noqa: BLE001
                self.out.reply_err(rid, EngineError(INTERNAL, f"mixer: {e}"))
                return
            with self._mix_lock:
                stale = seq != self._mix_seq or cancel.is_set()
            if stale:
                self._reply(rid, {"muted": muted, "superseded": True})
                return
            self.player.send("set_mix", track.id, seq, plan)
            self._reply(rid, {"muted": muted, "mode": "dsp"})

        try:
            threading.Thread(target=run, name="mixer", daemon=True).start()
        except RuntimeError as e:
            raise EngineError(INTERNAL, f"mixer thread: {e}") from None

    # ------------------------------------------------------------ search
    def handle_youtube_search(self, req: Request) -> None:
        """Search YouTube for importable videos (off the stdin loop, outside the job slot)."""
        query = req.str_param("query")
        query = query.strip() if query is not None else ""
        if not query:
            raise EngineError(BAD_REQUEST, "youtube_search needs a non-empty `query`")
        limit_f = req.f64_param("limit")
        limit = int(min(max(limit_f, 1.0), 12.0)) if limit_f is not None else 6
        max_seconds = req.f64_param("max_seconds")
        if max_seconds is None:
            max_seconds = decode.DEFAULT_MAX_SECONDS
        with self._search_lock:
            if self._searches >= MAX_CONCURRENT_SEARCHES:
                raise EngineError(BUSY, "too many concurrent YouTube searches")
            self._searches += 1
        rid = req.id

        def run():
            try:
                videos = youtube.search(query, limit, max_seconds)
                self._reply(rid, {"videos": [v.to_json() for v in videos]})
            except EngineError as e:
                self.out.reply_err(rid, e)
            except Exception as e:  # noqa: BLE001
                self.out.reply_err(rid, EngineError(INTERNAL, f"search: {e}"))
            finally:
                with self._search_lock:
                    self._searches -= 1

        try:
            threading.Thread(target=run, name="yt-search", daemon=True).start()
        except RuntimeError as e:
            with self._search_lock:
                self._searches -= 1
            raise EngineError(INTERNAL, f"search thread: {e}") from None

    # ------------------------------------------------------------ capture
    def start_capture(self, req: Request) -> None:
        d = req.str_param("dest_dir")
        if d is None:
            raise EngineError(BAD_REQUEST, "capture_start needs `dest_dir`")
        if not os.path.isabs(d):
            raise EngineError(BAD_REQUEST, "`dest_dir` must be an absolute path")
        max_seconds = req.f64_param("max_seconds")
        if max_seconds is None:
            max_seconds = capture.DEFAULT_CAPTURE_SECONDS
        if not (1.0 <= max_seconds <= capture.MAX_CAPTURE_SECONDS):
            raise EngineError(BAD_REQUEST, "`max_seconds` must be in 1..7200")
        sos = req.params.get("stop_on_silence")
        if sos is None:
            stop_on_silence = True
        elif isinstance(sos, bool):
            stop_on_silence = sos
        else:
            raise EngineError(BAD_REQUEST, "`stop_on_silence` must be true or false")
        if self.tuner_active():
            raise EngineError(BUSY, "the tuner is running; stop it before listening")
        d = fsutil.clean_dir(d)
        fsutil.ensure_real_dir(d)
        ctl: queue.Queue = queue.Queue()
        with self._capture_lock:
            if self._capture is not None:
                raise EngineError(BUSY, "a capture is already running")
            self._capture = ("running", ctl)
        # Our own playback (song, reference tone, rhythm) must not end up in the recording.
        self.player.send("pause_quiet")
        self.stop_tone_quiet()
        self.stop_rhythm_quiet()
        sink = _CaptureSink(self, d)
        rid = req.id
        factory = self.backend_factory

        def run():
            replied = False
            try:
                backend = factory()
                blocks: queue.Queue = queue.Queue(maxsize=512)  # ~10 s of 48 kHz blocks of 1024 frames
                try:
                    try:
                        f = capture.validate_format(backend.start(blocks))
                        # The spool before the ``ok``: a full disk or a vanished
                        # folder is the start's error, never a running pipeline
                        # without a session (agy NM5).
                        spool = capture.PcmSpool(d, f.channels, f.rate)
                    except BaseException:
                        capture.stop_backend(backend)  # idempotent; also after a half-done start
                        raise
                except EngineError as e:
                    replied = True
                    sink.fail_pending(ctl, e.message)
                    self.out.reply_err(rid, e)
                    return
                replied = True
                try:
                    self._reply(rid, {"rate": f.rate, "channels": f.channels})
                except BaseException:
                    capture.stop_backend(backend)
                    spool.discard()
                    raise
                # From here run_session owns backend + spool and always stops/releases both.
                capture.run_session(backend, blocks, f, max_seconds, stop_on_silence, ctl, sink, spool=spool)
            except Exception as e:  # noqa: BLE001 - like the Rust panic guard
                msg = "internal error in the capture"
                sink.fail_pending(ctl, msg)
                if not replied:
                    self.out.reply_err(rid, EngineError(INTERNAL, f"{msg}: {e}"))

        try:
            threading.Thread(target=run, name="capture", daemon=True).start()
        except RuntimeError as e:
            with self._capture_lock:
                self._capture = None
            raise EngineError(INTERNAL, f"thread: {e}") from None

    def capture_ctl(self, req: Request) -> None:
        """``capture_stop`` / ``capture_cancel``. Every request gets exactly one
        reply: from here (errors) or from the capture thread. A stop reserves the
        job slot, so saving never races a load or analyse."""
        stop = req.cmd == "capture_stop"
        with self._capture_lock:
            cap = self._capture
            if cap is None:
                raise EngineError(NOT_CAPTURING, "no capture is running")
            if cap[0] == "finishing":
                raise EngineError(BUSY, "the capture is being stopped")
            ctl = cap[1]
            if stop:
                job = self.begin_job()
                with self._capture_job_lock:
                    self._capture_job = job
            ctl.put(("stop" if stop else "cancel", req.id))
            self._capture = ("finishing", None)

    def release_capture_job(self) -> None:
        """Free the job slot that ``capture_stop`` reserved (if any)."""
        with self._capture_job_lock:
            job, self._capture_job = self._capture_job, None
        if job is not None:
            with self._job_lock:
                if self._job is job:
                    self._job = None

    def clear_capture(self) -> None:
        with self._capture_lock:
            self._capture = None

    # ------------------------------------------------------------ tuner
    def tuner_active(self) -> bool:
        with self._tuner_lock:
            return self._tuner is not None

    def start_tuner(self, req: Request) -> None:
        """``tuner_start``: the microphone's pitch as ``tuner`` events. The
        reply (``{"rate", "a4_hz"}`` or an error) comes from the session
        thread once the microphone stream runs, before any event."""
        a4 = req.f64_param("a4_hz")
        if a4 is None:
            a4 = tuner.DEFAULT_A4_HZ
        if not (tuner.MIN_A4_HZ <= a4 <= tuner.MAX_A4_HZ):
            raise EngineError(BAD_REQUEST, "`a4_hz` must be in 415..466")
        min_hz = req.f64_param("min_hz")
        if min_hz is None:
            min_hz = tuner.MIN_HZ
        max_hz = req.f64_param("max_hz")
        if max_hz is None:
            max_hz = tuner.MAX_HZ
        if not (tuner.MIN_HZ <= min_hz <= tuner.MAX_HZ) or not (tuner.MIN_HZ <= max_hz <= tuner.MAX_HZ) or min_hz + 1.0 > max_hz:
            raise EngineError(BAD_REQUEST, "`min_hz` and `max_hz` must be in 28..1400 with min_hz < max_hz")
        if self.capturing():
            raise EngineError(BUSY, "a capture is running; stop it before tuning")
        sess = _TunerSession()
        for attempt in (0, 1):
            with self._tuner_lock:
                if self._closed:
                    raise EngineError(BUSY, "the engine is shutting down")
                old = self._tuner
                if old is None:
                    self._tuner = sess
                    break
                ending = attempt == 0 and old.stopping and old.thread is not None
            if not ending or old.thread is threading.current_thread():
                raise EngineError(BUSY, "the tuner is already running")
            # A stopping session frees the slot within moments: wait for it.
            old.thread.join(2.0)
        # The song and the rhythm must not play into the microphone.
        self.player.send("pause_quiet")
        self.stop_rhythm_quiet()
        rid = req.id
        factory = self.tuner_backend_factory
        sink = _TunerEvents(self.out, lambda: self._release_ended_tuner(sess))

        def run():
            stop_msg = None
            ran = False
            try:
                backend = factory()
                blocks: queue.Queue = queue.Queue(maxsize=64)
                try:
                    f = capture.validate_format(backend.start(blocks))
                except BaseException:
                    capture.stop_backend(backend)
                    raise
                ran = True
                try:
                    self._reply(rid, {"rate": f.rate, "a4_hz": a4})
                except BaseException:
                    capture.stop_backend(backend)
                    raise
                stop_msg = tuner.run_session(backend, blocks, f, a4, sess.ctl, sink, min_hz=min_hz, max_hz=max_hz)
            except EngineError as e:
                if not ran:
                    # Slot first: a client retrying at once must not see `busy`.
                    self._free_tuner_slot(sess)
                    self.out.reply_err(rid, e)
            except Exception as e:  # noqa: BLE001 - like the Rust panic guard
                if ran:
                    sink.stopped(tuner.ERROR_REASON)
                else:
                    self._free_tuner_slot(sess)
                    self.out.reply_err(rid, EngineError(INTERNAL, f"internal error in the tuner: {e}"))
            finally:
                self._end_tuner(sess, stop_msg, ran)

        t = threading.Thread(target=run, name="tuner", daemon=True)
        sess.thread = t
        try:
            t.start()
        except RuntimeError as e:
            with self._tuner_lock:
                if self._tuner is sess:
                    self._tuner = None
            raise EngineError(INTERNAL, f"thread: {e}") from None

    def _free_tuner_slot(self, sess: _TunerSession) -> None:
        with self._tuner_lock:
            if self._tuner is sess:
                self._tuner = None

    def _release_ended_tuner(self, sess: _TunerSession) -> bool:
        """The source ended by itself (the microphone is already closed): free
        the slot before ``tuner_stopped`` goes out. ``False`` (no event) when a
        ``tuner_stop``/``quit`` asked for the stop first; that stop is answered
        ``stopped: true`` by :meth:`_end_tuner`."""
        with self._tuner_lock:
            if sess.stopping:
                return False
            sess.stopping = True  # later stops: nothing is running any more
            if self._tuner is sess:
                self._tuner = None
            return True

    def _end_tuner(self, sess: _TunerSession, stop_msg, ran: bool) -> None:
        """Free the tuner slot, then answer the stop that ended the session and
        one queued while the source ended by itself (``stopped: true`` once the
        microphone ran and is closed now, ``false`` when it never started)."""
        with self._tuner_lock:
            if self._tuner is sess:
                self._tuner = None
            left = []
            while True:
                try:
                    left.append(sess.ctl.get_nowait())
                except queue.Empty:
                    break
        if stop_msg is not None and stop_msg[1] is not None:
            self._reply(stop_msg[1], {"stopped": ran})
        # Only the first stop is queued (``sess.stopping``): one left over was
        # asked for before the source ended, and the microphone is closed now.
        for m in left:
            if m[1] is not None:
                self._reply(m[1], {"stopped": ran})

    def tuner_stop(self, rid) -> None:
        """``tuner_stop`` (idempotent): ``{"stopped": true}`` once the
        microphone is closed, ``false`` when no tuner was running. A stop
        while another one is still pending (the session holds the slot until
        its microphone is closed) is answered with that one, by
        :meth:`_end_tuner`, never early."""
        with self._tuner_lock:
            sess = self._tuner
            if sess is not None:
                sess.stopping = True
                sess.ctl.put(("stop", rid))
                return
        self._reply(rid, {"stopped": False})

    def stop_tuner(self, wait: float = 2.0) -> None:
        """Stop the tuner (no reply) and wait for its thread."""
        with self._tuner_lock:
            sess = self._tuner
            if sess is not None and not sess.stopping:
                sess.stopping = True
                sess.ctl.put(("stop", None))
        if sess is not None and sess.thread is not None and sess.thread is not threading.current_thread():
            sess.thread.join(wait)

    # ------------------------------------------------------------ reference tone
    def play_tone(self, req: Request) -> None:
        hz = req.f64_param("hz")
        if hz is None or not (tone.MIN_HZ <= hz <= tone.MAX_HZ):
            raise EngineError(BAD_REQUEST, "play_tone needs `hz` in 25..2000")
        inst = req.params.get("instrument")
        if inst is None:
            inst = "guitar"
        if not isinstance(inst, str) or inst not in tone.INSTRUMENTS:
            raise EngineError(BAD_REQUEST, '`instrument` must be "guitar", "violin", "bass" or "ukulele"')
        duration = req.f64_param("duration")
        if duration is None:
            duration = tone.DEFAULT_DURATION
        if not (tone.MIN_DURATION <= duration <= tone.MAX_DURATION):
            raise EngineError(BAD_REQUEST, "`duration` must be in 0.2..5")
        if self.capturing():
            raise EngineError(BUSY, "a capture is running; stop it before playing a tone")
        tp = self._tone_player()
        # A reference tone replaces the rhythm trainer.
        self.stop_rhythm_quiet()
        tp.send("play", req.id, tone.ToneRequest(hz, inst, duration))

    def _tone_player(self) -> tone.TonePlayer:
        with self._tone_lock:
            if self._closed:
                raise EngineError(BUSY, "the engine is shutting down")
            if self._tone is None or not self._tone.is_alive():
                self._tone = tone.TonePlayer(self.out, self.tone_device_factory)
            return self._tone

    def stop_tone_quiet(self) -> None:
        """Stop a reference tone (10 ms fade), without a reply."""
        with self._tone_lock:
            tp = self._tone
        if tp is not None:
            tp.send("stop", None)

    def shutdown_tone(self, wait: float = 2.0) -> None:
        with self._tone_lock:
            tp = self._tone
        if tp is not None:
            tp.shutdown(wait)

    # ------------------------------------------------------------ rhythm trainer
    def start_rhythm(self, req: Request) -> None:
        """``rhythm_start``: the reply (``{"bpm", "total_steps", ...}`` or an
        error) comes from the rhythm thread once the pattern runs."""
        cfg = rhythm.parse_start(req.params)
        if self.capturing():
            raise EngineError(BUSY, "a capture is running; stop it before starting the rhythm")
        rp = self._rhythm_player()
        # The rhythm replaces the song, a reference tone and the tuner.
        self.player.send("pause_quiet")
        self.stop_tone_quiet()
        self.stop_tuner(wait=2.0)
        rp.send("start", req.id, cfg)

    def _rhythm_player(self) -> rhythm.RhythmPlayer:
        with self._rhythm_lock:
            if self._closed:
                raise EngineError(BUSY, "the engine is shutting down")
            if self._rhythm is None or not self._rhythm.is_alive():
                self._rhythm = rhythm.RhythmPlayer(self.out, self.rhythm_device_factory)
            return self._rhythm

    def _running_rhythm(self) -> rhythm.RhythmPlayer | None:
        with self._rhythm_lock:
            rp = self._rhythm
            if self._closed or rp is None or not rp.is_alive():
                return None
            return rp

    def stop_rhythm_quiet(self, reason: str = "replaced") -> None:
        """Stop the rhythm trainer (10 ms fade), without a reply; a running
        pattern still sends ``rhythm_stopped`` with ``reason``."""
        rp = self._running_rhythm()
        if rp is not None:
            rp.send("stop", None, reason)

    def shutdown_rhythm(self, wait: float = 2.0) -> None:
        with self._rhythm_lock:
            rp = self._rhythm
        if rp is not None:
            rp.shutdown(wait)

    def close(self, wait: float = 2.0) -> None:
        """Quit / stdin EOF: stop the tuner, the tone and the rhythm and close
        the player (idempotent)."""
        with self._tuner_lock, self._tone_lock, self._rhythm_lock:
            self._closed = True
        self.stop_tuner(wait)
        self.shutdown_tone(wait)
        self.shutdown_rhythm(wait)
        try:
            self.player.shutdown(wait)
        except Exception:  # noqa: BLE001
            pass


class _CaptureSink(capture.SessionSink):
    """Reports of a capture session → protocol."""

    def __init__(self, engine: Engine, dest_dir: str):
        self.engine = engine
        self.out = engine.out
        self.dest_dir = dest_dir

    def fail_pending(self, ctl: queue.Queue, why: str) -> None:
        """The capture ended without a session (start failed or crashed): free
        the slots and answer every queued stop/cancel."""
        self.engine.clear_capture()
        self.engine.release_capture_job()
        while True:
            try:
                _kind, rid = ctl.get_nowait()
            except queue.Empty:
                break
            self.out.reply_err(rid, EngineError(NOT_CAPTURING, f"the capture did not run: {why}"))

    def prepare(self, pcm, f: capture.Format, cancel: threading.Event | None = None) -> tuple[Track, str]:
        """Write the recording to a temp WAV next to ``audio.wav`` and decode
        it. ``pcm`` is a :class:`capture.Spooled` (the engine's sessions) or an
        ``array``. Returns ``(track, temp path)``: the temp is renamed into
        place under the job slot in :meth:`finished`, so a cancelled stop
        leaves no ``audio.wav``."""
        target = os.path.join(fsutil.clean_dir(self.dest_dir), capture.AUDIO_FILE)
        if isinstance(pcm, capture.Spooled):
            try:
                fd, tmp = capture.save_spooled(self.dest_dir, pcm, f.rate, cancel)
            finally:
                pcm.discard()  # the raw spool is not needed any more
            os.close(fd)
        else:
            channels = f.channels
            if channels > 2:  # at most two channels for playback
                st = array("f")
                for i in range(0, len(pcm) - channels + 1, channels):
                    st.append(pcm[i])
                    st.append(pcm[i + 1])
                pcm, channels = st, 2
            data = capture.wav_bytes(pcm, channels, f.rate)
            del pcm
            fd, tmp = fsutil.create_temp(target)
            try:
                fsutil.write_all(fd, data)
                os.fsync(fd)
            except OSError as e:
                os.close(fd)
                fsutil.discard(tmp)
                raise EngineError(IO, f"write error: {e.strerror or e}") from None
            os.close(fd)
            del data
        try:
            dec = decode.decode_file_with_limit(tmp, decode.MAX_SECONDS, cancel)
            if cancel is not None and cancel.is_set():
                raise EngineError(CANCELLED, "cancelled")
        except BaseException:
            fsutil.discard(tmp)
            raise
        track = Track(mono=dec.mono_22050, stereo=dec.stereo, stereo_rate=dec.stereo_rate, duration=dec.duration,
                      sample_rate=dec.sample_rate, channels=dec.channels, audio_path=target, source="capture")
        return track, tmp

    def level(self, seconds, rms, silent) -> None:
        self.out.send(event("capture", {"seconds": round_to(seconds, 100.0),
                                        "level_rms": round_to(rms, 10000.0), "silent": silent}))

    def auto_stopped(self, reason, seconds) -> None:
        self.out.send(event("capture_stopped", {"reason": reason, "seconds": round_to(seconds, 100.0)}))

    def finished(self, rid, result) -> None:
        eng = self.engine
        if not isinstance(result, EngineError):
            pcm, f = result
            result = None
            with eng._capture_job_lock:
                pending = eng._capture_job
            try:
                result = self.prepare(pcm, f, pending.cancel if pending is not None else None)
            except EngineError as e:
                result = e
            except Exception as e:  # noqa: BLE001
                result = EngineError(INTERNAL, f"internal error while saving: {e}")
            finally:
                if isinstance(pcm, capture.Spooled):
                    pcm.discard()
                del pcm
        with eng._capture_job_lock:
            job, eng._capture_job = eng._capture_job, None

        committed = []

        def commit(prepared):
            track, tmp = prepared
            fsutil.commit(tmp, track.audio_path)
            committed.append(tmp)
            v = load_reply(track)
            eng.install_track(track, v)
            return v

        # Commit under the job slot (a `cancel` during saving wins).
        try:
            if job is not None:
                fields = eng.finish_job(job, result, commit)
            else:
                if isinstance(result, EngineError):
                    raise result
                fields = commit(result)
        except EngineError as e:
            if not isinstance(result, EngineError) and not committed:
                fsutil.discard(result[1])  # cancelled at the last moment: no audio.wav
            eng.clear_capture()
            self.out.reply_err(rid, e)
            return
        eng.clear_capture()
        self.out.reply_ok(rid, fields)

    def cancelled(self, rid) -> None:
        self.engine.release_capture_job()
        self.engine.clear_capture()
        self.out.reply_ok(rid, {"cancelled": True})


def load_reply(track: Track) -> dict:
    return {"duration": round3(track.duration), "sample_rate": track.sample_rate,
            "channels": track.channels, "audio_path": track.audio_path}


def _f(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        if x == x and x not in (float("inf"), float("-inf")):
            return x
    return None


def _float_list(v):
    if not isinstance(v, list):
        return None
    out = []
    for x in v:
        fx = _f(x)
        if fx is None:
            return None
        out.append(fx)
    return out


def _try(fn):
    try:
        return fn()
    except EngineError:
        return None
