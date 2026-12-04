"""Engine data types and the pure JSON-lines protocol (port of engine.dart, UI-independent part).

The engine is a separate process (``engine/main.py``) speaking the protocol of
``maprisma-chords/engine/README.md``:

- requests ``{"id": N, "cmd": "...", ...}\\n``
- replies ``{"id": N, "ok": true, ...}`` or ``{"id": N, "ok": false, "error": {"code", "message"}}``
- events ``{"event": "progress"|"position"|"capture"|"capture_stopped", ...}``

What is here: every typed reply/event with the original's validation (``EngineHello``,
``EngineLoadResult``, ``ProgressEvent`` …, ``YouTubeVideo.try_from_json``), the request parameter
builders and checks of ``EngineClient`` (``melody_params``, ``band_params``, ``loop_params`` …),
the reply decoders (``decode_load`` …: anything malformed becomes ``EngineError('protocol')``),
``EngineProtocol`` (request ids + bounded line splitting + reply/event parsing, no I/O) and
``FakeEngine`` (deterministic, synchronous, for tests and ``SongLibrary.reanalyse``).

What is left out: ``EngineClient``'s process spawning, pipes, timers and futures. In this plugin
the GTK app talks to the engine through ``ui/core_bridge.py`` (ui-shell), which spawns the process
and runs the reader thread on the GLib main loop; it can use ``EngineProtocol`` and the decoders
from here. ``FakeEngine``'s methods are synchronous (the Dart ones return futures).
"""

from __future__ import annotations

import enum
import json
import math
import time
from dataclasses import dataclass

from chords.band import BandAnalysis
from chords.melody import Melody
from chords.song import AnalysisResult

__all__ = [
    "EngineError", "EngineHello", "EngineLoadResult", "EngineProgressStage", "EngineEvent",
    "ProgressEvent", "PositionEvent", "CaptureEvent", "CaptureStoppedEvent", "TunerEvent",
    "TunerStoppedEvent", "RhythmTickEvent", "RhythmStoppedEvent", "EngineExitedEvent",
    "CAPTURE_STOP_REASONS", "TUNER_STOP_REASONS", "TUNER_A4_MIN", "TUNER_A4_MAX",
    "TONE_HZ_MIN", "TONE_HZ_MAX", "TONE_DURATION_MIN", "TONE_DURATION_MAX", "TONE_INSTRUMENTS",
    "RHYTHM_STOP_REASONS", "RHYTHM_PREVIEW_KINDS", "RHYTHM_KITS", "RHYTHM_BPM_MIN", "RHYTHM_BPM_MAX",
    "DEFAULT_MAX_IMPORT_MINUTES", "MAX_IMPORT_MINUTE_CHOICES",
    "DEFAULT_CAPTURE_SECONDS", "MAX_CAPTURE_SECONDS", "YouTubeVideo", "EngineProtocol", "FakeEngine",
    "parse_event", "parse_reply", "encode_request", "load_params", "melody_params", "band_params",
    "check_seek", "check_speed", "SPEED_MIN", "SPEED_MAX", "loop_params", "capture_start_params",
    "tuner_start_params", "play_tone_params", "rhythm_start_params", "rhythm_update_params",
    "rhythm_preview_hit_params", "youtube_search_params",
    "decode_hello", "decode_load", "decode_analysis", "decode_melody", "decode_band", "decode_videos",
    "DEFAULT_TIMEOUT", "LOAD_TIMEOUT", "ANALYSE_TIMEOUT", "COMMAND_TIMEOUTS", "timeout_for",
    "IDLE_TIMEOUTS", "PROGRESS_STAGES", "idle_timeout_for", "request_timeout", "ProgressWatchdog",
]


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _finite(v) -> bool:
    return _is_num(v) and math.isfinite(v)


def _dart_round(x: float) -> int:
    """Dart's num.round(): halves away from zero."""
    return int(math.floor(x + 0.5)) if x >= 0 else -int(math.floor(-x + 0.5))


def _r3(x: float) -> float:
    return _dart_round(x * 1000) / 1000


def _wire(member) -> str:
    """An enum member's name on the wire (Dart's ``.name``)."""
    value = getattr(member, "value", None)
    if isinstance(value, str):
        return value
    name = member.name
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


class EngineError(Exception):
    """Error returned by the audio engine or the transport layer.

    Protocol codes: ``unsupported_format``, ``youtube_unavailable``, ``network``, ``too_long``,
    ``no_audio_device``, ``cancelled``, …; client codes ``timeout``, ``process_exited``, ``protocol``,
    ``disposed``, ``spawn_failed``.
    """

    def __init__(self, code: str, message: str):
        super().__init__(f"EngineError({code}): {message}")
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"EngineError({self.code}): {self.message}"


@dataclass(frozen=True)
class EngineHello:
    """Reply to ``hello``."""

    version: str
    formats: tuple = ()
    youtube: bool = False

    def to_json(self) -> dict:
        return {"version": self.version, "formats": list(self.formats), "youtube": self.youtube}

    @classmethod
    def from_json(cls, data: dict) -> "EngineHello":
        raw_version = data.get("version")
        if raw_version is not None and not isinstance(raw_version, str):
            raise EngineError("protocol", f"Invalid hello version: {raw_version}")
        raw_formats = data.get("formats")
        if raw_formats is not None and not isinstance(raw_formats, list):
            raise EngineError("protocol", f"Invalid hello formats: {raw_formats}")
        formats = []
        for f in raw_formats or []:
            if not isinstance(f, str):
                raise EngineError("protocol", f"Invalid format entry in hello: {f}")
            formats.append(f)
        raw_youtube = data.get("youtube")
        if raw_youtube is not None and not isinstance(raw_youtube, bool):
            raise EngineError("protocol", f"Invalid hello youtube flag: {raw_youtube}")
        return cls(version=raw_version or "0.0.0", formats=tuple(formats), youtube=bool(raw_youtube))


