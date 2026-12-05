"""The one place the window meets the core (`chords.*`, port of packages/maprisma_chords_core),
plus the engine process client the window uses. Port of core_bridge.dart.

Everything of the core is re-exported here (`from ui.core_bridge import Song, tr, ...`), as the
Dart file exports maprisma_chords_core. On top of it:

- `naming_of`, `line_has_lyrics`, `song_has_lyrics` (as in core_bridge.dart);
- `EngineClient`: the engine subprocess (`/usr/bin/python3 -I <plugin>/engine/main.py`) speaking the
  JSON-lines protocol of maprisma-chords/engine/README.md. Requests carry ids; a reader thread
  hands the lines to the GLib/asyncio main loop (`loop.call_soon_threadsafe`, a GLib idle source
  under `gi.events`) through one drain callback at a time, rhythm ticks coalesced; replies resolve asyncio futures; events go to `events` listeners. A crashed
  engine fails what was waiting and sends `EngineExitedEvent`; the next request starts a new one.
- `SyncEngine`: the same engine seen from a worker thread (blocking calls), for core functions
  that take an engine (`SongLibrary.reanalyse`).
"""
from __future__ import annotations

import asyncio
import inspect
import enum
import importlib
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

# --- the core, re-exported -------------------------------------------------------------------
_CORE_MODULES = (
    "chords.files", "chords.theory", "chords.song", "chords.shapes", "chords.simplifier", "chords.formats",
    "chords.tab", "chords.melody", "chords.band", "chords.styles", "chords.tuner", "chords.library", "chords.paths",
    "chords.rhythm", "chords.engine", "chords.line_splitter", "chords.i18n", "chords.ai.sanitize", "chords.ai.prompts",
    "chords.ai.ask_ai", "chords.ai",
)
MISSING_CORE: list[str] = []
for _name in _CORE_MODULES:
    try:
        _mod = importlib.import_module(_name)
    except ImportError:
        MISSING_CORE.append(_name)
        continue
    _public = getattr(_mod, "__all__", None) or [n for n in vars(_mod) if not n.startswith("_")]
    for _n in _public:
        if _n in ("annotations",):
            continue
        _v = getattr(_mod, _n, None)
        if isinstance(_v, type(sys)):
            continue  # modules imported by the core module are not exports
        globals().setdefault(_n, _v)
del _name

# --- meter and rhythm trainer (named, so the window's contract with the core is explicit) ---------
if "chords.song" not in MISSING_CORE:
    from chords.song import TimeSignature, downbeat_phase_from_chords  # noqa: E402,F401
if "chords.rhythm" not in MISSING_CORE:
    from chords.rhythm import (  # noqa: E402,F401
        BUILT_IN_RHYTHM_PRESETS, CURATED_WEB_RHYTHM_PACKS, MAX_RHYTHM_DOWNLOAD_BYTES, RHYTHM_KITS,
        RhythmError, RhythmKit, RhythmLibrary, RhythmPreset, RhythmSource, RhythmStep, StrumStroke,
        WebRhythmPack, export_pack_json, export_preset_json, extract_rhythm_preset,
        fetch_rhythm_presets_from_url, parse_rhythm_import_json,
    )
if "chords.engine" not in MISSING_CORE:
    from chords.engine import (  # noqa: E402,F401
        RhythmStoppedEvent, RhythmTickEvent, rhythm_preview_hit_params, rhythm_start_params,
        rhythm_update_params,
    )

# --- i18n (chords.i18n; a stand-in while it is missing) -----------------------------------------
if "tr" not in globals():
    LANGUAGE_NAMES = {"en": "English", "de": "Deutsch", "fr": "Français", "es": "Español", "it": "Italiano",
                      "pt": "Português", "nl": "Nederlands", "pl": "Polski"}
    language_names = LANGUAGE_NAMES
    current_language = "en"

    def system_language(environment=None) -> str:
        env = os.environ if environment is None else environment
        for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
            value = env.get(key) or ""
            if value:
                import re
                code = re.split(r"[_ .@-]", value)[0].lower()
                return code if code in LANGUAGE_NAMES else "en"
        return "en"

    def configure_language(setting=None, environment=None) -> None:
        global current_language
        current_language = setting if setting in LANGUAGE_NAMES else system_language(environment)

    def tr(english: str, *_a, **_k) -> str:
        return english

if "trf" not in globals():
    import re as _re

    def trf(english: str, values) -> str:
        text = tr(english)
        vals = list(values)

        def fill(m):
            i = int(m.group(1))
            return str(vals[i]) if i < len(vals) else m.group(0)
        return _re.sub(r"\{(\d+)\}", fill, text)

