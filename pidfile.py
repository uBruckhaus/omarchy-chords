"""PID file for the single Chords instance, kept in a private per-user directory.

The record is only ``pid:starttime``. Whoever reads it must still check the
process against the plugin's own interpreter and script, never against paths
taken from the record itself.
"""
import os
import secrets
import stat
from pathlib import Path

PID_NAME = "chords.pid"
REQUEST_NAME = "chords-request"
STATUS_DIR_NAME = "omarchy-chords"


def is_private_dir(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) & 0o077 == 0)


def private_dir():
    """Return a directory only this user can write to, or None."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and is_private_dir(runtime_dir):
        return Path(runtime_dir)
    fallback = Path("/tmp") / f"chords-{os.getuid()}"
    try:
        fallback.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    # A directory someone else created (or a symlink) under that name is refused.
    return fallback if is_private_dir(fallback) else None


def pid_file():
    directory = private_dir()
    return directory / PID_NAME if directory else None


def process_starttime(pid):
    try:
        with open(f"/proc/{pid}/stat", "r") as f:
            content = f.read()
        return content[content.rfind(")") + 2:].split()[19]
    except (OSError, IndexError):
        return ""


def write(pid=None):
    """Publish ``pid:starttime`` atomically: a private temp file (O_EXCL, no links followed) renamed
    over the PID file, so a concurrent chords-toggle never reads a half-written record."""
    path = pid_file()
    if path is None:
        return
    pid = pid or os.getpid()
    data = f"{pid}:{process_starttime(pid)}\n".encode("ascii")
    for _ in range(8):
        tmp = path.parent / f".chords-pid.{os.getpid()}.{secrets.token_hex(4)}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return
    raise FileExistsError(str(path))


def read():
    """Return (pid, starttime) from a regular file this user owns, else None."""
    path = pid_file()
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 128:
            return None
        parts = f.read(129)[:128].decode("ascii", "replace").splitlines()[:1] or [""]
        parts = parts[0].strip().split(":")
    if not parts[0].isdigit():
        return None
    return int(parts[0]), parts[1] if len(parts) > 1 else ""


def remove_if_own(pid=None):
    """Delete the PID file only if it still names this process."""
    pid = pid or os.getpid()
    record = read()
    if record and record[0] == pid and record[1] in ("", process_starttime(pid)):
        pid_file().unlink(missing_ok=True)


MAX_REQUEST = 64 * 1024


def take_request():
    """The words a second start left for the running window (NUL-separated, written by chords-toggle
    into the private directory), removed after reading; [] when there is none or it is not ours."""
    directory = private_dir()
    if directory is None:
        return []
    path = directory / REQUEST_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return []
    try:
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_REQUEST:
                return []
            data = f.read(MAX_REQUEST + 1)[:MAX_REQUEST]
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    words = [w.decode("utf-8", "replace") for w in data.split(b"\0") if w]
    return words[:16]


def status_file():
    """Where the window tells the bar icon whether it plays: ``$XDG_RUNTIME_DIR/chords-status.json``,
    the one place BarWidget.qml reads. None (no status, the icon stays plain) when that directory is
    not private: the /tmp fallback of the PID file is a place the bar icon never looks."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isabs(runtime_dir) and is_private_dir(runtime_dir):
        return Path(runtime_dir) / "chords-status.json"
    return None


def engine_left_status(pid, starttime):
    """The bar status the window leaves when it ends but its engine process was not confirmed gone
    (``EngineClient.dispose_sync``): that process may still hold the microphone, so the icon shows it
    in use. ``pid``/``starttime`` name the engine instead of the window: BarWidget.qml keeps the icon
    green only while /proc/<pid>/stat exists with that start time (field 22), and plain once the engine
    is gone or the pid belongs to another process; a new window writes its own status over it."""
    return {"running": True, "visible": False, "playing": False, "busy": False, "listening": False,
            "microphone": True, "title": "", "pid": int(pid), "starttime": str(starttime)}