@dataclass(frozen=True)
class EngineLoadResult:
    """Reply to ``load`` (and ``capture_stop``)."""

    duration: float
    sample_rate: int
    audio_path: str
    title: str | None = None
    #: a local file's genre tag (at most MAX_GENRE_CHARS characters), None when it has none
    genre: str | None = None

    #: The longest genre a reply may carry (longer ones are cut).
    MAX_GENRE_CHARS = 80

    def to_json(self) -> dict:
        out = {}
        if self.title is not None:
            out["title"] = self.title
        out.update({"duration": self.duration, "sample_rate": self.sample_rate, "audio_path": self.audio_path})
        if self.genre is not None:
            out["genre"] = self.genre
        return out

    @classmethod
    def from_json(cls, data: dict) -> "EngineLoadResult":
        duration = data.get("duration")
        rate = data.get("sample_rate")
        audio_path = data.get("audio_path")
        title = data.get("title")
        if not _is_num(duration) or not _is_num(rate) or not isinstance(audio_path, str) or (
                title is not None and not isinstance(title, str)):
            raise EngineError("protocol", f"Invalid load reply: {data}")
        duration = float(duration)
        if not math.isfinite(rate):
            raise EngineError("protocol", f"Invalid load reply values: {data}")
        rate = int(rate)
        if not math.isfinite(duration) or duration < 0 or rate <= 0:
            raise EngineError("protocol", f"Invalid load reply values: {data}")
        # optional and additive (older engines have none): anything but a non-blank string is none
        raw_genre = data.get("genre")
        genre = None
        if isinstance(raw_genre, str) and raw_genre.strip():
            genre = raw_genre.strip()[:cls.MAX_GENRE_CHARS].strip()
        return cls(title=title, duration=duration, sample_rate=rate, audio_path=audio_path, genre=genre)


class EngineProgressStage(enum.Enum):
    download = "download"
    decode = "decode"
    analyse = "analyse"
    melody = "melody"
    band = "band"

    @classmethod
    def parse(cls, value: str) -> "EngineProgressStage":
        for stage in cls:
            if stage.value == value:
                return stage
        raise ValueError(f'Unknown progress stage: "{value}"')


class EngineEvent:
    """An unsolicited engine event (or the process's own end)."""

    __slots__ = ()


@dataclass(frozen=True)
class ProgressEvent(EngineEvent):
    stage: EngineProgressStage
    fraction: float


@dataclass(frozen=True)
class PositionEvent(EngineEvent):
    """Playback position (~30 ms cadence while playing)."""

    t: float
    playing: bool


@dataclass(frozen=True)
class CaptureEvent(EngineEvent):
    """``capture {seconds, level_rms, silent}`` about five times a second while Listen records."""

    seconds: float
    level: float  # RMS 0..1
    silent: bool


@dataclass(frozen=True)
class CaptureStoppedEvent(EngineEvent):
    """The engine stopped a recording by itself (``max_seconds``, ``silence``, ``source_ended``)."""

    reason: str
    seconds: float


@dataclass(frozen=True)
class TunerEvent(EngineEvent):
    """Live microphone pitch reading (~45 ms cadence while tuner is active)."""

    hz: float | None
    midi: int | None
    cents: float | None
    clarity: float
    rms: float

    @property
    def voiced(self) -> bool:
        return self.hz is not None and self.midi is not None and self.cents is not None


@dataclass(frozen=True)
class TunerStoppedEvent(EngineEvent):
    """Emitted when microphone tuner capture ends unexpectedly (``source_ended`` or ``error``)."""

    reason: str


@dataclass(frozen=True)
class RhythmTickEvent(EngineEvent):
    """Live sequencer position update emitted every ~25 ms and on step boundaries while the
    rhythm trainer is playing."""

    playing: bool
    counting_in: bool
    bar: int
    beat: int
    step: int
    step_progress: float
    bpm: float


@dataclass(frozen=True)
class RhythmStoppedEvent(EngineEvent):
    """Emitted when the rhythm audio stream stops (``audio_error``, ``stopped``, ``replaced``, ``error``)."""

    reason: str


@dataclass(frozen=True)
class EngineExitedEvent(EngineEvent):
    """The engine process ended without being asked to; the next request starts a new one."""

    code: int


CAPTURE_STOP_REASONS = frozenset({"max_seconds", "silence", "source_ended"})
TUNER_STOP_REASONS = frozenset({"source_ended", "error"})
TUNER_A4_MIN = 415.0
TUNER_A4_MAX = 466.0
TONE_HZ_MIN = 25.0
TONE_HZ_MAX = 2000.0
TONE_DURATION_MIN = 0.2
TONE_DURATION_MAX = 5.0
TONE_INSTRUMENTS = frozenset({"guitar", "violin", "bass", "ukulele"})
RHYTHM_STOP_REASONS = frozenset({"audio_error", "stopped", "replaced", "error"})
RHYTHM_PREVIEW_KINDS = frozenset({
    "kick", "snare", "hat", "hat_open", "click_accent", "click", "click_sub",
    "strum_d", "strum_u", "strum_x",
})
RHYTHM_KITS = (
    "acoustic", "cajon", "latin", "jazz", "electronic", "woodblock",
    "tabla", "djembe", "darbuka", "taiko",
)
RHYTHM_BPM_MIN = 30.0
RHYTHM_BPM_MAX = 240.0
DEFAULT_MAX_IMPORT_MINUTES = 30
MAX_IMPORT_MINUTE_CHOICES = (15, 30, 60, 120)
DEFAULT_CAPTURE_SECONDS = DEFAULT_MAX_IMPORT_MINUTES * 60
MAX_CAPTURE_SECONDS = 120 * 60
#: The engine's ``speed`` factor range (pitch kept). Practice offers 0.5…1.0 ("normal") or all of
#: it ("wide", Settings › Practice › Practice speed range); the protocol is shared with Maprisma Chords.
SPEED_MIN = 0.4
SPEED_MAX = 1.2

# snake_case aliases (the 1:1 rule's spelling of the Dart constants)
capture_stop_reasons = CAPTURE_STOP_REASONS
default_max_import_minutes = DEFAULT_MAX_IMPORT_MINUTES
max_import_minute_choices = MAX_IMPORT_MINUTE_CHOICES
default_capture_seconds = DEFAULT_CAPTURE_SECONDS
max_capture_seconds = MAX_CAPTURE_SECONDS

# EngineClient's timeouts (seconds)
DEFAULT_TIMEOUT = 30.0
LOAD_TIMEOUT = 180.0
ANALYSE_TIMEOUT = 180.0
COMMAND_TIMEOUTS = {
    "load": LOAD_TIMEOUT, "capture_stop": LOAD_TIMEOUT, "analyse": ANALYSE_TIMEOUT,
    "melody": ANALYSE_TIMEOUT, "band": ANALYSE_TIMEOUT, "set_mix": 90.0, "youtube_search": 25.0,
    "quit": 2.0,
}
MAX_LINE_CHARS = 4 * 1024 * 1024


def timeout_for(cmd: str) -> float:
    """The original's fixed timeout of ``cmd``. For the long jobs prefer :class:`ProgressWatchdog`
    (``load``/``analyse``/``melody``/``band``) and :func:`request_timeout` (the others)."""
    return COMMAND_TIMEOUTS.get(cmd, DEFAULT_TIMEOUT)


