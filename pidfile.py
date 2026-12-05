"""PID file for the single Chords instance, kept in a private per-user directory.

The record is only ``pid:starttime``. Whoever reads it must still check the
process against the plugin's own interpreter and script, never against paths
taken from the record itself.
"""
import json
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
    """Field 22 of /proc/<pid>/stat (start time in clock ticks since boot), "" when it cannot be read:
    one bounded ASCII read (a process name may hold any bytes), never an exception."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as f:
            content = f.read(4096)
        return content[content.rfind(")") + 2:].split()[19]
    except Exception:  # noqa: BLE001 - unreadable is "no such process"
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



def left_engine_entry(pid, starttime):
    """The status's ``left_engine``: an engine process a window could not confirm gone when it ended
    (``EngineClient.dispose_sync``). It may still hold the microphone, so BarWidget.qml keeps the icon
    green while /proc/<pid>/stat exists with that start time (field 22), and every later window carries
    it into its own status while that holds (``carried_left_engine``, ``alive_left_engine``)."""
    return {"microphone": True, "pid": int(pid), "starttime": str(starttime)}


def alive_left_engine(entry):
    """``entry`` while its process still runs with its start time; None when it is gone, its pid now
    belongs to another process, or the entry is malformed. One bounded read of /proc/<pid>/stat."""
    if not isinstance(entry, dict):
        return None
    pid, start = entry.get("pid"), entry.get("starttime")
    if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start.isdigit() or len(start) > 20:
        return None
    if process_starttime(pid) != start:
        return None
    return left_engine_entry(pid, start)


def carried_left_engine(path):
    """The ``left_engine`` of the status file a window left at ``path``, while it is alive; read once by
    a new window before its first status replaces the file (a bounded read, no links followed)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        data = os.read(fd, 65537)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > 65536:
        return None
    try:
        status = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):        # UnicodeDecodeError and JSONDecodeError are ValueErrors
        return None
    return alive_left_engine(status.get("left_engine")) if isinstance(status, dict) else None
