"""Small helpers for the Chords window: bounded commands, Hyprland queries,
notifications and the bounded clipboard read for text fields. No GTK here."""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from pathlib import Path
import threading

import corners

MAX_COMMAND_OUTPUT_BYTES = 256 * 1024
MAX_PASTE_TEXT_BYTES = 8 * 1024
MAX_FIELD_CHARS = 2000
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_URL_BAD = re.compile(r"[\x00-\x20\x7f-\x9f\s]")   # no spaces, newlines or control characters in an address


def plain_text(text, limit: int = 500) -> str:
    """Untrusted text for a label or a notification: no control characters, no markup, capped."""
    text = _CONTROL.sub("", str(text or ""))
    text = text.replace("<", "‹").replace(">", "›").replace("&", "+")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _read_bounded_output_ex(argv: list[str], max_bytes: int = MAX_COMMAND_OUTPUT_BYTES,
                            timeout: float = 10.0) -> tuple[bytes, bool, bool]:
    """Run argv (no shell); stdout with a hard byte cap and deadline.
    Returns ``(data, ok, over)`` where ``over`` is True when stdout exceeded ``max_bytes``."""
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        return b"", False, False
    chunks: list[bytes] = []
    state = {"total": 0, "over": False, "err": False}

    def reader():
        try:
            while True:
                want = min(65536, max_bytes - state["total"] + 1)
                chunk = proc.stdout.read(want)
                if not chunk:
                    break
                if state["total"] + len(chunk) > max_bytes:
                    state["over"] = True
                    proc.kill()
                    break
                state["total"] += len(chunk)
                chunks.append(chunk)
        except (OSError, ValueError):
            state["err"] = True

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(timeout)
    timed_out = thread.is_alive()
    if timed_out:
        proc.kill()
        thread.join(1.0)
    try:
        code = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        proc.send_signal(signal.SIGKILL)
        code = -1
    try:
        proc.stdout.close()
    except OSError:
        pass
    ok = code == 0 and not timed_out and not state["over"] and not state["err"]
    return b"".join(chunks), ok, state["over"]


def read_bounded_output(argv: list[str], max_bytes: int = MAX_COMMAND_OUTPUT_BYTES,
                        timeout: float = 10.0) -> tuple[bytes, bool]:
    """Run argv (no shell); stdout with a hard byte cap and deadline. ok only on exit 0 in bounds."""
    out, ok, _over = _read_bounded_output_ex(argv, max_bytes=max_bytes, timeout=timeout)
    return out, ok


def cursor_position() -> tuple[int, int] | None:
    raw, ok = read_bounded_output(["hyprctl", "cursorpos", "-j"], max_bytes=4096, timeout=1.0)
    if not ok:
        return None
    try:
        data = json.loads(raw)
        return int(data["x"]), int(data["y"])
    except (ValueError, KeyError, TypeError):
        return None


def hyprland_rounding() -> int | None:
    out, _ok = read_bounded_output(["hyprctl", "getoption", "decoration:rounding", "-j"],
                                   max_bytes=4096, timeout=2.0)
    return corners.parse_rounding(out.decode("utf-8", "replace"))


def spawn_detached(argv: list[str]) -> bool:
    """Start argv (no shell, own session, no stdio) without waiting for it; a daemon thread reaps it
    when it ends, so no zombie is left behind. False when it could not be started."""
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except (OSError, ValueError):
        return False
    threading.Thread(target=proc.wait, name="chords-reap", daemon=True).start()
    return True


def notify(title: str, body: str = "") -> bool:
    """A desktop notification (notify-send, argv; `--` so a title starting with "-" is no option)."""
    # the icon as a file of the plugin (an icon name only resolves where the launcher entry put it)
    icon = str(Path(__file__).resolve().parent / "icons" / "com.maprisma.Chords.svg")
    return spawn_detached(["notify-send", "-a", "Chords", "-i", icon, "--",
                           plain_text(title, 200) or "Chords", plain_text(body)])


def clipboard_text() -> str | None:
    """The clipboard's text, at most MAX_PASTE_TEXT_BYTES (None when longer), '' when empty."""
    out, ok, over = _read_bounded_output_ex(["wl-paste", "--no-newline", "--type", "text"],
                                            max_bytes=MAX_PASTE_TEXT_BYTES, timeout=2.0)
    if over:
        return None
    if not ok:
        return ""
    return _CONTROL.sub(" ", out.decode("utf-8", "replace"))


def open_url(url: str) -> bool:
    """Open an https address in the browser (xdg-open, argv, detached). Anything else is refused."""
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 4096 or _URL_BAD.search(url) \
            or len(url) <= len("https://"):
        return False
    return spawn_detached(["xdg-open", url])


def private_runtime_ok(path: str | None) -> bool:
    if not path or not os.path.isabs(path):
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    import stat
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0


def open_folder(path) -> bool:
    """Open one of the plugin's own folders (screenshots) in the file manager (xdg-open, argv, detached)."""
    try:
        uri = Path(path).as_uri()
    except ValueError:
        return False
    return spawn_detached(["xdg-open", uri])