# Long jobs report ``progress`` (every 1 % step and at least every 250 ms while a stage reports,
# engine README). A fixed deadline failed every song whose analysis takes longer than it (about 19
# minutes of audio at 180 s), so these jobs time out only after IDLE_TIMEOUTS seconds *without
# progress* (no new stage, no higher fraction), counted from the request and from each step. The
# engine runs one such job at a time, so a progress event belongs to the job that is running.
IDLE_TIMEOUTS = {"load": 120.0, "analyse": 240.0, "melody": 240.0, "band": 240.0}
_ANALYSIS_STAGES = frozenset({EngineProgressStage.analyse, EngineProgressStage.melody, EngineProgressStage.band})
PROGRESS_STAGES = {
    "load": frozenset({EngineProgressStage.download, EngineProgressStage.decode}),
    "analyse": _ANALYSIS_STAGES, "melody": _ANALYSIS_STAGES, "band": _ANALYSIS_STAGES,
}
# Commands that do long work without progress events get a timeout that grows with the track.
_PER_MINUTE = {"capture_stop": 6.0, "set_mix": 6.0}
_MAX_SCALED_MINUTES = 120


def idle_timeout_for(cmd: str) -> float | None:
    """Seconds without progress after which ``cmd`` times out, or None (no progress watchdog: use
    :func:`request_timeout`)."""
    return IDLE_TIMEOUTS.get(cmd)


def request_timeout(cmd: str, duration_seconds: float | None = None) -> float:
    """The fixed timeout of a command without a progress watchdog: :func:`timeout_for`, plus
    6 s per minute of audio for ``capture_stop`` (the recording's length so far) and ``set_mix``
    (the loaded track), up to 120 minutes."""
    base = timeout_for(cmd)
    per_minute = _PER_MINUTE.get(cmd)
    if per_minute is None or not _finite(duration_seconds) or duration_seconds <= 0:
        return base
    minutes = min(duration_seconds / 60.0, _MAX_SCALED_MINUTES)
    return base + per_minute * minutes


class ProgressWatchdog:
    """Idle timeout of one long engine request (``load``, ``analyse``, ``melody``, ``band``).

    ``note(event)`` for every ``ProgressEvent`` while the request is pending; it counts when the
    stage is one of the command's and is new or its fraction went up. ``remaining()`` is how long
    the caller may still wait (0 = timed out, then send ``cancel`` and fail the request);
    ``expired`` the same as a bool. ``clock`` is ``time.monotonic`` by default (tests pass a fake)."""

    def __init__(self, cmd: str, idle: float | None = None, clock=time.monotonic):
        if idle is None:
            idle = idle_timeout_for(cmd)
        if idle is None:
            raise ValueError(f'"{cmd}" reports no progress; use request_timeout()')
        if not _finite(idle) or idle <= 0:
            raise ValueError(f"idle timeout must be > 0, got {idle}")
        self.cmd = cmd
        self.idle = float(idle)
        self.stages = PROGRESS_STAGES.get(cmd, frozenset())
        self._clock = clock
        self._last = clock()
        self._fractions: dict = {}

    def note(self, event) -> bool:
        """True when ``event`` is progress of this request (and the idle timer was reset)."""
        if not isinstance(event, ProgressEvent) or event.stage not in self.stages:
            return False
        before = self._fractions.get(event.stage)
        if before is not None and event.fraction <= before:
            return False
        self._fractions[event.stage] = event.fraction
        self._last = self._clock()
        return True

    def remaining(self) -> float:
        return max(0.0, self.idle - (self._clock() - self._last))

    @property
    def expired(self) -> bool:
        return self.remaining() <= 0.0


@dataclass(frozen=True)
class YouTubeVideo:
    """A real, importable YouTube video returned by ``youtube_search``."""

    id: str
    title: str
    channel: str
    duration_text: str
    duration_seconds: int
    url: str

    @classmethod
    def try_from_json(cls, data) -> "YouTubeVideo | None":
        if not isinstance(data, dict):
            return None
        vid, title, url = data.get("id"), data.get("title"), data.get("url")
        if not isinstance(vid, str) or not isinstance(title, str) or not isinstance(url, str) or (
                not vid or not title or not url):
            return None
        channel = data.get("channel") if isinstance(data.get("channel"), str) else ""
        text = data.get("duration_text") if isinstance(data.get("duration_text"), str) else ""
        raw = data.get("duration_seconds")
        seconds = _dart_round(raw) if _finite(raw) else 0
        return cls(id=vid, title=title, channel=channel, duration_text=text, duration_seconds=seconds, url=url)


# ---------------------------------------------------------------- events and replies


def parse_event(data: dict) -> EngineEvent | None:
    """The typed event of an ``{"event": …}`` line, or None when it is malformed or unknown
    (every field must be there and of its type; nothing is guessed)."""
    kind = data.get("event")
    if kind == "progress":
        stage, fraction = data.get("stage"), data.get("fraction")
        if isinstance(stage, str) and _finite(fraction):
            try:
                return ProgressEvent(EngineProgressStage.parse(stage), min(1.0, max(0.0, float(fraction))))
            except ValueError:
                return None
    elif kind == "capture":
        seconds, level, silent = data.get("seconds"), data.get("level_rms"), data.get("silent")
        if _is_num(seconds) and _is_num(level) and isinstance(silent, bool):
            if math.isfinite(seconds) and seconds >= 0 and math.isfinite(level):
                return CaptureEvent(float(seconds), min(1.0, max(0.0, float(level))), silent)
    elif kind == "capture_stopped":
        reason, seconds = data.get("reason"), data.get("seconds")
        if isinstance(reason, str) and reason in CAPTURE_STOP_REASONS and _finite(seconds) and seconds >= 0:
            return CaptureStoppedEvent(reason, float(seconds))
    elif kind == "position":
        t, playing = data.get("t"), data.get("playing")
        if _finite(t) and isinstance(playing, bool):
            return PositionEvent(float(t), playing)
    elif kind == "tuner":
        hz, midi, cents = data.get("hz"), data.get("midi"), data.get("cents")
        clarity, rms = data.get("clarity"), data.get("rms")
        if _finite(clarity) and _finite(rms):
            c_val = min(1.0, max(0.0, float(clarity)))
            r_val = min(1.0, max(0.0, float(rms)))
            if hz is None and midi is None and cents is None:
                return TunerEvent(None, None, None, c_val, r_val)
            if _finite(hz) and hz > 0 and _finite(midi) and _finite(cents):
                return TunerEvent(
                    float(hz),
                    _dart_round(float(midi)),
                    min(50.0, max(-50.0, float(cents))),
                    c_val,
                    r_val,
                )
    elif kind == "tuner_stopped":
        reason = data.get("reason")
        if isinstance(reason, str) and reason in TUNER_STOP_REASONS:
            return TunerStoppedEvent(reason)
    elif kind == "rhythm_tick":
        playing = data.get("playing")
        counting_in = data.get("counting_in")
        raw_bar = data.get("bar")
        raw_beat = data.get("beat")
        raw_step = data.get("step")
        raw_prog = data.get("step_progress")
        raw_bpm = data.get("bpm")
        if (isinstance(playing, bool) and isinstance(counting_in, bool)
                and _finite(raw_bar) and _finite(raw_beat) and _finite(raw_step)
                and _finite(raw_prog) and _finite(raw_bpm)):
            return RhythmTickEvent(
                playing=playing,
                counting_in=counting_in,
                bar=int(raw_bar),
                beat=int(raw_beat),
                step=int(raw_step),
                step_progress=min(1.0, max(0.0, float(raw_prog))),
                bpm=float(raw_bpm),
            )
    elif kind == "rhythm_stopped":
        reason = data.get("reason")
        if isinstance(reason, str) and reason in RHYTHM_STOP_REASONS:
            return RhythmStoppedEvent(reason)
    return None


