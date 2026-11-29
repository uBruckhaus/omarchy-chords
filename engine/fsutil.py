"""Safe file writing in a library folder: never follow symlinks, private
modes, atomic rename, and temporary files that are removed on exit
(port of ``fsutil.rs``)."""

from __future__ import annotations

import os
import stat
import threading
import time

from .protocol import IO, EngineError

_TEMPS: list[str] = []
_TEMPS_LOCK = threading.Lock()


def _io(msg: str) -> EngineError:
    return EngineError(IO, msg)


def clean_dir(d: str) -> str:
    """Normalise a folder path: ``..`` is refused, ``.`` and trailing slashes
    are dropped. lstat(2) follows a symlink when the path ends in ``/``, ``/.``
    or ``..``, so every symlink check must run on the cleaned path."""
    if not isinstance(d, str) or "\0" in d:
        raise _io("invalid folder path")
    parts = d.split("/")
    out: list[str] = []
    for p in parts:
        if p == "..":
            raise _io(f"{d}: `..` is not allowed")
        if p in ("", "."):
            continue
        out.append(p)
    absolute = d.startswith("/")
    if not out:
        if absolute:
            return "/"
        raise _io("empty folder path")
    joined = "/".join(out)
    return "/" + joined if absolute else joined


def check_real_dir(d: str) -> None:
    """``d`` must exist as a real directory (not a symlink to one)."""
    d = clean_dir(d)
    try:
        st = os.lstat(d)
    except OSError as e:
        raise _io(f"{d}: {e.strerror or e}") from None
    if stat.S_ISLNK(st.st_mode):
        raise _io(f"{d} is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise _io(f"{d} is not a directory")


def ensure_real_dir(d: str) -> None:
    """Create ``d`` (mode 0700) when missing, then check it is a real directory."""
    d = clean_dir(d)
    try:
        os.lstat(d)
    except OSError:
        try:
            _makedirs_private(d)
        except OSError as e:
            raise _io(f"cannot create {d}: {e.strerror or e}") from None
    check_real_dir(d)


def _makedirs_private(d: str) -> None:
    parent = os.path.dirname(d)
    if parent and parent != d:
        try:
            os.lstat(parent)
        except FileNotFoundError:
            _makedirs_private(parent)
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass


def is_regular_nonempty(p: str) -> bool:
    """A regular, non-empty file at ``p`` that is not a symlink."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def create_temp(target: str) -> tuple[int, str]:
    """A fresh temporary file next to ``target`` (``O_CREAT|O_EXCL|O_NOFOLLOW``,
    mode 0600), registered for cleanup. Returns ``(fd, path)``."""
    d = os.path.dirname(target)
    if not d:
        raise _io("target has no folder")
    check_real_dir(d)
    name = os.path.basename(target) or "file"
    tmp = os.path.join(d, f".{name}.{os.getpid()}.{time.time_ns()}.part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
    except OSError as e:
        raise _io(f"cannot write {tmp}: {e.strerror or e}") from None
    try:
        os.fchmod(fd, 0o600)  # umask may have removed bits; never add any
    except OSError:
        pass
    with _TEMPS_LOCK:
        _TEMPS.append(tmp)
    return fd, tmp


def _unregister(tmp: str) -> None:
    with _TEMPS_LOCK:
        try:
            _TEMPS.remove(tmp)
        except ValueError:
            pass


def discard(tmp: str) -> None:
    """Remove a temporary file."""
    try:
        os.unlink(tmp)
    except OSError:
        pass
    _unregister(tmp)


def commit(tmp: str, target: str) -> None:
    """Rename the temporary file over ``target``. rename(2) replaces a symlink
    at the target itself and never follows it."""
    try:
        os.rename(tmp, target)
    except OSError as e:
        discard(tmp)
        raise _io(f"cannot save {target}: {e.strerror or e}") from None
    _unregister(tmp)


def write_all(fd: int, data) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def write_atomic(target: str, data: bytes) -> None:
    """Write ``data`` to ``target`` atomically and privately."""
    fd, tmp = create_temp(target)
    try:
        write_all(fd, data)
        os.fsync(fd)
    except OSError as e:
        os.close(fd)
        discard(tmp)
        raise _io(f"write error: {e.strerror or e}") from None
    os.close(fd)
    commit(tmp, target)


def cleanup_all() -> None:
    """Remove every temporary file still in flight (called before exit)."""
    cleanup_where(lambda _p: True)


def cleanup_all_now() -> None:
    """Exit-path cleanup that never blocks: safe inside a signal handler.

    A SIGTERM may arrive while the main thread already holds ``_TEMPS_LOCK``
    (inside :func:`cleanup_where`), and a plain ``with _TEMPS_LOCK`` in the
    handler would then wait for itself forever. Take the lock only when it is
    free; otherwise unlink a snapshot of the list without it (a list copy is
    atomic under the GIL, and unlinking a name twice is harmless)."""
    got = _TEMPS_LOCK.acquire(blocking=False)
    try:
        for p in list(_TEMPS):
            try:
                os.unlink(p)
            except OSError:
                pass
        if got:
            _TEMPS.clear()
    finally:
        if got:
            _TEMPS_LOCK.release()


def cleanup_where(pred) -> None:
    with _TEMPS_LOCK:
        keep = []
        for p in _TEMPS:
            if pred(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            else:
                keep.append(p)
        _TEMPS[:] = keep


def temps_in_flight() -> list[str]:
    with _TEMPS_LOCK:
        return list(_TEMPS)


def read_bounded(path: str, cap: int) -> bytes | None:
    """Read a regular file (no symlink) of at most ``cap`` bytes, else ``None``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return None
        chunks = []
        total = 0
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            total += len(b)
            if total > cap:
                return None
            chunks.append(b)
        return b"".join(chunks)
    finally:
        os.close(fd)
