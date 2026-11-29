"""The one place the window meets the core (`chords.*`, port of packages/maprisma_chords_core),
plus the engine process client the window uses. Port of core_bridge.dart.

Everything of the core is re-exported here (`from ui.core_bridge import Song, tr, ...`), as the
Dart file exports maprisma_chords_core. On top of it:

- `naming_of`, `line_has_lyrics`, `song_has_lyrics` (as in core_bridge.dart);
- `EngineClient`: the engine subprocess (`/usr/bin/python3 -I <plugin>/engine/main.py`) speaking the
  JSON-lines protocol of maprisma-chords/engine/README.md. Requests carry ids; a reader thread
  hands every line to the GLib/asyncio main loop (`loop.call_soon_threadsafe`, a GLib idle source
  under `gi.events`); replies resolve asyncio futures; events go to `events` listeners. A crashed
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
    "chords.tab", "chords.melody", "chords.band", "chords.styles", "chords.library", "chords.paths", "chords.engine",
    "chords.line_splitter", "chords.i18n", "chords.ai.sanitize", "chords.ai.prompts", "chords.ai.ask_ai",
    "chords.ai",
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
        self._proc: subprocess.Popen | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._pending_cmd: dict[int, str] = {}
        self._next_id = 1
        self._disposed = False
        self._quitting = False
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
                        alive = self._post(loop, self._on_oversized, proc)
                    continue
                text = line.decode("utf-8", "replace").strip()
                if text and alive:
                    alive = self._post(loop, self._on_line, proc, text)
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

    async def dispose(self):
        self.dispose_sync()

    def dispose_sync(self) -> None:
        """The window ends: quit the engine (stdin closed, then TERM, then KILL)."""
        if self._disposed:
            return
        self._disposed = True
        self._fail_all_pending(EngineError("disposed", "EngineClient disposed"))
        proc, self._proc = self._proc, None
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.put(None)
        if proc is None:
            return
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
        for sig_wait in ((None, 0.25), ("term", 0.25), ("kill", 1.0)):
            if sig_wait[0] == "term":
                proc.terminate()
            elif sig_wait[0] == "kill":
                proc.kill()
            try:
                proc.wait(timeout=sig_wait[1])
                break
            except subprocess.TimeoutExpired:
                continue
        # stdout is closed by the reader thread when it sees the end (it may be inside readline)
        if not locked:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass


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