def parse_reply(data: dict) -> tuple[int, dict | EngineError] | None:
    """``(id, reply)`` of a reply line (the whole dict when ok) or ``(id, EngineError)`` when it
    failed or is malformed; None when it has no int id."""
    rid = data.get("id")
    if not isinstance(rid, int) or isinstance(rid, bool):
        return None
    ok = data.get("ok")
    if not isinstance(ok, bool):
        return rid, EngineError("protocol", f'Malformed "ok" field in reply {rid}')
    if ok:
        return rid, data
    err = data.get("error")
    if isinstance(err, dict):
        code, message = err.get("code"), err.get("message")
        if (code is not None and not isinstance(code, str)) or (message is not None and not isinstance(message, str)):
            return rid, EngineError("protocol", f"Malformed error payload in reply {rid}")
        return rid, EngineError(code or "engine_error", message or "Unknown engine error")
    if err is None:
        return rid, EngineError("engine_error", f"Request {rid} failed")
    return rid, EngineError("protocol", f"Malformed error field in reply {rid}")


def encode_request(rid: int, cmd: str, params: dict | None = None) -> str:
    """One request line (with its newline)."""
    payload = {"id": rid, "cmd": cmd}
    payload.update(params or {})
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"


class EngineProtocol:
    """Request ids and stdout parsing for one engine process, without any I/O.

    ``rid, line = proto.request("load", load_params(...))`` gives the line to write;
    ``proto.feed(chunk)`` takes decoded stdout text and returns a list of
    ``("event", EngineEvent)`` and ``("reply", id, dict | EngineError)`` items. Lines longer than
    ``max_line_chars`` are dropped as they arrive (never buffered), like the Dart client.
    """

    def __init__(self, max_line_chars: int = MAX_LINE_CHARS):
        from chords.line_splitter import BoundedLineSplitter

        self.max_line_chars = max_line_chars
        self._next_id = 1
        self._out: list = []
        self._splitter = BoundedLineSplitter(max_line_chars=max_line_chars, on_line=self._on_line)

    @property
    def buffered_stdout_chars(self) -> int:
        return self._splitter.buffered_length

    def request(self, cmd: str, params: dict | None = None) -> tuple[int, str]:
        rid = self._next_id
        self._next_id += 1
        return rid, encode_request(rid, cmd, params)

    def feed(self, chunk: str) -> list:
        self._splitter.add(chunk)
        out, self._out = self._out, []
        return out

    def close(self) -> list:
        self._splitter.close()
        out, self._out = self._out, []
        return out

    def reset(self) -> None:
        self._splitter.reset()
        self._out = []

    def _on_line(self, line: str) -> None:
        item = self.parse_line(line, self.max_line_chars)
        if item is not None:
            self._out.append(item)

    @staticmethod
    def parse_line(line: str, max_line_chars: int = MAX_LINE_CHARS):
        if not line or len(line) > max_line_chars:
            return None
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            # malformed or too deeply nested engine output is skipped like any other bad line
            return None
        if not isinstance(data, dict):
            return None
        if "event" in data:
            event = parse_event(data)
            return None if event is None else ("event", event)
        reply = parse_reply(data)
        return None if reply is None else ("reply", reply[0], reply[1])


# ---------------------------------------------------------------- request parameters


def load_params(*, dest_dir: str, path: str | None = None, url: str | None = None,
                max_seconds: int | None = None) -> dict:
    params = {"path": path} if url is None else {"url": url}
    params["dest_dir"] = dest_dir
    if max_seconds is not None:
        params["max_seconds"] = max_seconds
    return params


def _beats_param(beats) -> list | None:
    if beats and len(beats) <= 5000 and all(_finite(b) and b >= 0 for b in beats):
        return [_r3(b) for b in beats]
    return None


def melody_params(beats=None, key=None, capture: str | None = None) -> dict:
    params = {}
    rounded = _beats_param(beats)
    if rounded is not None:
        params["beats"] = rounded
    if key is not None:
        params["key"] = {"root": key.root.name, "mode": _wire(key.mode)}
    if capture is not None:
        params["capture"] = capture
    return params


