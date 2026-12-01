"""XDG paths and private-file primitives (port of maprisma_core_kit files.dart).

Private folders are created ``0700`` from the first moment, files ``0600``; writes are atomic
(exclusive ``O_CREAT|O_EXCL|O_NOFOLLOW`` temp file, fsync, rename); reads are bounded, non-blocking
and never follow a final symlink unless asked to. Standard library only.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import secrets
import shlex
import stat
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import Path

__all__ = [
    "user_home", "xdg_config_home", "xdg_data_home", "xdg_state_home", "xdg_cache_home",
    "chmod_path", "make_private_folder", "require_private_folder", "own_regular_file",
    "file_type", "read_regular_bytes", "read_regular_no_follow", "atomic_private_write_bytes",
    "atomic_private_write", "write_new_private", "copy_private_file", "exclusive_lock", "FileLock",
    "open_export_folder", "write_new_private_at", "unlink_if_same_at", "safe_export_name",
]

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_NOCTTY = getattr(os, "O_NOCTTY", 0)
_O_PATH = getattr(os, "O_PATH", 0)
_COPY_CHUNK = 1024 * 1024
_TEMP_ATTEMPTS = 16
_EXPORT_BAD_CHARS = re.compile(r"[/\\\x00-\x1f\x7f-\x9f]")


def _text(path) -> str:
    """Any path (str, bytes, PathLike) as ``str``: bytes are ``os.fsdecode``d, never ``str()``ed
    (that would make a file literally named "b'...'"). TypeError for other objects."""
    return os.fsdecode(os.fspath(path))


def _bare(path) -> str:
    """``path`` as a string without trailing slashes ("/" stays "/"), so ``lstat`` sees a final
    symlink as a link (``lstat("link/")`` would follow it). Raises ValueError on a NUL byte."""
    text = _text(path)
    if "\x00" in text:
        raise ValueError("path contains a NUL byte")
    stripped = text.rstrip("/")
    return stripped if stripped else ("/" if text.startswith("/") else text)


def _bare_or_error(path) -> str:
    """Like :func:`_bare`, but a NUL byte is an ``OSError(EINVAL)`` (what callers already catch)."""
    try:
        return _bare(path)
    except ValueError as error:
        raise OSError(errno.EINVAL, "Path contains a NUL byte", _text(path).replace("\x00", "\\0")) from error


def _env(env):
    return os.environ if env is None else env


def user_home(env=None) -> str:
    """``$HOME`` (``/`` when empty)."""
    home = _env(env).get("HOME", "") or ""
    return home if home else "/"


def _xdg_dir(key: str, fallback: str, env=None) -> str:
    e = _env(env)
    value = e.get(key, "") or ""
    if value.startswith("/"):
        return value
    return os.path.join(user_home(e), fallback)


def xdg_config_home(env=None) -> str:
    return _xdg_dir("XDG_CONFIG_HOME", ".config", env)


def xdg_data_home(env=None) -> str:
    return _xdg_dir("XDG_DATA_HOME", os.path.join(".local", "share"), env)


def xdg_state_home(env=None) -> str:
    return _xdg_dir("XDG_STATE_HOME", os.path.join(".local", "state"), env)


def xdg_cache_home(env=None) -> str:
    return _xdg_dir("XDG_CACHE_HOME", ".cache", env)


def chmod_path(path: str, mode: int) -> bool:
    """chmod of a real directory or regular file, never through a symlink (the inode is pinned with
    an ``O_NOFOLLOW`` descriptor first, so a swap after the check cannot redirect it); False on
    failure, for a link and for other file types."""
    try:
        bare = _bare(path)
    except ValueError:
        return False
    if _O_PATH:
        try:
            fd = os.open(bare, _O_PATH | _O_NOFOLLOW | _O_CLOEXEC)
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                return False
            try:
                os.chmod(f"/proc/self/fd/{fd}", mode)
                return True
            except OSError:
                pass  # no /proc: fall back to a readable descriptor
        finally:
            os.close(fd)
    try:
        fd = os.open(bare, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_NOCTTY | _O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return False
        os.fchmod(fd, mode)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def file_type(path: str) -> str:
    """'file', 'directory', 'link', 'other' or 'notFound' (never follows a symlink, also not with a
    trailing slash; a path with a NUL byte is 'notFound')."""
    try:
        st = os.lstat(_bare(path))
    except (OSError, ValueError):
        return "notFound"
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    if stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def make_private_folder(path: str) -> None:
    """Creates ``path`` with mode 0700 (parents as usual). An existing directory is left alone;
    a symlink or file there is refused (FileExistsError), also when ``path`` ends in a slash."""
    path = _bare_or_error(path)
    there = file_type(path)
    if there == "directory":
        return
    if there != "notFound":
        raise FileExistsError(17, "File exists", path)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        if file_type(path) != "directory":
            raise
        return
    chmod_path(path, 0o700)  # the umask may have taken owner bits; never follows a swapped-in link


def require_private_folder(path: str) -> None:
    """Raises PermissionError unless ``path`` is a real own directory with mode exactly 0700."""
    try:
        st = os.lstat(_bare(path))
    except (OSError, ValueError) as error:
        raise PermissionError(13, "Expected own private 0700 folder", path) from error
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError(13, "Expected own private 0700 folder", path)


def own_regular_file(path: str) -> bool:
    """A single-linked regular file owned by this account (no symlink followed)."""
    try:
        st = os.lstat(_bare(path))
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1


def read_regular_bytes(path: str, max_bytes: int = 512 * 1024, follow: bool = False,
                       require_owner: bool = False) -> bytes | None:
    """Bounded non-blocking read of a regular file; None when missing, not regular, too big or
    (with ``require_owner``) not this account's single-linked file."""
    if max_bytes < 0:
        raise ValueError("Invalid file size limit.")
    try:
        path = _bare(path) if not follow else _text(path)
        if "\x00" in path:
            return None
        if not follow and file_type(path) != "file":
            return None
        flags = os.O_RDONLY | _O_NONBLOCK | _O_NOCTTY | _O_CLOEXEC | (0 if follow else _O_NOFOLLOW)
        fd = os.open(path, flags)
    except (OSError, ValueError, TypeError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        if require_owner and (st.st_uid != os.getuid() or st.st_nlink != 1):
            return None
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(max_bytes + 1 - total, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def read_regular_no_follow(path: str, max_bytes: int = 512 * 1024, require_owner: bool = False) -> str:
    """Bounded UTF-8 text read without following a final symlink; '' when unreadable."""
    data = read_regular_bytes(path, max_bytes=max_bytes, follow=False, require_owner=require_owner)
    return "" if data is None else data.decode("utf-8", errors="replace")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("write failed")
        view = view[written:]


def _parent_of(path: str, private_folder: bool) -> str:
    parent = os.path.dirname(os.path.abspath(path))
    if file_type(parent) == "notFound":
        make_private_folder(parent)
    if private_folder:
        require_private_folder(parent)
    return parent


def _open_temp(path: str, parent: str) -> tuple[int, str]:
    """A new exclusive ``O_NOFOLLOW`` 0600 temp file next to ``path`` with a random name."""
    base = os.path.basename(path)
    for _ in range(_TEMP_ATTEMPTS):
        temp = os.path.join(parent, f".{base}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
        except FileExistsError:
            continue
        return fd, temp
    raise FileExistsError(errno.EEXIST, "Could not create a unique temp file", path)


def _publish(fd: int, temp: str, path: str, fill) -> None:
    """Runs ``fill(fd)``, fsyncs, renames ``temp`` over ``path``; the temp file is removed on failure."""
    published = False
    try:
        os.fchmod(fd, 0o600)
        fill(fd)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.rename(temp, path)
        published = True
    finally:
        if fd >= 0:
            os.close(fd)
        if not published:
            try:
                os.unlink(temp)
            except OSError:
                pass


def atomic_private_write_bytes(path: str, data: bytes, private_folder: bool = False) -> None:
    """Exclusive O_NOFOLLOW temp file (0600 before the first byte, random unique name), fsynced,
    then renamed over ``path``. The parent folder is created 0700 when missing."""
    path = _bare_or_error(path)
    parent = _parent_of(path, private_folder)
    fd, temp = _open_temp(path, parent)
    payload = bytes(data)
    _publish(fd, temp, path, lambda out: _write_all(out, payload))


def copy_private_file(src: str, dest: str, max_bytes: int, *, follow: bool = True, private_folder: bool = False,
                      cancel=None) -> bool:
    """Streams the regular file ``src`` into ``dest`` (atomic like :func:`atomic_private_write_bytes`,
    1 MiB at a time, so memory stays bounded). False when ``src`` is missing, not a regular file
    (FIFOs are never opened blocking) or larger than ``max_bytes``. ``follow=False`` refuses a
    final symlink. ``cancel`` (anything with ``is_set()``) stops the copy: InterruptedError, nothing
    published. Raises OSError when ``dest`` cannot be written."""
    if max_bytes < 0:
        raise ValueError("Invalid file size limit.")
    try:
        src = _bare(src) if not follow else _text(src)
        if "\x00" in src:
            return False
        if not follow and file_type(src) != "file":
            return False
        flags = os.O_RDONLY | _O_NONBLOCK | _O_NOCTTY | _O_CLOEXEC | (0 if follow else _O_NOFOLLOW)
        in_fd = os.open(src, flags)
    except (OSError, ValueError, TypeError):
        return False
    try:
        try:
            st = os.fstat(in_fd)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return False
        dest = _bare_or_error(dest)
        parent = _parent_of(dest, private_folder)
        out_fd, temp = _open_temp(dest, parent)
        too_big = []

        def fill(out: int) -> None:
            total = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError(errno.EINTR, "Copy cancelled", src)
                chunk = os.read(in_fd, _COPY_CHUNK)
                if not chunk:
                    return
                total += len(chunk)
                if total > max_bytes:  # grew while copying
                    too_big.append(True)
                    raise OSError(errno.EFBIG, "File grew past the size limit", src)
                _write_all(out, chunk)

        try:
            _publish(out_fd, temp, dest, fill)
        except OSError:
            if too_big:
                return False
            raise
        return True
    finally:
        os.close(in_fd)


def atomic_private_write(path: str, text: str, private_folder: bool = False) -> None:
    atomic_private_write_bytes(path, text.encode("utf-8"), private_folder=private_folder)


def write_new_private(path: str, data: bytes) -> None:
    """Creates a new 0600 file (never through a symlink, never over an existing file), fsynced;
    removed again when writing fails."""
    path = _bare_or_error(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
    ok = False
    try:
        _write_all(fd, bytes(data))
        os.fsync(fd)
        ok = True
    finally:
        os.close(fd)
        if not ok:
            try:
                os.unlink(path)
            except OSError:
                pass


def safe_export_name(text: str, *, fallback: str = "song", max_chars: int = 80, max_bytes: int = 120) -> str:
    """Sanitize a user-facing export filename stem consistently:
    strips path separators, C0/C1 control chars (``\\x00-\\x1f``, ``\\x7f-\\x9f``), and invisible/bidi
    format characters (e.g. U+202E RLO, U+200B ZWSP), while preserving spaces and UTF-8 letters."""
    raw = str(text or "")
    # Drop Unicode format / bidi / control / surrogate / private-use / unassigned invisibles.
    cleaned = "".join(
        " " if _EXPORT_BAD_CHARS.match(ch) else ("" if unicodedata.category(ch) in ("Cf", "Cs", "Co", "Cn") else ch)
        for ch in raw
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or cleaned.startswith("."):
        return fallback
    cleaned = cleaned[:max_chars]
    while len(cleaned.encode("utf-8")) > max_bytes:
        cleaned = cleaned[:-1]
    cleaned = cleaned.rstrip()
    if not cleaned or cleaned.startswith("."):
        return fallback
    return cleaned


def open_export_folder(path: str) -> int:
    """Creates ``path`` with 0700 only when missing (never silently ``chmod``s an existing user
    directory), opens it with ``O_DIRECTORY | O_NOFOLLOW``, and verifies via ``fstat`` that it is
    owned by the current user and not group/world-writable."""
    bare = _bare_or_error(path)
    if file_type(bare) == "notFound":
        make_private_folder(bare)
    fd = os.open(bare, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "Export path is not a directory", bare)
        if st.st_uid != os.getuid():
            raise PermissionError(errno.EACCES, f"Export folder is not owned by you: {bare}", bare)
        if (st.st_mode & 0o022) != 0:
            raise PermissionError(
                errno.EACCES,
                f"Export folder is writable by others; fix with: chmod 700 {shlex.quote(bare)}",
                bare,
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def unlink_if_same_at(dir_fd: int, filename: str, identity: tuple[int, int]) -> None:
    """Unlinks ``filename`` in ``dir_fd`` only if its ``(st_dev, st_ino)`` still matches ``identity``."""
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
        if (st.st_dev, st.st_ino) == identity:
            os.unlink(filename, dir_fd=dir_fd)
    except OSError:
        pass


def write_new_private_at(dir_fd: int, filename: str, data: bytes) -> tuple[int, int]:
    """Creates a new 0600 file ``filename`` inside open directory ``dir_fd`` (``O_CREAT|O_EXCL|O_NOFOLLOW``),
    fsyncs it, and returns its ``(st_dev, st_ino)`` identity. Rolls back via inode check on write failure."""
    if not filename or "/" in filename or "\x00" in filename or filename in (".", ".."):
        raise OSError(errno.EINVAL, "Invalid export filename", filename)
    fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600, dir_fd=dir_fd)
    ok = False
    identity: tuple[int, int] | None = None
    try:
        st = os.fstat(fd)
        identity = (st.st_dev, st.st_ino)
        _write_all(fd, bytes(data))
        os.fsync(fd)
        ok = True
        return identity
    finally:
        os.close(fd)
        if not ok and identity is not None:
            unlink_if_same_at(dir_fd, filename, identity)


class FileLock:
    """An exclusive advisory lock on ``path`` (``fcntl.flock``), re-entrant within one process.

    The lock file is opened ``O_CREAT|O_RDWR|O_NOFOLLOW`` 0600 and never truncated or removed (its
    contents are not used). Several ``FileLock`` objects for the same file share one in-process
    lock, so nested ``with`` blocks, even through different objects or through a symlinked folder,
    never deadlock; other processes (the CLI and the window) wait for each other.

    The in-process registry is keyed on the real path of the folder plus the file name (one key
    per lock file however it is spelled) and an entry is dropped when its last user leaves, so it
    never grows with every path ever locked."""

    _registry: dict[tuple, list] = {}   # key → [RLock, depth, fd, users (entered or waiting)]
    _registry_lock = threading.Lock()

    def __init__(self, path):
        given = os.path.abspath(_bare_or_error(path))
        folder, name = os.path.split(given)
        real_folder = os.path.realpath(folder)
        self.key = (real_folder, name)
        self.path = os.path.join(real_folder, name)

    def _join(self) -> list:
        with FileLock._registry_lock:
            state = FileLock._registry.get(self.key)
            if state is None:
                state = FileLock._registry[self.key] = [threading.RLock(), 0, -1, 0]
            state[3] += 1
            return state

    def _leave(self, state: list) -> None:
        with FileLock._registry_lock:
            state[3] -= 1
            if state[3] <= 0 and FileLock._registry.get(self.key) is state:
                del FileLock._registry[self.key]

    def __enter__(self) -> "FileLock":
        state = self._join()
        lock = state[0]
        try:
            lock.acquire()
        except BaseException:
            self._leave(state)
            raise
        try:
            if state[1] == 0:
                parent = os.path.dirname(self.path)
                if file_type(parent) == "notFound":
                    make_private_folder(parent)
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC | _O_NOCTTY, 0o600)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                        raise PermissionError(errno.EACCES, "Lock file is not an own regular file", self.path)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except BaseException:
                    os.close(fd)
                    raise
                state[2] = fd
            state[1] += 1
        except BaseException:
            lock.release()
            self._leave(state)
            raise
        return self

    def __exit__(self, *exc) -> None:
        with FileLock._registry_lock:
            state = FileLock._registry[self.key]   # still there: this thread is one of its users
        try:
            state[1] -= 1
            if state[1] == 0:
                fd, state[2] = state[2], -1
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        finally:
            state[0].release()
            self._leave(state)


@contextmanager
def exclusive_lock(path: str):
    """``with exclusive_lock(p):`` — :class:`FileLock` as a context manager."""
    with FileLock(path) as held:
        yield held


def private_dir_path(path) -> Path:  # small convenience for callers using pathlib
    make_private_folder(path)
    chmod_path(path, 0o700)
    return Path(_text(path))