def current_lang() -> str:
    """The interface language in effect (chords.i18n.language(), read live)."""
    mod = sys.modules.get("chords.i18n")
    fn = getattr(mod, "language", None) if mod is not None else None
    if callable(fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            pass
    return globals().get("current_language", "en")


if "language_names" not in globals():
    language_names = globals().get("LANGUAGE_NAMES") or globals().get("LANGUAGES")


# --- small helpers of core_bridge.dart ---------------------------------------------------------
def naming_of(setting):
    """Settings › Note names (`letters`, `solfege`, `german`) as the core's naming."""
    naming = globals().get("NoteNaming")
    if naming is None:
        return setting or "letters"
    if setting == "german":
        return naming.german
    if setting == "solfege":
        return naming.solfege
    return naming.standard


def line_has_lyrics(line) -> bool:
    """Whether a line has words (not only chords)."""
    return not getattr(line, "is_comment", False) and bool((getattr(line, "lyrics", "") or "").strip())


def song_has_lyrics(song) -> bool:
    return any(line_has_lyrics(l) for x in song.sections for l in x.lines)


# --- engine data (chords.engine; stand-ins while it is missing) -----------------------------------
if "EngineError" not in globals():
    class EngineError(Exception):
        def __init__(self, code: str, message: str = ""):
            super().__init__(f"EngineError({code}): {message}")
            self.code = code
            self.message = message

if "EngineProgressStage" not in globals():
    class EngineProgressStage(enum.Enum):
        download = "download"
        decode = "decode"
        analyse = "analyse"
        melody = "melody"
        band = "band"

if "ProgressEvent" not in globals():
    @dataclass(frozen=True)
    class ProgressEvent:
        stage: object
        fraction: float

    @dataclass(frozen=True)
    class PositionEvent:
        t: float
        playing: bool

    @dataclass(frozen=True)
    class CaptureEvent:
        seconds: float
        level: float
        silent: bool

    @dataclass(frozen=True)
    class CaptureStoppedEvent:
        reason: str
        seconds: float

    @dataclass(frozen=True)
    class EngineExitedEvent:
        code: int

_EVENT_BASE = globals().get("EngineEvent") if isinstance(globals().get("EngineEvent"), type) else object

if "EndedEvent" not in globals():
    @dataclass(frozen=True)
    class EndedEvent(_EVENT_BASE):
        """`ended`: playback reached the end (no loop); a `position` with playing false came first."""

if "PlaybackErrorEvent" not in globals():
    @dataclass(frozen=True)
    class PlaybackErrorEvent(_EVENT_BASE):
        """`playback_error {error: {code, message}}`: the audio stream failed while playing (device
        gone); the engine stopped playback. `message` is plain text from the engine (<= 500 chars)."""
        code: str
        message: str

if "EngineLoadResult" not in globals():
    @dataclass(frozen=True)
    class EngineLoadResult:
        duration: float
        sample_rate: int
        audio_path: str
        title: str | None = None

        @classmethod
        def from_json(cls, j: dict):
            d, r, a, t = j.get("duration"), j.get("sample_rate"), j.get("audio_path"), j.get("title")
            if not isinstance(d, (int, float)) or isinstance(d, bool) or not isinstance(r, (int, float)) \
                    or not isinstance(a, str) or (t is not None and not isinstance(t, str)):
                raise EngineError("protocol", f"Invalid load reply: {j}")
            if not math.isfinite(d) or d < 0 or r <= 0:
                raise EngineError("protocol", f"Invalid load reply values: {j}")
            return cls(duration=float(d), sample_rate=int(r), audio_path=a, title=t)

if "EngineHello" not in globals():
    @dataclass(frozen=True)
    class EngineHello:
        version: str
        formats: list
        youtube: bool

        @classmethod
        def from_json(cls, j: dict):
            return cls(version=str(j.get("version") or "0.0.0"),
                       formats=[f for f in j.get("formats") or [] if isinstance(f, str)],
                       youtube=j.get("youtube") is True)

if "YouTubeVideo" not in globals():
    @dataclass(frozen=True)
    class YouTubeVideo:
        id: str
        title: str
        channel: str
        duration_text: str
        duration_seconds: int
        url: str

        @classmethod
        def try_from_json(cls, j: dict):
            i, t, u = j.get("id"), j.get("title"), j.get("url")
            if not all(isinstance(x, str) and x for x in (i, t, u)):
                return None
            ds = j.get("duration_seconds")
            return cls(id=i, title=t, url=u, channel=j.get("channel") if isinstance(j.get("channel"), str) else "",
                       duration_text=j.get("duration_text") if isinstance(j.get("duration_text"), str) else "",
                       duration_seconds=round(ds) if isinstance(ds, (int, float)) and not isinstance(ds, bool) else 0)

def _const(name: str, fallback):
    """A Dart top-level const of the core, named UPPER_CASE or snake_case there."""
    for n in (name, name.lower()):
        v = globals().get(n)
        if v is not None and not callable(v):
            return v
    return fallback


CAPTURE_STOP_REASONS = _const("CAPTURE_STOP_REASONS", {"max_seconds", "silence", "source_ended"})
DEFAULT_MAX_IMPORT_MINUTES = _const("DEFAULT_MAX_IMPORT_MINUTES", 30)
MAX_IMPORT_MINUTE_CHOICES = _const("MAX_IMPORT_MINUTE_CHOICES", [15, 30, 60, 120])
MAX_CAPTURE_SECONDS = _const("MAX_CAPTURE_SECONDS", 120 * 60)
NOTE_CAPTURE_LEVELS = _const("NOTE_CAPTURE_LEVELS", ("standard", "high", "max"))
SUPPORTED_AUDIO_EXTENSIONS = _const("SUPPORTED_AUDIO_EXTENSIONS",
                                    {".wav", ".flac", ".mp3", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".mp4", ".webm"})


def _parse_stage(value: str):
    try:
        return EngineProgressStage[value]
    except KeyError:
        try:
            return EngineProgressStage(value)
        except ValueError:
            return None


def _from_json(cls_name: str, data: dict, what: str):
    cls = globals().get(cls_name)
    if cls is None:
        raise EngineError("protocol", f"{cls_name} is not available in the core")
    try:
        return cls.from_json(data)
    except EngineError:
        raise
    except Exception as e:  # noqa: BLE001
        raise EngineError("protocol", f"Invalid {what} reply: {e}") from e


def _is_rhythm_tick_line(raw: bytes) -> bool:
    """True for an engine line that is a `rhythm_tick` event (parsed only when the word is in it)."""
    if b"rhythm_tick" not in raw:
        return False
    try:
        decoded = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return isinstance(decoded, dict) and decoded.get("event") == "rhythm_tick"


class _Inbox:
    """The lines one engine process sent, from its reader thread to the loop. `put` says whether a
    drain callback must be posted (only when none is waiting); a tick put right after a tick that is
    still waiting replaces it, so 30-60 Hz rhythm ticks never queue up behind a busy loop."""

    LINE, TICK, OVERSIZED = "line", "tick", "oversized"

    def __init__(self):
        self._lock = threading.Lock()
        self._items: list = []
        self._posted = False

    def put(self, kind: str, text: str) -> bool:
        with self._lock:
            if kind == self.TICK and self._items and self._items[-1][0] == self.TICK:
                self._items[-1] = (kind, text)
            else:
                self._items.append((kind, text))
            if self._posted:
                return False
            self._posted = True
            return True

    def take(self) -> list:
        with self._lock:
            items, self._items = self._items, []
            self._posted = False
            return items


class EventStream:
    """Dart's broadcast Stream: `listen(fn)` returns a function that stops listening."""

    def __init__(self):
        self._listeners: list = []

    def listen(self, fn):
        self._listeners.append(fn)

        def cancel():
            if fn in self._listeners:
                self._listeners.remove(fn)
        return cancel

    def add(self, event):
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception as e:  # noqa: BLE001 - one listener must not stop the others
                print(f"chords: engine event listener failed: {e!r}", file=sys.stderr)


def engine_argv() -> list[str]:
    """The engine of this plugin, run by the system Python in isolated mode."""
    python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    return [python, "-I", str(PLUGIN_DIR / "engine" / "main.py")]


class EngineClient:
    """The engine subprocess (port of EngineClient in engine.dart, on asyncio).

    Timeouts: short commands fail after their plain limit. load, analyse, melody and band use the
    core's `ProgressWatchdog` (chords.engine): "idle seconds without progress" (`idle_timeout_for`,
    or `load_timeout` / `analyse_timeout` when given), reset by every new progress of the command's
    stages, so a long song that keeps reporting progress never times out. capture_stop and set_mix
    get `request_timeout(cmd, seconds)`, scaled by the recording's / track's length. When a job command (`JOB_COMMANDS`,
    the ones that hold the engine's single job slot) times out, `cancel` is sent to the engine
    first, then `EngineError("timeout")` is raised. Requests are written in call order by one
    writer thread per engine process."""

    MAX_REQUEST_CHARS = 64 * 1024        # the engine's stdin line limit, in UTF-8 bytes (newline included)
    LONG_COMMANDS = frozenset({"load", "analyse", "melody", "band", "capture_stop", "set_mix"})
    JOB_COMMANDS = frozenset({"load", "analyse", "melody", "band", "capture_stop"})

    def __init__(self, argv: list[str] | None = None, *, environment: dict | None = None,
                 default_timeout: float = 30.0, load_timeout: float | None = None,
                 analyse_timeout: float | None = None,
                 max_line_chars: int = 4 * 1024 * 1024):
        self.argv = list(argv or engine_argv())
        self.environment = environment
        self.default_timeout = default_timeout
        self.load_timeout = load_timeout
        self.analyse_timeout = analyse_timeout
        self.max_line_chars = max_line_chars
        self.events = EventStream()
        # the rhythm trainer's 30-60 Hz ticks get streams of their own (they also reach `events`)
        self.rhythm_tick_events = EventStream()
        self.rhythm_stopped_events = EventStream()
        self._proc: subprocess.Popen | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._pending_cmd: dict[int, str] = {}
        self._next_id = 1
        self._disposed = False
        self._quitting = False
        self._left_running: tuple[int, str] | None = None   # dispose_sync: not confirmed gone
        self._write_lock = threading.Lock()
        self._writer: queue.SimpleQueue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._dogs: set = set()            # the ProgressWatchdogs of the pending long requests
        self._capture_seconds = 0.0        # the recording's length (capture events), for capture_stop
        self._track_seconds = 0.0          # the loaded track's length, for set_mix

    @property
    def is_running(self) -> bool:
        return self._proc is not None and not self._disposed

    @property
    def is_disposed(self) -> bool:
        return self._disposed

    # --- process -------------------------------------------------------------------------------
    def start(self) -> None:
        if self._disposed:
            raise EngineError("disposed", "EngineClient has been disposed")
        if self._proc is not None:
            return
        self._loop = asyncio.get_running_loop()
        try:
            proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=self.environment, close_fds=True,
                                    cwd=str(PLUGIN_DIR))
        except OSError as e:
            raise EngineError("spawn_failed", f"Failed to start {self.argv[-1]}: {e}") from e
        self._proc = proc
        self._writer = queue.SimpleQueue()
        threading.Thread(target=self._writer_loop, args=(proc, self._writer, self._loop),
                         name="chords-engine-writer", daemon=True).start()
        threading.Thread(target=self._reader, args=(proc,), name="chords-engine-reader", daemon=True).start()

    @staticmethod
    def _post(loop, fn, *args) -> bool:
        """`loop.call_soon_threadsafe(fn, *args)`; False when the loop is gone (closed meanwhile)."""
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:
            return False

    def _writer_loop(self, proc, q, loop) -> None:
        """The one writer of this process's stdin: lines go out in the order they were queued."""
        while True:
            item = q.get()
            if item is None:
                # the end of this process's writes: its stdin is closed here, by its only writer
                with self._write_lock:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.close()
                    except (OSError, ValueError):
                        pass
                return
            data, rid = item
            try:
                with self._write_lock:
                    proc.stdin.write(data)
                    proc.stdin.flush()
            except (OSError, ValueError, AttributeError) as e:
                if rid is not None:
                    self._post(loop, self._write_failed, rid, e)

    def _deliver(self, loop, proc, inbox: "_Inbox", kind: str, text: str) -> bool:
        """Hands one line to the loop through `inbox`: at most one drain callback of this process
        waits on the loop at any time (a busy loop never piles up callbacks), lines keep their
        order, and a rhythm_tick that follows another tick still waiting replaces it (latest value
        wins). False when the loop is gone."""
        if not inbox.put(kind, text):
            return True                    # a drain is already on its way: it takes this line too
        return self._post(loop, self._drain, proc, inbox)

    def _drain(self, proc, inbox: "_Inbox") -> None:
        for kind, text in inbox.take():
            try:
                if kind == _Inbox.OVERSIZED:
                    self._on_oversized(proc)
                else:
                    self._on_line(proc, text)
            except Exception as e:  # noqa: BLE001 - one bad line must not drop the ones after it
                print(f"chords: engine line failed: {e!r}", file=sys.stderr)

    def _write_failed(self, rid: int, e) -> None:
        fut = self._pending.get(rid)
        if fut is not None and not fut.done():
            fut.set_exception(EngineError("process_exited", f"Failed writing to engine stdin: {e}"))

    def _enqueue(self, data: bytes, rid: int | None) -> None:
        q = self._writer
        if q is None:
            raise EngineError("process_exited", "Engine process is not running")
        q.put((data, rid))

    def _reader(self, proc: subprocess.Popen) -> None:
        loop = self._loop
        out = proc.stdout
        limit = self.max_line_chars
        alive = True                       # False once the loop is gone: lines are only drained
        inbox = _Inbox()                   # this process's lines on their way to the loop
        try:
            while True:
                line = out.readline(limit + 1)
                if not line:
                    break
                if len(line) > limit and not line.endswith(b"\n"):
                    # too long: drop it up to its end, and fail the request it most likely answers
                    while True:
                        rest = out.readline(limit + 1)
                        if not rest or rest.endswith(b"\n"):
                            break
                    if alive:
                        alive = self._deliver(loop, proc, inbox, _Inbox.OVERSIZED, "")
                    continue
                text = line.decode("utf-8", "replace").strip()
                if text and alive:
                    kind = _Inbox.TICK if _is_rhythm_tick_line(line) else _Inbox.LINE
                    alive = self._deliver(loop, proc, inbox, kind, text)
        except (OSError, ValueError):
            pass
        try:
            code = proc.wait()
        except Exception:  # noqa: BLE001
            code = -1
        if not self._post(loop, self._on_exit, proc, code):
            self._close_pipes(proc)

    def _close_pipes(self, proc) -> None:
        """stdin only under the write lock (the writer thread may be inside a write: closing a
        BufferedWriter under it raises), bounded; the writer closes it itself at its sentinel."""
        locked = self._write_lock.acquire(timeout=0.5)
        try:
            if locked and proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        finally:
            if locked:
                self._write_lock.release()
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except (OSError, ValueError):
            pass

    def _on_exit(self, proc, code) -> None:
        if self._proc is proc and self._writer is not None:
            self._writer.put(None)         # the writer ends (and closes stdin) first
            self._writer = None
        self._close_pipes(proc)
        if self._proc is not proc:
            return
        self._proc = None
        self._fail_all_pending(EngineError("process_exited", f"Engine exited with code {code}"))
        # nothing is waiting for a reply while Listen records or a song plays: say so
        if not self._disposed and not self._quitting:
            self.events.add(EngineExitedEvent(code))
        self._quitting = False

    def _on_oversized(self, proc) -> None:
        """A reply line over `max_line_chars` was dropped: fail the oldest long-running request
        (else the oldest one) instead of letting it wait for its timeout."""
        if self._disposed or self._proc is not proc or not self._pending:
            return
        ids = sorted(self._pending)
        long_ids = [i for i in ids if self._pending_cmd.get(i) in self.LONG_COMMANDS]
        rid = (long_ids or ids)[0]
        fut = self._pending.pop(rid)
        self._pending_cmd.pop(rid, None)
        if not fut.done():
            fut.set_exception(EngineError("reply_too_large",
                                          f"The engine's reply is larger than {self.max_line_chars} characters"))

    def _on_line(self, proc, line: str) -> None:
        if self._disposed or self._proc is not proc:
            return                         # a line of an engine that was replaced or disposed
        try:
            decoded = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(decoded, dict):
            return
        if "event" in decoded:
            self._handle_event(decoded)
            return
        rid = decoded.get("id")
        if not isinstance(rid, int) or isinstance(rid, bool):
            return
        fut = self._pending.pop(rid, None)
        self._pending_cmd.pop(rid, None)
        if fut is None or fut.done():
            return
        ok = decoded.get("ok")
        if not isinstance(ok, bool):
            fut.set_exception(EngineError("protocol", f'Malformed "ok" field in reply {rid}'))
        elif ok:
            fut.set_result(decoded)
        else:
            err = decoded.get("error")
            if isinstance(err, dict):
                code, message = err.get("code"), err.get("message")
                if (code is not None and not isinstance(code, str)) or (message is not None and not isinstance(message, str)):
                    fut.set_exception(EngineError("protocol", f"Malformed error payload in reply {rid}"))
                else:
                    fut.set_exception(EngineError(code or "engine_error", message or "Unknown engine error"))
            elif err is None:
                fut.set_exception(EngineError("engine_error", f"Request {rid} failed"))
            else:
                fut.set_exception(EngineError("protocol", f"Malformed error field in reply {rid}"))

    @staticmethod
    def _num(v):
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None

    def _handle_event(self, m: dict) -> None:
        kind = m.get("event")
        if kind == "progress":
            stage, fraction = m.get("stage"), self._num(m.get("fraction"))
            if isinstance(stage, str) and fraction is not None:
                parsed = _parse_stage(stage)
                if parsed is not None:
                    ev = ProgressEvent(stage=parsed, fraction=min(1.0, max(0.0, fraction)))
                    for dog in list(self._dogs):       # the long job is alive
                        dog.note(ev)
                    self.events.add(ev)
        elif kind == "capture":
            seconds, level, silent = self._num(m.get("seconds")), self._num(m.get("level_rms")), m.get("silent")
            if seconds is not None and level is not None and isinstance(silent, bool) and seconds >= 0:
                self._capture_seconds = seconds
                self.events.add(CaptureEvent(seconds=seconds, level=min(1.0, max(0.0, level)), silent=silent))
        elif kind == "capture_stopped":
            reason, seconds = m.get("reason"), self._num(m.get("seconds"))
            if isinstance(reason, str) and reason in CAPTURE_STOP_REASONS and seconds is not None and seconds >= 0:
                self.events.add(CaptureStoppedEvent(reason=reason, seconds=seconds))
        elif kind == "position":
            t, playing = self._num(m.get("t")), m.get("playing")
            if t is not None and isinstance(playing, bool):
                self.events.add(PositionEvent(t=t, playing=playing))
        elif kind == "tuner":
            clarity, rms = self._num(m.get("clarity")), self._num(m.get("rms"))
            if clarity is not None and rms is not None:
                c_val = min(1.0, max(0.0, clarity))
                r_val = min(1.0, max(0.0, rms))
                hz_raw, midi_raw, cents_raw = m.get("hz"), m.get("midi"), m.get("cents")
                if hz_raw is None and midi_raw is None and cents_raw is None:
                    self.events.add(TunerEvent(hz=None, midi=None, cents=None, clarity=c_val, rms=r_val))
                else:
                    hz = self._num(hz_raw)
                    midi = self._num(midi_raw)
                    cents = self._num(cents_raw)
                    if hz is not None and hz > 0 and midi is not None and cents is not None:
                        from chords.engine import _dart_round
                        self.events.add(TunerEvent(
                            hz=hz, midi=_dart_round(midi), cents=min(50.0, max(-50.0, cents)),
                            clarity=c_val, rms=r_val,
                        ))
        elif kind == "tuner_stopped":
            reason = m.get("reason")
            if isinstance(reason, str) and reason in TUNER_STOP_REASONS:
                self.events.add(TunerStoppedEvent(reason=reason))
        elif kind == "rhythm_tick":
            playing, counting_in = m.get("playing"), m.get("counting_in")
            bar, beat, step = self._num(m.get("bar")), self._num(m.get("beat")), self._num(m.get("step"))
            prog, bpm = self._num(m.get("step_progress")), self._num(m.get("bpm"))
            if isinstance(playing, bool) and isinstance(counting_in, bool) \
                    and None not in (bar, beat, step, prog, bpm):
                ev = RhythmTickEvent(playing=playing, counting_in=counting_in, bar=int(bar), beat=int(beat),
                                     step=int(step), step_progress=min(1.0, max(0.0, prog)), bpm=bpm)
                self.rhythm_tick_events.add(ev)
                self.events.add(ev)
        elif kind == "rhythm_stopped":
            # the engine also says "replaced" (a song or tone took the output), "stopped" and
            # "error", not only chords.engine's RHYTHM_STOP_REASONS: the window must hear them all
            reason = m.get("reason")
            if isinstance(reason, str) and 0 < len(reason) <= 32 and reason.isprintable():
                ev = RhythmStoppedEvent(reason=reason)
                self.rhythm_stopped_events.add(ev)
                self.events.add(ev)
        elif kind == "ended":
            self.events.add(EndedEvent())
        elif kind == "playback_error":
            err = m.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            message = err.get("message") if isinstance(err, dict) else None
            self.events.add(PlaybackErrorEvent(
                code=code[:64] if isinstance(code, str) and code else "playback_error",
                message=message[:500] if isinstance(message, str) else ""))

    def _fail_all_pending(self, error: EngineError) -> None:
        pending, self._pending = list(self._pending.values()), {}
        self._pending_cmd = {}
        for fut in pending:
            if not fut.done():
                fut.set_exception(error)

    @staticmethod
    def _retrieve(fut: asyncio.Future) -> None:
        """Mark a future's exception as seen (it may end after its request stopped waiting)."""
        if not fut.cancelled():
            fut.exception()

    def _send_cancel(self) -> None:
        """Fire-and-forget `cancel` (its reply has no waiter and is ignored)."""
        if self._proc is None or self._disposed:
            return
        rid = self._next_id
        self._next_id += 1
        try:
            self._enqueue((json.dumps({"id": rid, "cmd": "cancel"}) + "\n").encode("utf-8"), None)
        except EngineError:
            pass

    async def _request(self, cmd: str, params: dict | None = None, timeout: float | None = None) -> dict:
        if self._disposed:
            raise EngineError("disposed", "EngineClient has been disposed")
        try:
            data = (json.dumps({"id": self._next_id, "cmd": cmd, **(params or {})}, ensure_ascii=False,
                               allow_nan=False) + "\n").encode("utf-8")
        except (ValueError, TypeError) as e:
            raise EngineError("bad_request", f'Request "{cmd}" is not valid JSON: {e}') from None
        if len(data) > self.MAX_REQUEST_CHARS:
            raise EngineError("bad_request", f'Request "{cmd}" is too long')
        self.start()
        proc = self._proc
        if proc is None:
            raise EngineError("process_exited", "Engine process is not running")
        rid = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.add_done_callback(self._retrieve)
        self._pending[rid] = fut
        self._pending_cmd[rid] = cmd
        dog = None
        if idle_timeout_for(cmd) is not None:
            dog = ProgressWatchdog(cmd, idle=timeout or None)
            limit = dog.idle
        elif cmd in ("capture_stop", "set_mix"):
            seconds = self._capture_seconds if cmd == "capture_stop" else self._track_seconds
            limit = max(timeout or 0.0, request_timeout(cmd, seconds))
        else:
            limit = timeout or self.default_timeout
        try:
            self._enqueue(data, rid)
            if dog is None:
                done, _ = await asyncio.wait({fut}, timeout=limit)
            else:
                # inactivity watchdog: every new progress gives the job its full idle time again
                self._dogs.add(dog)
                while True:
                    left = dog.remaining()
                    if left <= 0:
                        done = set()
                        break
                    done, _ = await asyncio.wait({fut}, timeout=left)
                    if done:
                        break
            if done:
                return fut.result()
            if cmd in self.JOB_COMMANDS:
                self._send_cancel()        # the job would otherwise hold the engine's only slot
            raise EngineError("timeout", f'Engine command "{cmd}" timed out after {int(limit * 1000)}ms')
        finally:
            self._dogs.discard(dog)
            self._pending.pop(rid, None)
            self._pending_cmd.pop(rid, None)
            if not fut.done():
                fut.cancel()

    # --- commands ---------------------------------------------------------------------------------
    async def hello(self):
        return _from_json("EngineHello", await self._request("hello"), "hello")

    async def hello_raw(self) -> dict:
        """The `hello` reply as the engine sent it (its extra fields too, e.g. `tagger`)."""
        r = await self._request("hello")
        return r if isinstance(r, dict) else {}

    async def load_file(self, path: str, *, dest_dir: str, max_seconds: int | None = None):
        params = {"path": path, "dest_dir": dest_dir}
        if max_seconds is not None:
            params["max_seconds"] = max_seconds
        return self._loaded_track(_from_json("EngineLoadResult", await self._request("load", params, self.load_timeout),
                                             "load"))

    def _loaded_track(self, r):
        self._track_seconds = getattr(r, "duration", 0.0) or 0.0
        return r

    async def load_url(self, url: str, *, dest_dir: str, max_seconds: int | None = None):
        params = {"url": url, "dest_dir": dest_dir}
        if max_seconds is not None:
            params["max_seconds"] = max_seconds
        return self._loaded_track(_from_json("EngineLoadResult", await self._request("load", params, self.load_timeout),
                                             "load"))

    async def analyse(self, *, capture: str | None = None):
        params = {"capture": capture} if capture is not None else {}
        return _from_json("AnalysisResult", await self._request("analyse", params, self.analyse_timeout), "analyse")

    @staticmethod
    def _beats(beats) -> list | None:
        if beats and len(beats) <= 5000 and all(math.isfinite(b) and b >= 0 for b in beats):
            return [round(b * 1000) / 1000 for b in beats]
        return None

    async def melody(self, *, beats=None, key=None, capture: str | None = None):
        params: dict = {}
        b = self._beats(beats)
        if b is not None:
            params["beats"] = b
        if key is not None:
            params["key"] = {"root": key.root.name, "mode": key.mode.name}
        if capture is not None:
            params["capture"] = capture
        return _from_json("Melody", await self._request("melody", params, self.analyse_timeout), "melody")

    async def band(self, *, beats=None, chords=None, sections=None):
        params: dict = {}
        b = self._beats(beats)
        if b is not None:
            params["beats"] = b
        if sections and len(sections) <= 2000:
            params["sections"] = [{"start": round(s.start * 1000) / 1000, "end": round(s.end * 1000) / 1000,
                                   "kind": s.kind.name} for s in sections]
        if chords and len(chords) <= 1200:
            params["chords"] = [{"start": round(c.start * 1000) / 1000, "end": round(c.end * 1000) / 1000,
                                 "label": c.label, "confidence": round(c.confidence * 1000) / 1000} for c in chords]
        # Keep the JSON request well under the engine's 64 KiB stdin line limit.
        if "chords" in params and len(json.dumps(params)) > 48000:
            params.pop("chords")
        if "sections" in params and len(json.dumps(params)) > 48000:
            params.pop("sections")
        return _from_json("BandAnalysis", await self._request("band", params, self.analyse_timeout), "band")

    async def play(self):
        await self._request("play")

    async def pause(self):
        await self._request("pause")

    async def seek(self, position_seconds: float):
        if not math.isfinite(position_seconds) or position_seconds < 0:
            raise ValueError("position must be finite and >= 0")
        await self._request("seek", {"position": position_seconds})

    async def set_speed(self, factor: float):
        lo, hi = globals().get("SPEED_MIN", 0.4), globals().get("SPEED_MAX", 1.2)
        if math.isnan(factor) or factor < lo - 1e-9 or factor > hi + 1e-9:
            raise ValueError(f"speed factor must be in {lo}..{hi}, got {factor}")
        await self._request("speed", {"factor": factor})

    async def set_loop(self, a, b):
        if a is None and b is None:
            await self._request("loop", {"a": None, "b": None})
            return
        if a is None or b is None or not all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                             and math.isfinite(x) for x in (a, b)) or a < 0 or b <= a:
            raise ValueError("loop requires both a and b finite with 0 <= a < b")
        await self._request("loop", {"a": a, "b": b})

    async def set_mix(self, muted: list[str]):
        await self._request("set_mix", {"muted": list(muted)}, 90.0)

    async def search_youtube(self, query: str, *, limit: int = 6, max_seconds: int | None = None):
        params = {"query": query, "limit": limit}
        if max_seconds is not None:
            params["max_seconds"] = max_seconds
        reply = await self._request("youtube_search", params, 25.0)
        raw = reply.get("videos")
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw:
            if isinstance(item, dict):
                v = YouTubeVideo.try_from_json(item)
                if v is not None:
                    out.append(v)
        return out

    async def cancel(self):
        await self._request("cancel")

    async def capture_start(self, *, dest_dir: str, max_seconds: int = MAX_CAPTURE_SECONDS, stop_on_silence: bool = True):
        if max_seconds < 1 or max_seconds > MAX_CAPTURE_SECONDS:
            raise ValueError(f"max_seconds out of range: {max_seconds}")
        await self._request("capture_start", {"dest_dir": dest_dir, "max_seconds": max_seconds,
                                              "stop_on_silence": stop_on_silence})

    async def capture_stop(self):
        r = self._loaded_track(_from_json("EngineLoadResult", await self._request("capture_stop", {}), "capture_stop"))
        self._capture_seconds = 0.0
        return r

    async def capture_cancel(self):
        await self._request("capture_cancel")

    async def tuner_start(self, *, a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None):
        await self._request("tuner_start", tuner_start_params(a4_hz, min_hz=min_hz, max_hz=max_hz))

    #: seconds the engine has to confirm a `tuner_stop` (it answers once the microphone is closed);
    #: past it the caller ends the engine process (`kill_process`) instead of waiting longer
    TUNER_STOP_TIMEOUT = 5.0

    async def tuner_stop(self):
        await self._request("tuner_stop", None, self.TUNER_STOP_TIMEOUT)

    async def play_tone(self, *, hz: float, instrument: str = "guitar", duration: float = 2.2):
        await self._request("play_tone", play_tone_params(hz, instrument, duration))

    async def stop_tone(self):
        await self._request("stop_tone")

    # --- rhythm trainer -------------------------------------------------------------------------
    @staticmethod
    def _rhythm_wire(params: dict, volume: float | None) -> dict:
        """The engine reads the tempo ramp as flat `ramp_bars` / `ramp_step_bpm` / `ramp_max_bpm`
        (`ramp_bars: 0` = off) and a master `volume`: `ramp` (`{"bars", "step_bpm", "max_bpm"}`,
        model.dart's `{"every_bars", "step_bpm", "target_bpm"}` too) is spelled that way here.
        `rhythm_start_params` / `rhythm_update_params` already emit this shape; a nested `ramp`
        left in ``params`` (an older core) is still flattened."""
        out = dict(params)
        if "ramp" in out:
            ramp = out.pop("ramp")
            if ramp is None:
                out["ramp_bars"] = 0
            elif isinstance(ramp, dict):
                bars = ramp.get("bars", ramp.get("every_bars", ramp.get("ramp_bars")))
                step = ramp.get("step_bpm", ramp.get("ramp_step_bpm"))
                top = ramp.get("max_bpm", ramp.get("target_bpm", ramp.get("ramp_max_bpm")))
                if bars is not None:
                    out["ramp_bars"] = int(min(16, max(0, int(bars))))
                if step is not None:
                    out["ramp_step_bpm"] = float(min(20.0, max(0.0, float(step))))
                if top is not None:
                    out["ramp_max_bpm"] = float(min(RHYTHM_BPM_MAX, max(RHYTHM_BPM_MIN, float(top))))
        if volume is not None:
            if not (isinstance(volume, (int, float)) and not isinstance(volume, bool) and math.isfinite(volume)
                    and 0.0 <= float(volume) <= 1.0):
                raise ValueError(f"volume must be in 0.0..1.0, got {volume!r}")
            out["volume"] = float(volume)
        return out

    async def rhythm_start(self, *, bpm: float, beats_per_bar: int, beat_unit: int = 4, subdivision: int = 2,
                           swing: float = 0.0, count_in_bars: int = 0, steps: list[dict],
                           mutes: dict[str, bool] | None = None, volumes: dict[str, float] | None = None,
                           chord_freqs: list[float] | None = None, ramp: dict | None = None,
                           volume: float | None = None, kit: str | None = None) -> None:
        """Starts (or restarts) the rhythm sequencer; the engine stops song playback and tones."""
        params = rhythm_start_params(
            bpm=bpm, beats_per_bar=beats_per_bar, beat_unit=beat_unit, subdivision=subdivision, swing=swing,
            count_in_bars=count_in_bars, steps=steps, mutes=mutes, volumes=volumes, chord_freqs=chord_freqs,
            ramp=ramp, volume=volume, kit=kit)
        await self._request("rhythm_start", self._rhythm_wire(params, None))

    async def rhythm_update(self, *, bpm: float | None = None, beats_per_bar: int | None = None,
                            beat_unit: int | None = None, subdivision: int | None = None,
                            swing: float | None = None, steps: list[dict] | None = None,
                            mutes: dict[str, bool] | None = None, volumes: dict[str, float] | None = None,
                            chord_freqs: list[float] | None = None, ramp: dict | None = None,
                            clear_ramp: bool = False, volume: float | None = None,
                            kit: str | None = None) -> bool:
        """Live-updates the running pattern; False when no pattern was running (nothing changed)."""
        params = rhythm_update_params(
            bpm=bpm, beats_per_bar=beats_per_bar, beat_unit=beat_unit, subdivision=subdivision, swing=swing,
            steps=steps, mutes=mutes, volumes=volumes, chord_freqs=chord_freqs, ramp=ramp, clear_ramp=clear_ramp,
            volume=volume, kit=kit)
        reply = await self._request("rhythm_update", self._rhythm_wire(params, None))
        return reply.get("updated") is True

    async def rhythm_stop(self) -> None:
        await self._request("rhythm_stop")

    async def rhythm_preview_hit(self, *, kind: str, velocity: float = 0.85,
                                 chord_freqs: list[float] | None = None,
                                 kit: str | None = None) -> None:
        await self._request("rhythm_preview_hit",
                            rhythm_preview_hit_params(kind=kind, velocity=velocity, chord_freqs=chord_freqs, kit=kit))

    async def quit(self):
        if self._proc is None or self._disposed:
            return
        proc = self._proc
        self._quitting = True
        try:
            await self._request("quit", {}, 2.0)
        except EngineError:
            pass
        try:
            await asyncio.to_thread(proc.wait, 1.0)
        except subprocess.TimeoutExpired:
            # it did not end: a later crash must be reported again
            if self._proc is proc:
                self._quitting = False

    def kill_process(self, wait: float = 2.0) -> bool:
        """Ends the running engine process at once (SIGKILL, then waits up to `wait` seconds for it)
        without disposing the client: whatever it held open (the microphone, the sound output) closes
        with it; `_on_exit` then fails its pending requests and sends `EngineExitedEvent`, and the next
        request starts a new engine. For a stop the engine did not confirm. True only when the
        process was reaped (its exit status is known) or no process was started; False when it did
        not end in time, and after `dispose_sync` (which drops the process before it may have ended)."""
        proc = self._proc
        if proc is None:
            return not self._disposed
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=max(0.0, wait))
            return True
        except subprocess.TimeoutExpired:
            return False

    def process_identity(self) -> tuple[int, str] | None:
        """The running engine process as (pid, start time from /proc/<pid>/stat field 22), or None when
        there is none (never started, or it exited and was reaped). For the bar status written before
        a shutdown that may block (ui/app.py `do_shutdown`)."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return None
        start = _process_starttime(proc.pid)
        return (proc.pid, start) if start else None

    async def dispose(self):
        self.dispose_sync()

    def dispose_sync(self) -> tuple[int, str] | None:
        """The window ends: quit the engine (stdin closed, then TERM, then KILL). Returns None when no
        engine process remains (none was started, or it was reaped); else the (pid, start time from
        /proc/<pid>/stat field 22) of the engine that did not end in time: it may still hold the
        microphone, and the bar icon keeps showing it until that process is gone (ui/app.py)."""
        if self._disposed:
            return self._left_running
        self._disposed = True
        self._fail_all_pending(EngineError("disposed", "EngineClient disposed"))
        proc, self._proc = self._proc, None
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.put(None)
        if proc is None:
            return None
        # under the write lock, so the writer thread is never inside a write; non-blocking, so a
        # full pipe (a stuck engine) cannot hold the window: TERM and KILL follow anyway
        locked = self._write_lock.acquire(timeout=0.5)
        try:
            if locked:
                try:
                    os.set_blocking(proc.stdin.fileno(), False)
                    proc.stdin.write((json.dumps({"id": self._next_id, "cmd": "quit"}) + "\n").encode())
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        finally:
            if locked:
                self._write_lock.release()
        reaped = False
        for sig_wait in ((None, 0.25), ("term", 0.25), ("kill", 1.0)):
            if sig_wait[0] == "term":
                proc.terminate()
            elif sig_wait[0] == "kill":
                proc.kill()
            try:
                proc.wait(timeout=sig_wait[1])
                reaped = True
                break
            except subprocess.TimeoutExpired:
                continue
        # stdout is closed by the reader thread when it sees the end (it may be inside readline)
        if not locked:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass
        if reaped or proc.poll() is not None:
            return None
        # our child, not reaped: its pid cannot have been reused yet, so this is its start time; no
        # /proc entry means the reader thread reaped it meanwhile (gone)
        start = _process_starttime(proc.pid)
        if not start:
            return None
        self._left_running = (proc.pid, start)
        return self._left_running


def _process_starttime(pid: int) -> str:
    """Field 22 of /proc/<pid>/stat (the start time in clock ticks since boot), "" when unreadable."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as f:
            text = f.read(4096)
        return text[text.rfind(")") + 2:].split()[19]
    except (OSError, IndexError):
        return ""


class SyncEngine:
    """The async engine called from a worker thread: each call blocks until the main loop has
    the answer (for core functions written against a blocking engine)."""

    def __init__(self, engine, loop: asyncio.AbstractEventLoop):
        self._engine = engine
        self._loop = loop

    def __getattr__(self, name):
        target = getattr(self._engine, name)
        if not callable(target):
            return target

        def call(*a, **k):
            result = target(*a, **k)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                return asyncio.run_coroutine_threadsafe(_awaited(result), self._loop).result()
            return result
        return call


async def _awaited(x):
    return await x


async def call_maybe_async(fn, *args, **kwargs):
    """`fn(...)`: awaited when it is a coroutine function, else run on a worker thread (the core's
    blocking calls such as an AI look-up must not stop the window)."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if asyncio.iscoroutine(result):
        return await result
    return result
