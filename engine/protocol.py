"""JSON-lines protocol: request parsing, replies, events, error codes and a
bounded line reader for stdin (port of ``protocol.rs``)."""

from __future__ import annotations

import json
import math
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

#: Longest accepted request line in bytes (newline excluded).
MAX_LINE = 2 * 1024 * 1024

# Machine-readable error codes sent in ``error.code``.
UNSUPPORTED_FORMAT = "unsupported_format"
YOUTUBE_UNAVAILABLE = "youtube_unavailable"
NETWORK = "network"
TOO_LONG = "too_long"
NO_AUDIO_DEVICE = "no_audio_device"
CANCELLED = "cancelled"
BAD_REQUEST = "bad_request"
UNKNOWN_CMD = "unknown_cmd"
NO_TRACK = "no_track"
BUSY = "busy"
IO = "io"
INTERNAL = "internal"
NOTHING_CAPTURED = "nothing_captured"
NOT_CAPTURING = "not_capturing"

ERROR_CODES = frozenset({
    UNSUPPORTED_FORMAT, YOUTUBE_UNAVAILABLE, NETWORK, TOO_LONG, NO_AUDIO_DEVICE, CANCELLED,
    BAD_REQUEST, UNKNOWN_CMD, NO_TRACK, BUSY, IO, INTERNAL, NOTHING_CAPTURED, NOT_CAPTURING,
})


class EngineError(Exception):
    """An error that becomes an ``ok:false`` reply."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def round3(x: float) -> float:
    """Round to 3 decimals, halves away from zero (like Rust's ``f64::round``)."""
    return math.copysign(math.floor(abs(x) * 1000.0 + 0.5), x) / 1000.0


def round_to(x: float, scale: float) -> float:
    return math.copysign(math.floor(abs(x) * scale + 0.5), x) / scale


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


@dataclass
class Request:
    id: Any
    cmd: str
    params: dict = field(default_factory=dict)

    def str_param(self, name: str) -> str | None:
        v = self.params.get(name)
        if v is None:
            return None
        if isinstance(v, str):
            return v
        raise EngineError(BAD_REQUEST, f"`{name}` must be a string")

    def f64_param(self, name: str) -> float | None:
        v = self.params.get(name)
        if v is None:
            return None
        if _is_number(v):
            x = float(v)
            if math.isfinite(x):
                return x
        raise EngineError(BAD_REQUEST, f"`{name}` must be a number")


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def parse_request(line: str) -> Request:
    """Parse one request line. On failure raises :class:`BadLine` with the
    reply to send (with the id if one could be recovered, else ``None``)."""
    try:
        v = json.loads(line, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as e:
        raise BadLine(error_reply(None, EngineError(BAD_REQUEST, f"invalid JSON: {e}"))) from None
    if not isinstance(v, dict):
        raise BadLine(error_reply(None, EngineError(BAD_REQUEST, "request must be a JSON object")))
    rid = v.pop("id", None)
    if not (_is_number(rid) or isinstance(rid, str)):
        raise BadLine(error_reply(None, EngineError(BAD_REQUEST, "request needs an `id` (number)")))
    cmd = v.pop("cmd", None)
    if not isinstance(cmd, str):
        raise BadLine(error_reply(rid, EngineError(BAD_REQUEST, "request needs a `cmd` (string)")))
    return Request(rid, cmd, v)


class BadLine(Exception):
    def __init__(self, reply: dict):
        super().__init__(reply.get("error", {}).get("message", "bad request"))
        self.reply = reply


def ok_reply(rid: Any, fields: dict | None) -> dict:
    m: dict = {"id": rid, "ok": True}
    if isinstance(fields, dict):
        for k, v in fields.items():
            if k not in ("id", "ok"):
                m[k] = v
    return m


def error_reply(rid: Any, e: EngineError) -> dict:
    return {"id": rid, "ok": False, "error": {"code": e.code, "message": e.message}}


def event(name: str, fields: dict | None = None) -> dict:
    m: dict = {"event": name}
    if isinstance(fields, dict):
        for k, v in fields.items():
            if k != "event":
                m[k] = v
    return m


def encode(v: dict) -> str:
    """One JSON line (sorted keys like serde_json's default map, no NaN).

    A lone surrogate (from a broken ``\\udXXX`` escape in a YouTube title, say)
    cannot be written as UTF-8: it becomes U+FFFD, so the reply still goes out."""
    line = json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        line = line.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return line


class Out:
    """Where replies and events go. Thread-safe; one line per value."""

    def __init__(self, write_line: Callable[[str], None]):
        self._write = write_line
        self._lock = threading.Lock()

    @classmethod
    def stdout(cls, fd: int | None = None) -> "Out":
        """Writes to the process stdout (or ``fd``), one line per message. A
        broken pipe means the parent is gone: clean up and exit quietly."""
        if fd is None:
            fd = sys.stdout.fileno()

        def write(line: str) -> None:
            data = memoryview(line.encode("utf-8") + b"\n")
            try:
                while data:
                    n = os.write(fd, data)
                    data = data[n:]
            except OSError:
                from . import fsutil
                fsutil.cleanup_all_now()
                os._exit(0)

        return cls(write)

    def send(self, v: dict) -> None:
        try:
            line = encode(v)
        except (ValueError, TypeError) as e:
            if "id" in v and "event" not in v:
                line = encode(error_reply(v.get("id"), EngineError(INTERNAL, f"reply could not be encoded: {e}")))
            else:
                return
        with self._lock:
            self._write(line)

    def reply_ok(self, rid: Any, fields: dict | None) -> None:
        self.send(ok_reply(rid, fields))

    def reply_err(self, rid: Any, e: EngineError) -> None:
        self.send(error_reply(rid, e))


# --------------------------------------------------------------- line reader

TOO_LONG_LINE = object()
EOF = object()


def read_bounded_line(r, max_len: int = MAX_LINE):
    """Read one line of at most ``max_len`` bytes from the binary reader ``r``.

    Returns the text, :data:`TOO_LONG_LINE` (the line was longer and has been
    skipped without buffering it) or :data:`EOF`."""
    # One extra byte for a CR before the newline, one for the newline.
    chunk = r.readline(max_len + 2)
    if not chunk:
        return EOF
    if not chunk.endswith(b"\n") and len(chunk) >= max_len + 2:
        # Overflow: consume the rest of the line.
        while True:
            rest = r.readline(65536)
            if not rest or rest.endswith(b"\n"):
                return TOO_LONG_LINE
    if chunk.endswith(b"\n"):
        chunk = chunk[:-1]
    if chunk.endswith(b"\r"):
        chunk = chunk[:-1]
    if len(chunk) > max_len:
        return TOO_LONG_LINE
    return chunk.decode("utf-8", "replace")
