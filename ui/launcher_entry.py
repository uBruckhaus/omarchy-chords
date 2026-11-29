"""The app-launcher entry: a managed `org.omarchy.chords.desktop` in ~/.local/share/applications and
its icon in ~/.local/share/icons/hicolor/scalable/apps (Settings › Window › Show in the app launcher).
Opt-in: the Library asks once ("Show Chords in the app launcher?"); nothing is written before "Add".

Both files carry the marker "Managed by ubruckhaus.chords". A file of the same name without the
marker belongs to someone else: it is never replaced and never deleted. Writes are atomic (a temp
file made with O_EXCL|O_NOFOLLOW in the same folder, then renamed) and world-readable (0644), as
launcher entries are. `TryExec` names chords-toggle, so launchers hide the entry once the plugin
folder is gone. Standard library only; call `sync()` off the GTK main loop.
"""
from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path

MARKER = "Managed by ubruckhaus.chords"
APP_ID = "org.omarchy.chords"
DESKTOP_NAME = f"{APP_ID}.desktop"
ICON_NAME = APP_ID
SOURCE_ICON = "com.maprisma.Chords.svg"
MAX_READ = 256 * 1024
MIME_TYPES = ("audio/mpeg", "audio/flac", "audio/x-flac", "audio/ogg", "audio/wav", "audio/x-wav", "audio/mp4",
              "audio/x-m4a")
KEYWORDS = ("chords", "guitar", "piano", "bass", "ukulele", "tabs", "practice", "music", "song", "transpose", "capo")
COMMENT = "Find the chords of a song and practise along"


def data_home(env=None) -> Path:
    env = os.environ if env is None else env
    xdg = env.get("XDG_DATA_HOME") or ""
    if xdg.startswith("/"):
        return Path(xdg)
    return Path(env.get("HOME") or os.path.expanduser("~")) / ".local" / "share"


def desktop_path(env=None) -> Path:
    return data_home(env) / "applications" / DESKTOP_NAME


def icon_path(env=None) -> Path:
    return data_home(env) / "icons" / "hicolor" / "scalable" / "apps" / f"{ICON_NAME}.svg"


# --- desktop entry text --------------------------------------------------------------------------------

def _value(text: str) -> str:
    """A desktop entry string value: backslash escapes, one line."""
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")


_EXEC_RESERVED = re.compile(r'[\s"\'\\><~|&;$*?#()`]')


def _exec_arg(arg: str) -> str:
    """One Exec argument (quoted when it has reserved characters, as the spec asks), then escaped
    as a string value."""
    if _EXEC_RESERVED.search(arg):
        arg = '"' + re.sub(r'(["`$\\])', r"\\\1", arg) + '"'
    return _value(arg.replace("%", "%%"))


def desktop_text(toggle: str, names: dict[str, str] | None = None, comments: dict[str, str] | None = None) -> str:
    """The entry for chords-toggle at the absolute path `toggle` (names/comments: {lang: text})."""
    if not toggle.startswith("/") or any(c in toggle for c in "\n\r\x00"):
        raise ValueError("chords-toggle must be an absolute path on one line")
    lines = [f"# {MARKER}: written by the Chords plugin (Settings › Window › Show in the app launcher).",
             "# Edit or remove the first line to keep your own version.",
             "[Desktop Entry]", "Type=Application", "Version=1.5", "Name=Chords"]
    for lang, name in sorted((names or {}).items()):
        if name and name != "Chords" and re.fullmatch(r"[a-z]{2}", lang):
            lines.append(f"Name[{lang}]={_value(name)}")
    lines.append(f"Comment={_value(COMMENT)}")
    for lang, text in sorted((comments or {}).items()):
        if text and text != COMMENT and re.fullmatch(r"[a-z]{2}", lang):
            lines.append(f"Comment[{lang}]={_value(text)}")
    lines += [f"Exec={_exec_arg(toggle)} %U",
              f"TryExec={_value(toggle)}",
              f"Icon={ICON_NAME}",
              f"StartupWMClass={APP_ID}",
              "Terminal=false",
              "Categories=Audio;Music;Education;",
              "MimeType=" + "".join(f"{m};" for m in MIME_TYPES),
              "Keywords=" + "".join(f"{k};" for k in KEYWORDS),
              "StartupNotify=true"]
    return "\n".join(lines) + "\n"