def _dumps_len(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def band_params(beats=None, chords=None, sections=None) -> dict:
    """``band`` parameters, kept well under the engine's 64 KiB request line."""
    params = {}
    rounded = _beats_param(beats)
    if rounded is not None:
        params["beats"] = rounded
    if sections and len(sections) <= 2000:
        params["sections"] = [{"start": _r3(s.start), "end": _r3(s.end), "kind": _wire(s.kind)} for s in sections]
    if chords and len(chords) <= 1200:
        params["chords"] = [{"start": _r3(c.start), "end": _r3(c.end), "label": c.label,
                             "confidence": _r3(c.confidence)} for c in chords]
    if "chords" in params and _dumps_len(params) > 48000:
        del params["chords"]
    if "sections" in params and _dumps_len(params) > 48000:
        del params["sections"]
    return params


def check_seek(position: float) -> dict:
    if not _finite(position) or position < 0:
        raise ValueError(f"positionSeconds must be finite and >= 0, got {position}")
    return {"position": position}


def check_speed(factor: float) -> dict:
    if not _is_num(factor) or math.isnan(factor) or factor < SPEED_MIN - 1e-9 or factor > SPEED_MAX + 1e-9:
        raise ValueError(f"speed factor must be in {SPEED_MIN}..{SPEED_MAX}, got {factor}")
    return {"factor": factor}


def loop_params(a: float | None, b: float | None) -> dict:
    if a is None and b is None:
        return {"a": None, "b": None}
    if not _finite(a) or not _finite(b) or a < 0 or b <= a:
        raise ValueError("loop requires both a and b with 0 <= a < b")
    return {"a": a, "b": b}


def capture_start_params(dest_dir: str, max_seconds: int = MAX_CAPTURE_SECONDS, stop_on_silence: bool = True) -> dict:
    if max_seconds < 1 or max_seconds > MAX_CAPTURE_SECONDS:
        raise ValueError(f"maxSeconds must be in 1..{MAX_CAPTURE_SECONDS}, got {max_seconds}")
    return {"dest_dir": dest_dir, "max_seconds": max_seconds, "stop_on_silence": stop_on_silence}


def tuner_start_params(a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None) -> dict:
    if not _finite(a4_hz) or not (TUNER_A4_MIN <= float(a4_hz) <= TUNER_A4_MAX):
        raise ValueError(f"a4_hz must be in {TUNER_A4_MIN}..{TUNER_A4_MAX}, got {a4_hz}")
    params: dict[str, float] = {"a4_hz": float(a4_hz)}
    if min_hz is not None:
        if not _finite(min_hz) or not (28.0 <= float(min_hz) <= 1400.0):
            raise ValueError(f"min_hz must be in 28..1400, got {min_hz}")
        params["min_hz"] = float(min_hz)
    if max_hz is not None:
        if not _finite(max_hz) or not (28.0 <= float(max_hz) <= 1400.0):
            raise ValueError(f"max_hz must be in 28..1400, got {max_hz}")
        params["max_hz"] = float(max_hz)
    if min_hz is not None and max_hz is not None and float(min_hz) + 1.0 > float(max_hz):
        raise ValueError(f"min_hz ({min_hz}) must be at least 1 Hz below max_hz ({max_hz})")
    return params


def play_tone_params(hz: float, instrument: str = "guitar", duration: float = 2.2) -> dict:
    if not _finite(hz) or not (TONE_HZ_MIN <= float(hz) <= TONE_HZ_MAX):
        raise ValueError(f"hz must be in {TONE_HZ_MIN}..{TONE_HZ_MAX}, got {hz}")
    if not isinstance(instrument, str) or instrument not in TONE_INSTRUMENTS:
        raise ValueError(f"instrument must be one of {sorted(TONE_INSTRUMENTS)}, got {instrument!r}")
    if not _finite(duration) or not (TONE_DURATION_MIN <= float(duration) <= TONE_DURATION_MAX):
        raise ValueError(f"duration must be in {TONE_DURATION_MIN}..{TONE_DURATION_MAX}, got {duration}")
    return {"hz": float(hz), "instrument": instrument, "duration": float(duration)}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


RHYTHM_RAMP_MAX_BARS = 16
RHYTHM_RAMP_MAX_STEP_BPM = 20.0


def _flat_ramp(params: dict, ramp: dict | None) -> None:
    """The engine's wire shape of the tempo ramp: flat ``ramp_bars`` / ``ramp_step_bpm`` /
    ``ramp_max_bpm`` (``ramp_bars: 0`` = off). ``ramp`` is ``{"bars", "step_bpm", "max_bpm"}``
    (model.dart's ``{"every_bars", "step_bpm", "target_bpm"}`` too); values are clamped."""
    if not isinstance(ramp, dict):
        raise ValueError(f"ramp must be a dict, got {ramp!r}")
    bars = ramp.get("bars", ramp.get("every_bars", ramp.get("ramp_bars")))
    step = ramp.get("step_bpm", ramp.get("ramp_step_bpm"))
    top = ramp.get("max_bpm", ramp.get("target_bpm", ramp.get("ramp_max_bpm")))
    for name, v in (("bars", bars), ("step_bpm", step), ("max_bpm", top)):
        if v is not None and (isinstance(v, bool) or not _finite(v)):
            raise ValueError(f"ramp {name} must be a finite number, got {v!r}")
    if bars is not None:
        params["ramp_bars"] = int(min(RHYTHM_RAMP_MAX_BARS, max(0, int(bars))))
    if step is not None:
        params["ramp_step_bpm"] = float(min(RHYTHM_RAMP_MAX_STEP_BPM, max(0.0, float(step))))
    if top is not None:
        params["ramp_max_bpm"] = float(min(RHYTHM_BPM_MAX, max(RHYTHM_BPM_MIN, float(top))))


def _rhythm_volume(params: dict, volume: float | None) -> None:
    if volume is None:
        return
    if isinstance(volume, bool) or not _finite(volume) or not (0.0 <= float(volume) <= 1.0):
        raise ValueError(f"volume must be in 0.0..1.0, got {volume!r}")
    params["volume"] = float(volume)


def _rhythm_kit(params: dict, kit: str | None) -> None:
    if kit is None:
        return
    if not isinstance(kit, str) or kit not in RHYTHM_KITS:
        raise ValueError(f"kit must be one of {list(RHYTHM_KITS)}, got {kit!r}")
    params["kit"] = kit


def rhythm_start_params(
    *,
    bpm: float,
    beats_per_bar: int,
    beat_unit: int = 4,
    subdivision: int = 2,
    swing: float = 0.0,
    count_in_bars: int = 0,
    steps: list[dict],
    mutes: dict[str, bool] | None = None,
    volumes: dict[str, float] | None = None,
    chord_freqs: list[float] | None = None,
    ramp: dict | None = None,
    volume: float | None = None,
    kit: str | None = None,
) -> dict:
    if not _finite(bpm) or not (RHYTHM_BPM_MIN <= float(bpm) <= RHYTHM_BPM_MAX):
        raise ValueError(f"bpm must be in {RHYTHM_BPM_MIN}..{RHYTHM_BPM_MAX}, got {bpm}")
    if not _is_int(beats_per_bar) or not (2 <= beats_per_bar <= 12):
        raise ValueError(f"beats_per_bar must be in 2..12, got {beats_per_bar}")
    if not _is_int(beat_unit) or beat_unit not in (4, 8):
        raise ValueError(f"beat_unit must be 4 or 8, got {beat_unit}")
    if not _is_int(subdivision) or not (1 <= subdivision <= 4):
        raise ValueError(f"subdivision must be in 1..4, got {subdivision}")
    if not _finite(swing) or not (0.0 <= float(swing) <= 0.5):
        raise ValueError(f"swing must be in 0.0..0.5, got {swing}")
    if not _is_int(count_in_bars) or not (0 <= count_in_bars <= 2):
        raise ValueError(f"count_in_bars must be in 0..2, got {count_in_bars}")
    step_list = list(steps)
    if not step_list or len(step_list) > 192:
        raise ValueError(f"steps length must be in 1..192, got {len(step_list)}")
    params: dict = {
        "bpm": float(bpm),
        "beats_per_bar": beats_per_bar,
        "beat_unit": beat_unit,
        "subdivision": subdivision,
        "swing": float(swing),
        "count_in_bars": count_in_bars,
        "steps": step_list,
    }
    if mutes is not None:
        params["mutes"] = dict(mutes)
    if volumes is not None:
        params["volumes"] = dict(volumes)
    if chord_freqs is not None:
        params["chord_freqs"] = [float(f) for f in chord_freqs]
    if ramp is not None:
        _flat_ramp(params, ramp)
    _rhythm_volume(params, volume)
    _rhythm_kit(params, kit)
    return params


def rhythm_update_params(
    *,
    bpm: float | None = None,
    beats_per_bar: int | None = None,
    beat_unit: int | None = None,
    subdivision: int | None = None,
    swing: float | None = None,
    steps: list[dict] | None = None,
    mutes: dict[str, bool] | None = None,
    volumes: dict[str, float] | None = None,
    chord_freqs: list[float] | None = None,
    ramp: dict | None = None,
    clear_ramp: bool = False,
    volume: float | None = None,
    kit: str | None = None,
) -> dict:
    params: dict = {}
    if bpm is not None:
        if not _finite(bpm) or not (RHYTHM_BPM_MIN <= float(bpm) <= RHYTHM_BPM_MAX):
            raise ValueError(f"bpm must be in {RHYTHM_BPM_MIN}..{RHYTHM_BPM_MAX}, got {bpm}")
        params["bpm"] = float(bpm)
    if beats_per_bar is not None:
        if not _is_int(beats_per_bar) or not (2 <= beats_per_bar <= 12):
            raise ValueError(f"beats_per_bar must be in 2..12, got {beats_per_bar}")
        params["beats_per_bar"] = beats_per_bar
    if beat_unit is not None:
        if not _is_int(beat_unit) or beat_unit not in (4, 8):
            raise ValueError(f"beat_unit must be 4 or 8, got {beat_unit}")
        params["beat_unit"] = beat_unit
    if subdivision is not None:
        if not _is_int(subdivision) or not (1 <= subdivision <= 4):
            raise ValueError(f"subdivision must be in 1..4, got {subdivision}")
        params["subdivision"] = subdivision
    if swing is not None:
        if not _finite(swing) or not (0.0 <= float(swing) <= 0.5):
            raise ValueError(f"swing must be in 0.0..0.5, got {swing}")
        params["swing"] = float(swing)
    if steps is not None:
        step_list = list(steps)
        if not step_list or len(step_list) > 192:
            raise ValueError(f"steps length must be in 1..192, got {len(step_list)}")
        params["steps"] = step_list
    if mutes is not None:
        params["mutes"] = dict(mutes)
    if volumes is not None:
        params["volumes"] = dict(volumes)
    if chord_freqs is not None:
        params["chord_freqs"] = [float(f) for f in chord_freqs]
    if clear_ramp:
        params["ramp_bars"] = 0
    elif ramp is not None:
        _flat_ramp(params, ramp)
    _rhythm_volume(params, volume)
    _rhythm_kit(params, kit)
    return params


def rhythm_preview_hit_params(
    *,
    kind: str,
    velocity: float = 0.85,
    chord_freqs: list[float] | None = None,
    kit: str | None = None,
) -> dict:
    if not isinstance(kind, str) or kind not in RHYTHM_PREVIEW_KINDS:
        raise ValueError(f"kind must be one of {sorted(RHYTHM_PREVIEW_KINDS)}, got {kind!r}")
    if not _finite(velocity) or not (0.0 <= float(velocity) <= 1.0):
        raise ValueError(f"velocity must be in 0.0..1.0, got {velocity}")
    params: dict = {"kind": kind, "velocity": float(velocity)}
    if chord_freqs is not None:
        params["chord_freqs"] = [float(f) for f in chord_freqs]
    _rhythm_kit(params, kit)
    return params


def youtube_search_params(query: str, limit: int = 6, max_seconds: int | None = None) -> dict:
    params = {"query": query, "limit": limit}
    if max_seconds is not None:
        params["max_seconds"] = max_seconds
    return params


# ---------------------------------------------------------------- reply decoders


def _decode(what: str, fn, reply: dict):
    try:
        return fn(reply)
    except EngineError:
        raise
    except Exception as error:  # noqa: BLE001 - any malformed field is a protocol error
        raise EngineError("protocol", f"Invalid {what} reply: {error}") from error


def decode_hello(reply: dict) -> EngineHello:
    return _decode("hello", EngineHello.from_json, reply)


def decode_load(reply: dict) -> EngineLoadResult:
    return _decode("load", EngineLoadResult.from_json, reply)


def decode_analysis(reply: dict) -> AnalysisResult:
    return _decode("analyse", AnalysisResult.from_json, reply)


def decode_melody(reply: dict) -> Melody:
    return _decode("melody", Melody.from_json, reply)


def decode_band(reply: dict) -> BandAnalysis:
    return _decode("band", BandAnalysis.from_json, reply)


def decode_videos(reply: dict) -> list:
    raw = reply.get("videos")
    if not isinstance(raw, list):
        return []
    return [v for v in (YouTubeVideo.try_from_json(item) for item in raw) if v is not None]


# ---------------------------------------------------------------- FakeEngine


def _empty(cls):
    value = getattr(cls, "empty")
    return value() if callable(value) and not isinstance(value, cls) else value


def _default_analysis() -> AnalysisResult:
    from chords.song import TimedChord

    return AnalysisResult(
        tempo_bpm=120.0,
        beats=[0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5],
        downbeats=[0.0, 2.0],
        chords=[TimedChord(start=0.0, end=2.0, label="G", confidence=0.95),
                TimedChord(start=2.0, end=4.0, label="C", confidence=0.92)],
    )


class FakeEngine:
    """Deterministic in-memory engine for tests (synchronous methods; events go to listeners)."""

    def __init__(self, hello_result: EngineHello | None = None, load_result: EngineLoadResult | None = None,
                 analysis_result: AnalysisResult | None = None):
        self.hello_result = hello_result or EngineHello("0.1.0-fake", ("wav", "flac", "mp3", "ogg", "m4a"), True)
        self.load_result = load_result or EngineLoadResult(title="Fake Song", duration=180.0, sample_rate=22050,
                                                           audio_path="/tmp/audio.m4a")
        self.analysis_result = analysis_result if analysis_result is not None else _default_analysis()
        self.melody_result: Melody | None = None
        self.band_result: BandAnalysis | None = None
        self.next_error: EngineError | None = None
        self.command_errors: dict[str, EngineError] = {}
        self.commands: list[dict] = []
        self.playing = False
        self.position = 0.0
        self.speed = 1.0
        self.loop_range: tuple[float, float] | None = None
        self.disposed = False
        self.muted_channels: tuple = ()
        self.search_results: list[YouTubeVideo] = []
        self.capture_result = EngineLoadResult(duration=30.0, sample_rate=48000, audio_path="/tmp/audio.wav")
        self.capturing = False
        self.tuning = False
        self.tuner_a4_hz = 440.0
        self.playing_tone_hz: float | None = None
        self.playing_tone_instrument: str | None = None
        self.rhythm_playing = False
        self.rhythm_bpm = 120.0
        self.rhythm_steps: list[dict] = []
        self.rhythm_volume: float | None = None
        self.rhythm_kit: str = "acoustic"
        #: the last rhythm_start / rhythm_update wire params (what the engine would read)
        self.rhythm_params: dict = {}
        self._listeners: list = []
        self._closed = False

    # -- events
    def listen(self, callback, kind: type | None = None):
        """Calls ``callback(event)`` for each event (of ``kind`` only, when given); returns a
        function that stops it."""
        entry = (callback, kind)
        self._listeners.append(entry)

        def cancel():
            if entry in self._listeners:
                self._listeners.remove(entry)
        return cancel

    def _emit(self, event: EngineEvent) -> None:
        if self._closed:
            return
        for callback, kind in list(self._listeners):
            if kind is None or isinstance(event, kind):
                callback(event)

    def emit_progress(self, stage: EngineProgressStage, fraction: float) -> None:
        self._emit(ProgressEvent(stage, fraction))

    def emit_position(self, t: float, is_playing: bool) -> None:
        self.position = t
        self.playing = is_playing
        self._emit(PositionEvent(t, is_playing))

    def emit_capture(self, seconds: float, level: float, silent: bool = False) -> None:
        self._emit(CaptureEvent(seconds, level, silent))

    def emit_capture_stopped(self, reason: str = "silence", seconds: float = 30.0) -> None:
        self._emit(CaptureStoppedEvent(reason, seconds))

    def emit_exited(self, code: int = 1) -> None:
        """As if the engine process had ended by itself."""
        self.playing = False
        self.capturing = False
        self.tuning = False
        self.rhythm_playing = False
        self.playing_tone_hz = None
        self._emit(EngineExitedEvent(code))

    def emit_tuner(self, *, hz: float | None = None, midi: int | None = None,
                   cents: float | None = None, clarity: float = 0.94, rms: float = 0.14) -> None:
        self._emit(TunerEvent(hz=hz, midi=midi, cents=cents, clarity=clarity, rms=rms))

    def emit_tuner_stopped(self, reason: str = "source_ended") -> None:
        self.tuning = False
        self._emit(TunerStoppedEvent(reason))

    def rhythm_tick_events(self, callback):
        """Subscribes ``callback`` to :class:`RhythmTickEvent`s; returns an unsubscribe callable."""
        return self.listen(callback, RhythmTickEvent)

    def rhythm_stopped_events(self, callback):
        """Subscribes ``callback`` to :class:`RhythmStoppedEvent`s; returns an unsubscribe callable."""
        return self.listen(callback, RhythmStoppedEvent)

    def emit_rhythm_tick(
        self,
        *,
        playing: bool = True,
        counting_in: bool = False,
        bar: int = 1,
        beat: int = 1,
        step: int = 0,
        step_progress: float = 0.0,
        bpm: float | None = None,
    ) -> None:
        self.rhythm_playing = playing
        if bpm is not None:
            self.rhythm_bpm = float(bpm)
        self._emit(RhythmTickEvent(
            playing=playing,
            counting_in=counting_in,
            bar=bar,
            beat=beat,
            step=step,
            step_progress=float(step_progress),
            bpm=self.rhythm_bpm if bpm is None else float(bpm),
        ))

    def emit_rhythm_stopped(self, reason: str = "audio_error") -> None:
        self.rhythm_playing = False
        self._emit(RhythmStoppedEvent(reason))

    def _check(self, cmd: str, params: dict | None = None) -> None:
        if self.disposed:
            raise EngineError("disposed", "FakeEngine disposed")
        record = {"cmd": cmd}
        record.update(params or {})
        self.commands.append(record)
        one_shot = self.next_error
        if one_shot is not None:
            self.next_error = None
            raise one_shot
        mapped = self.command_errors.get(cmd)
        if mapped is not None:
            raise mapped

    # -- commands
    def hello(self) -> EngineHello:
        self._check("hello")
        return self.hello_result

    def load_file(self, path: str, *, dest_dir: str, max_seconds: int | None = None) -> EngineLoadResult:
        self._check("load", load_params(path=path, dest_dir=dest_dir, max_seconds=max_seconds))
        self.emit_progress(EngineProgressStage.decode, 0.5)
        self.emit_progress(EngineProgressStage.decode, 1.0)
        return self.load_result

    def load_url(self, url: str, *, dest_dir: str, max_seconds: int | None = None) -> EngineLoadResult:
        self._check("load", load_params(url=url, dest_dir=dest_dir, max_seconds=max_seconds))
        self.emit_progress(EngineProgressStage.download, 0.5)
        self.emit_progress(EngineProgressStage.download, 1.0)
        self.emit_progress(EngineProgressStage.decode, 1.0)
        return self.load_result

    def analyse(self, capture: str | None = None) -> AnalysisResult:
        self._check("analyse", {} if capture is None else {"capture": capture})
        self.emit_progress(EngineProgressStage.analyse, 0.5)
        self.emit_progress(EngineProgressStage.analyse, 1.0)
        return self.analysis_result

    def melody(self, beats=None, key=None, capture: str | None = None) -> Melody:
        params = {}
        if beats is not None:
            params["beats"] = list(beats)
        if key is not None:
            params["key"] = {"root": key.root.name, "mode": _wire(key.mode)}
        if capture is not None:
            params["capture"] = capture
        self._check("melody", params)
        self.emit_progress(EngineProgressStage.melody, 0.5)
        self.emit_progress(EngineProgressStage.melody, 1.0)
        if self.melody_result is not None:
            return self.melody_result
        own = getattr(self.analysis_result, "melody", None)
        return own if own is not None else _empty(Melody)

    def band(self, beats=None, chords=None, sections=None) -> BandAnalysis:
        params = {k: v for k, v in (("beats", beats), ("chords", chords), ("sections", sections)) if v is not None}
        self._check("band", params)
        self.emit_progress(EngineProgressStage.band, 0.5)
        self.emit_progress(EngineProgressStage.band, 1.0)
        if self.band_result is not None:
            return self.band_result
        own = getattr(self.analysis_result, "band", None)
        return own if own is not None else _empty(BandAnalysis)

    def play(self) -> None:
        self._check("play")
        self.emit_position(self.position, True)

    def pause(self) -> None:
        self._check("pause")
        self.emit_position(self.position, False)

    def seek(self, position_seconds: float) -> None:
        params = check_seek(position_seconds)
        self._check("seek", params)
        self.emit_position(position_seconds, self.playing)

    def set_speed(self, factor: float) -> None:
        params = check_speed(factor)
        self._check("speed", params)
        self.speed = factor

    def set_loop(self, a: float | None, b: float | None) -> None:
        params = loop_params(a, b)
        self._check("loop", params)
        self.loop_range = None if a is None else (a, b)

    def set_mix(self, muted) -> None:
        self._check("set_mix", {"muted": list(muted)})
        self.muted_channels = tuple(muted)

    def search_youtube(self, query: str, limit: int = 6, max_seconds: int | None = None) -> list:
        self._check("youtube_search", youtube_search_params(query, limit, max_seconds))
        return list(self.search_results[:limit])

    def cancel(self) -> None:
        self._check("cancel")

    def capture_start(self, *, dest_dir: str, max_seconds: int = MAX_CAPTURE_SECONDS,
                      stop_on_silence: bool = True) -> None:
        params = capture_start_params(dest_dir, max_seconds, stop_on_silence)
        self._check("capture_start", params)
        if self.capturing or getattr(self, "tuning", False):
            raise EngineError("busy", "Another audio capture or tuner session is active")
        # as the engine: our own playback pauses while recording
        self.playing = False
        self.playing_tone_hz = None
        self.capturing = True

    def capture_stop(self) -> EngineLoadResult:
        self._check("capture_stop")
        self.capturing = False
        return self.capture_result

    def capture_cancel(self) -> None:
        self._check("capture_cancel")
        self.capturing = False

    def tuner_start(self, *, a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None) -> None:
        params = tuner_start_params(a4_hz, min_hz=min_hz, max_hz=max_hz)
        self._check("tuner_start", params)
        if self.capturing or getattr(self, "tuning", False):
            raise EngineError("busy", "Another audio capture or tuner session is active")
        self.playing = False
        self.tuning = True
        self.tuner_a4_hz = float(a4_hz)
        self.tuner_min_hz = float(min_hz) if min_hz is not None else None
        self.tuner_max_hz = float(max_hz) if max_hz is not None else None

    def tuner_stop(self) -> None:
        self._check("tuner_stop")
        self.tuning = False

    def play_tone(self, *, hz: float, instrument: str = "guitar", duration: float = 2.2) -> None:
        params = play_tone_params(hz, instrument, duration)
        self._check("play_tone", params)
        if self.capturing:
            raise EngineError("busy", "Desktop capture is active")
        self.playing_tone_hz = float(hz)
        self.playing_tone_instrument = instrument

    def stop_tone(self) -> None:
        self._check("stop_tone")
        self.playing_tone_hz = None
        self.playing_tone_instrument = None

    def rhythm_start(
        self,
        *,
        bpm: float,
        beats_per_bar: int,
        beat_unit: int = 4,
        subdivision: int = 2,
        swing: float = 0.0,
        count_in_bars: int = 0,
        steps: list[dict],
        mutes: dict[str, bool] | None = None,
        volumes: dict[str, float] | None = None,
        chord_freqs: list[float] | None = None,
        ramp: dict | None = None,
        volume: float | None = None,
        kit: str | None = None,
    ) -> None:
        params = rhythm_start_params(
            bpm=bpm,
            beats_per_bar=beats_per_bar,
            beat_unit=beat_unit,
            subdivision=subdivision,
            swing=swing,
            count_in_bars=count_in_bars,
            steps=steps,
            mutes=mutes,
            volumes=volumes,
            chord_freqs=chord_freqs,
            ramp=ramp,
            volume=volume,
            kit=kit,
        )
        self._check("rhythm_start", params)
        self.rhythm_params = params
        if volume is not None:
            self.rhythm_volume = float(volume)
        self.rhythm_kit = kit if kit is not None else "acoustic"
        if self.capturing:
            raise EngineError("busy", "Another audio capture session is active")
        self.playing = False
        self.tuning = False
        self.playing_tone_hz = None
        self.rhythm_playing = True
        self.rhythm_bpm = float(bpm)
        self.rhythm_steps = list(steps)

    def rhythm_update(
        self,
        *,
        bpm: float | None = None,
        beats_per_bar: int | None = None,
        beat_unit: int | None = None,
        subdivision: int | None = None,
        swing: float | None = None,
        steps: list[dict] | None = None,
        mutes: dict[str, bool] | None = None,
        volumes: dict[str, float] | None = None,
        chord_freqs: list[float] | None = None,
        ramp: dict | None = None,
        clear_ramp: bool = False,
        volume: float | None = None,
        kit: str | None = None,
    ) -> bool:
        params = rhythm_update_params(
            bpm=bpm,
            beats_per_bar=beats_per_bar,
            beat_unit=beat_unit,
            subdivision=subdivision,
            swing=swing,
            steps=steps,
            mutes=mutes,
            volumes=volumes,
            chord_freqs=chord_freqs,
            ramp=ramp,
            clear_ramp=clear_ramp,
            volume=volume,
            kit=kit,
        )
        self._check("rhythm_update", params)
        self.rhythm_params = params
        if bpm is not None:
            self.rhythm_bpm = float(bpm)
        if steps is not None:
            self.rhythm_steps = list(steps)
        if volume is not None:
            self.rhythm_volume = float(volume)
        if kit is not None:
            self.rhythm_kit = kit
        return self.rhythm_playing

    def rhythm_stop(self) -> None:
        self._check("rhythm_stop")
        self.rhythm_playing = False

    def rhythm_preview_hit(
        self,
        *,
        kind: str,
        velocity: float = 0.85,
        chord_freqs: list[float] | None = None,
        kit: str | None = None,
    ) -> None:
        params = rhythm_preview_hit_params(kind=kind, velocity=velocity, chord_freqs=chord_freqs, kit=kit)
        self._check("rhythm_preview_hit", params)

    def quit(self) -> None:
        self._check("quit")
        self.playing = False
        self.capturing = False
        self.tuning = False
        self.rhythm_playing = False
        self.playing_tone_hz = None

    def dispose(self) -> None:
        self.disposed = True
        self.playing = False
        self.capturing = False
        self.tuning = False
        self.rhythm_playing = False
        self.playing_tone_hz = None
        self._closed = True
        self._listeners.clear()
