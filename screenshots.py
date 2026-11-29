"""F12: save a picture of the Chords window into ~/Pictures/Chords, with an optional note beside it.

The picture is the window as GTK draws it (rendered in-process by the window, as the original's
RepaintBoundary.toImage), so no screenshot program runs; this module only writes the PNG safely."""
from __future__ import annotations

import os
import stat
from datetime import datetime
from pathlib import Path


def default_folder() -> Path:
    return Path.home() / "Pictures" / "Chords"


def key_enabled(settings: dict) -> bool:
    return settings.get("screenshot_key") is not False   # on unless turned off (as in Maprisma Launcher)


def valid_folder_setting(value) -> bool:
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 4096 or \
            any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    path = Path(value)
    if any(part in (".", "..") for part in value.split("/")):
        return False
    current = Path("/")
    for part in path.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return False
    return True


def folder_from_settings(settings: dict) -> Path:
    value = settings.get("screenshot_folder")
    return Path(value) if valid_folder_setting(value) else default_folder()


MAX_SHOT = 256 * 1024 * 1024     # a PNG of the window is far smaller


def save_png(png: bytes, folder: Path | None = None, now: datetime | None = None) -> Path:
    """Save one PNG through a handle on the folder: the folder must be yours and closed to others'
    writes, the name is created exclusively and never follows a link."""
    if not png or len(png) > MAX_SHOT or not bytes(png[:8]) == b"\x89PNG\r\n\x1a\n":
        raise ValueError("no usable screenshot")
    folder = folder or default_folder()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("the screenshot folder must be yours and not writable by others")
        _close_default(folder, dir_fd, info.st_mode)
        stamp = (now or datetime.now()).strftime("%Y-%m-%d-%H-%M-%S")
        stem, suffix = f"chords-{stamp}", 1
        while True:
            name = f"{stem}.png" if suffix == 1 else f"{stem}-{suffix}.png"
            suffix += 1
            if _taken(dir_fd, name[:-4] + ".txt"):
                continue
            try:
                target = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                                 dir_fd=dir_fd)
                break
            except FileExistsError:
                continue
        try:
            _write_all(target, bytes(png))
            os.fsync(target)
        except BaseException:
            os.close(target)
            os.unlink(name, dir_fd=dir_fd)      # nothing cut off is left or reported as saved
            raise
        os.close(target)
        return folder / name
    finally:
        os.close(dir_fd)


def _write_all(fd: int, data: bytes):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("the screenshot could not be written")
        view = view[written:]


def _close_default(folder: Path, dir_fd: int, mode: int):
    """Chords' own default folder: nobody else may even list the pictures' names. A folder
    chosen in the settings keeps its permissions."""
    if mode & 0o077 and folder == default_folder():
        os.fchmod(dir_fd, 0o700)


def _private_folder(folder: Path) -> int:
    """A handle on a screenshot folder that is yours and closed to others (no link)."""
    dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(dir_fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        os.close(dir_fd)
        raise ValueError("the screenshot folder must be yours and not writable by others")
    return dir_fd


def _taken(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def save_to_settings(png: bytes, settings: dict) -> Path:
    """A custom folder that cannot be written falls back to the default."""
    folder = folder_from_settings(settings)
    try:
        return save_png(png, folder)
    except (OSError, ValueError):
        if folder == default_folder():
            raise
        return save_png(png, default_folder())


def save_note(picture: Path, note: str) -> Path | None:
    """Write an optional short note beside the screenshot, never replacing one."""
    note = note.strip()
    if not note:
        return None
    if len(note) > 1000:
        raise ValueError("screenshot note is too long")
    path = picture.with_suffix(".txt")
    dir_fd = _private_folder(picture.parent)           # checked again, then written through its handle
    try:
        fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=dir_fd)
        try:
            _write_all(fd, (note + "\n").encode("utf-8"))
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            os.unlink(path.name, dir_fd=dir_fd)
            raise
        os.close(fd)
    finally:
        os.close(dir_fd)
    return path