def icon_bytes(source: bytes) -> bytes:
    """The plugin's SVG with the marker as an XML comment (after the XML declaration, if any)."""
    comment = f"<!-- {MARKER} -->\n".encode()
    m = re.match(rb"\s*<\?xml[^>]*\?>\s*", source)
    if m:
        return source[:m.end()] + comment + source[m.end():]
    return comment + source


# --- files ---------------------------------------------------------------------------------------------

def _state(path: Path) -> tuple[str, bytes | None]:
    """("absent" | "managed" | "foreign", content): a link, a folder or a file without the marker is
    "foreign" (left alone)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "foreign", None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_READ:
        return "foreign", None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return "foreign", None
    try:
        # the file opened is the one checked: a folder or link swapped in meanwhile is foreign
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_READ:
            return "foreign", None
        chunks, left = [], MAX_READ + 1
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return "foreign", None
    finally:
        os.close(fd)
    if len(data) > MAX_READ:
        return "foreign", None
    head = data[:2048]
    if MARKER.encode() in head:
        return "managed", data
    return "foreign", data


def _write(path: Path, data: bytes) -> None:
    """Atomic 0644 write: temp file in the same folder (O_EXCL|O_NOFOLLOW), fsync, rename."""
    folder = path.parent
    folder.mkdir(parents=True, exist_ok=True)
    for _ in range(8):
        tmp = folder / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o644)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp, path)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return
    raise FileExistsError(str(path))


def _put(path: Path, data: bytes) -> str:
    state, old = _state(path)
    if state == "foreign":
        return "skipped"
    if old == data:
        return "unchanged"
    _write(path, data)
    return "created" if state == "absent" else "updated"


def _drop(path: Path) -> str:
    state, _old = _state(path)
    if state != "managed":
        return "skipped" if state == "foreign" else "absent"
    os.unlink(path)
    return "removed"


def localized(text: str) -> dict[str, str]:
    """`text` in every catalog language (chords.i18n), {lang: translation}."""
    try:
        from chords import i18n
    except ImportError:
        return {}
    out = {}
    for code in i18n.LANGUAGES:
        if code == "en":
            continue
        try:
            t = i18n.catalog_for(code).get(text)
        except Exception:  # noqa: BLE001 - a broken catalog: English only
            t = None
        if isinstance(t, str) and t.strip():
            out[code] = t.strip()
    return out


def managed_present(env=None) -> bool:
    """Whether Chords' own (marked) .desktop file is there, e.g. written by an earlier version that
    made the entry without asking. Only reads."""
    return _state(desktop_path(env))[0] == "managed"


def sync(enabled: bool, plugin_dir: str | os.PathLike, env=None) -> dict[str, str]:
    """Makes the launcher entry and icon match the setting: written (or updated) when `enabled`,
    removed when not; unmanaged files are never touched. Returns {"desktop": …, "icon": …} with
    created / updated / unchanged / removed / absent / skipped."""
    plugin = Path(plugin_dir)
    desktop, icon = desktop_path(env), icon_path(env)
    if not enabled:
        return {"desktop": _drop(desktop), "icon": _drop(icon)}
    toggle = os.path.realpath(plugin / "chords-toggle")
    result = {"desktop": _put(desktop, desktop_text(toggle, localized("Chords"), localized(COMMENT)).encode("utf-8"))}
    try:
        source = (plugin / "icons" / SOURCE_ICON).read_bytes()
    except OSError:
        result["icon"] = "absent"
        return result
    result["icon"] = _put(icon, icon_bytes(source))
    return result
