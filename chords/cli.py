"""``chords-core``: the core's command line, JSON on stdout (port of cli.dart).

::

  parse [<file>] [--text <sheet>] [--format auto|chordpro|chords-over-lyrics]
  simplify [<file>] [--text <sheet>] [--reduce] [--max-capo N] [--keep-key on|off]
  shape <chord> [--open on|off]
  library list [--search Q] [--sort added|added_asc|title|title_desc|last_played]
               [--tag T] [--source youtube|file|paste|ai|capture] [--favourite]
               [--artist A] [--style S] [--category <id|name>] [--group artist|style|category]
  library show <id>
  library add --title T [--artist A] [--source paste|file|youtube|ai] [--url U]
              [--file F] [--text <sheet>] [--audio <path>] [--no-keep-audio]
              [--tag T]... [--favourite] [--notes N]
  library rename <id> [--title T] [--artist A]
  library tag <id> [--add T] [--remove T] [--set T1,T2]
  library favourite <id> [on|off]
  library style <id> <style|none>
  library categories <id> <category id|name>...   (none clears)
  library category list
  library category add <name> [--color #rrggbb]
  library category rename <id|name> <new name>
  library category color <id|name> <#rrggbb|none>
  library category delete <id|name>
  library delete <id>
  library undo <id>
  library trash
  library remove-audio <id>
  library size [<id>]

(``songs`` is an alias of ``library``; ``--library-dir D`` picks another library folder.)

Success: ``{"ok": true, ...}``, exit 0. Failure: ``{"ok": false, "error": code, "message": ...}``,
exit 1 (2 for usage errors).
"""

from __future__ import annotations

import json
import os
import sys

if not __package__:  # run as a script (``python3 -I chords/cli.py``): make ``chords`` importable
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chords.files import read_regular_bytes  # noqa: E402
from chords.formats import ChordPro, ChordsOverLyrics, SheetFormat, detect_format, parse_sheet  # noqa: E402
from chords.library import (SUPPORTED_AUDIO_EXTENSIONS, LibraryError, LibraryGroupBy, LibrarySort,  # noqa: E402
                            SongLibrary, SongSource, SourceKind, group_entries)
from chords.paths import ChordsPaths  # noqa: E402
from chords.shapes import GuitarShapes  # noqa: E402
from chords.simplifier import Simplifier  # noqa: E402
from chords.theory import Chord  # noqa: E402

__all__ = ["UsageError", "CliArgs", "run_cli", "main"]

_MAX_SHEET_BYTES = 4 * 1024 * 1024
_BOOLEAN_FLAGS = {"help", "reduce", "favourite", "no-keep-audio"}


class UsageError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class CliArgs:
    """Simple flag parser (``--name value``, ``--name=value``, boolean flags)."""

    def __init__(self, argv):
        self.words: list[str] = []
        self.flags: dict[str, list[str]] = {}
        i = 0
        argv = list(argv)
        while i < len(argv):
            a = argv[i]
            if a.startswith("--") and len(a) > 2:
                eq = a.find("=")
                if eq > 0:
                    key, value = a[2:eq], a[eq + 1:]
                else:
                    key = a[2:]
                    if key not in _BOOLEAN_FLAGS and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                        i += 1
                        value = argv[i]
                    else:
                        value = "on"
                self.flags.setdefault(key, []).append(value)
            else:
                self.words.append(a)
            i += 1

    def one(self, key: str) -> str | None:
        values = self.flags.get(key)
        return values[-1] if values else None

    def all(self, key: str) -> list[str]:
        return self.flags.get(key, [])

    def has(self, key: str) -> bool:
        return key in self.flags


def _parse_on_off(value: str, name: str) -> bool:
    low = value.lower()
    if low in ("on", "true", "yes", "1"):
        return True
    if low in ("off", "false", "no", "0"):
        return False
    raise UsageError(f"{name} must be on or off")


def _parse_int(value: str | None, name: str) -> int:
    try:
        return int((value or "").strip())
    except ValueError:
        raise UsageError(f"{name} must be an integer") from None


def _pretty(data) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False)


def run_cli(argv, *, paths: ChordsPaths | None = None, stdout=None, stdin_text: str | None = None,
            stdin=None, clock=None, env=None) -> int:
    """Runs one command, writes the JSON answer to ``stdout`` (default ``sys.stdout``) and returns
    the exit code. ``stdin_text`` stands in for piped input; ``env`` for ``os.environ``."""
    sink = stdout if stdout is not None else sys.stdout

    def write(data: dict) -> None:
        sink.write(_pretty(data) + "\n")

    args = CliArgs(argv)
    if not args.words or args.has("help"):
        write({"ok": True, "usage": "parse|simplify|shape|library (alias: songs)"})
        return 2 if not args.words and not args.has("help") else 0

    where = paths if paths is not None else ChordsPaths.from_environment(env)
    try:
        result = _dispatch(args, where, stdin_text=stdin_text, stdin=stdin, clock=clock)
        out = {"ok": True}
        out.update(result)
        write(out)
        return 0
    except UsageError as e:
        write({"ok": False, "error": "usage", "message": e.message})
        return 2
    except LibraryError as e:
        write({"ok": False, "error": e.code, "message": e.message})
        return 1
    except (ValueError, TypeError, KeyError) as e:
        write({"ok": False, "error": "invalid", "message": str(e)})
        return 1
    except OSError as e:
        write({"ok": False, "error": "io", "message": f"{e.strerror or e}: {e.filename or ''}"})
        return 1


def _read_sheet_input(args: CliArgs, file_word_index: int, stdin_text: str | None, stdin) -> str:
    if args.has("text"):
        return args.one("text")
    if len(args.words) > file_word_index:
        path = args.words[file_word_index]
        data = read_regular_bytes(path, max_bytes=_MAX_SHEET_BYTES, follow=True)
        if data is None:
            raise OSError(5, "Could not read file", path)
        return data.decode("utf-8", errors="replace")
    if stdin_text is not None:
        return stdin_text
    stream = stdin if stdin is not None else sys.stdin
    binary = getattr(stream, "buffer", None) if stream is not None else None
    if binary is not None:  # bytes, bounded by size, malformed UTF-8 replaced (Dart: allowMalformed)
        data = binary.read(_MAX_SHEET_BYTES + 1)
        if len(data) > _MAX_SHEET_BYTES:
            raise UsageError("The sheet on stdin is too long")
        raw = data.decode("utf-8", errors="replace")
    else:
        raw = stream.read(_MAX_SHEET_BYTES + 1) if stream is not None else ""
        if isinstance(raw, bytes):
            if len(raw) > _MAX_SHEET_BYTES:
                raise UsageError("The sheet on stdin is too long")
            raw = raw.decode("utf-8", errors="replace")
        elif len(raw) > _MAX_SHEET_BYTES:
            raise UsageError("The sheet on stdin is too long")
    if not raw:
        raise UsageError("Provide a file path, --text <sheet>, or pipe input on stdin")
    return raw


def _parse_input_text(text: str, format_flag: str | None):
    fmt_flag = (format_flag or "auto").lower()
    if fmt_flag == "auto":
        fmt = detect_format(text)
    elif fmt_flag == "chordpro":
        fmt = SheetFormat.chord_pro
    elif fmt_flag in ("chords-over-lyrics", "chordsoverlyrics", "text"):
        fmt = SheetFormat.chords_over_lyrics
    else:
        raise UsageError("--format must be auto, chordpro, or chords-over-lyrics")
    if fmt == SheetFormat.chord_pro:
        return ChordPro.parse(text)
    return ChordsOverLyrics.parse(text)


def _dispatch(args: CliArgs, paths: ChordsPaths, stdin_text, stdin, clock) -> dict:
    cmd = args.words[0]
    if cmd == "parse":
        text = _read_sheet_input(args, 1, stdin_text, stdin)
        detected = detect_format(text)
        song = _parse_input_text(text, args.one("format"))
        return {"format": detected.value, "song": song.to_json(), "chordpro": ChordPro.write(song)}

    if cmd == "simplify":
        text = _read_sheet_input(args, 1, stdin_text, stdin)
        song = _parse_input_text(text, args.one("format"))
        max_capo = _parse_int(args.one("max-capo"), "--max-capo") if args.has("max-capo") else 7
        reduce = args.has("reduce") and _parse_on_off(args.one("reduce"), "--reduce")
        keep_key = _parse_on_off(args.one("keep-key"), "--keep-key") if args.has("keep-key") else True
        result = Simplifier.simplify(song, max_capo=max_capo, reduce=reduce, keep_sounding_key=keep_key)
        out = result.to_json()
        out["chordpro"] = ChordPro.write(result.song)
        return out

    if cmd == "shape":
        if len(args.words) < 2:
            raise UsageError("shape <chord> [--open on|off]")
        chord = Chord.parse(args.words[1])
        prefer_open = _parse_on_off(args.one("open"), "--open") if args.has("open") else True
        shape = GuitarShapes.shape_for(chord, prefer_open=prefer_open)
        return {
            "chord": str(chord),
            "pitch_classes": sorted(chord.pitch_classes),
            "shape": None if shape is None else shape.to_json(),
        }

    if cmd in ("library", "songs"):
        lib_dir = args.one("library-dir") or paths.library_dir
        return _library_command(args, SongLibrary(lib_dir, clock=clock), paths)

    raise UsageError(f'Unknown command "{cmd}" (expected parse|simplify|shape|library)')


_SORTS = {
    "added": LibrarySort.added_desc, "added_desc": LibrarySort.added_desc, "added_asc": LibrarySort.added_asc,
    "title": LibrarySort.title_asc, "title_asc": LibrarySort.title_asc, "title_desc": LibrarySort.title_desc,
    "last_played": LibrarySort.last_played_desc, "last-played": LibrarySort.last_played_desc,
}


def _max_import_minutes(paths: ChordsPaths | None) -> int | None:
    """Settings › Maximum import length (caps the audio copy of ``library add --audio``)."""
    if paths is None:
        return None
    from chords.settings import SettingsStore

    return SettingsStore(paths.settings_file).load().max_import_minutes_clamped


def _library_command(args: CliArgs, library: SongLibrary, paths: ChordsPaths | None = None) -> dict:
    sub = args.words[1] if len(args.words) > 1 else "list"

    def require_id(index: int = 2) -> str:
        if len(args.words) <= index:
            raise UsageError("missing entry id")
        return args.words[index]

    if sub == "list":
        sort_name = (args.one("sort") or "added").lower()
        if sort_name not in _SORTS:
            raise UsageError(f'Unknown --sort "{sort_name}"')
        source = SourceKind.parse(args.one("source")) if args.has("source") else None
        fav_only = _parse_on_off(args.one("favourite"), "--favourite") if args.has("favourite") else None
        category = None
        if args.has("category"):
            category = _require_category(library, args.one("category")).id
        group = args.one("group")
        by = None
        if group is not None:
            by = LibraryGroupBy.parse(group.lower())
            if by == LibraryGroupBy.none:
                raise UsageError("--group must be artist, style or category")
        entries = library.list(search=args.one("search"), sort=_SORTS[sort_name], tag=args.one("tag"),
                               source=source, favourite_only=fav_only, artist=args.one("artist"),
                               style=args.one("style"), category=category)
        out = {"entries": [e.to_json() for e in entries]}
        if by is not None:
            out["group"] = by.value
            out["groups"] = [g.to_json() for g in group_entries(entries, by, categories=library.categories())]
        return out

    if sub == "show":
        eid = require_id()
        entry = library.get(eid)
        if entry is None:
            raise LibraryError("not_found", f"Library entry not found: {eid}")
        song = library.read_song(eid)
        analysis = library.read_analysis(eid)
        practice = library.read_practice(eid)
        out = {"entry": entry.to_json()}
        if song is not None:
            out["song"] = song.to_json()
        if analysis is not None:
            out["analysis"] = analysis.to_json()
        out["practice"] = practice.to_json()
        out["size_bytes"] = library.entry_size_bytes(eid)
        return out

    if sub == "add":
        title = args.one("title") or ""
        if not title.strip():
            raise UsageError("library add requires --title <title>")
        kind = SourceKind.parse(args.one("source") or "paste")
        file = args.one("file")
        source = SongSource(kind=kind, url=args.one("url"), original_path=file)
        song = None
        if args.has("text"):
            song = parse_sheet(args.one("text"))
        elif file is not None:
            ext = file[file.rfind("."):].lower() if "." in file else ""
            if ext not in SUPPORTED_AUDIO_EXTENSIONS:
                data = read_regular_bytes(file, max_bytes=_MAX_SHEET_BYTES, follow=True)
                if data is None:
                    raise OSError(5, "Could not read file", file)
                song = parse_sheet(data.decode("utf-8", errors="replace"))
        tags = [t for raw in args.all("tag") for t in raw.split(",")]
        entry = library.add(
            title=title,
            artist=args.one("artist") or "",
            source=source,
            tags=tags,
            favourite=args.has("favourite") and _parse_on_off(args.one("favourite"), "--favourite"),
            notes=args.one("notes") or "",
            song=song,
            audio_source_path=args.one("audio"),
            keep_audio=not args.has("no-keep-audio"),
            max_import_minutes=_max_import_minutes(paths) if args.one("audio") else None,
        )
        return {"entry": entry.to_json()}

    if sub == "rename":
        eid = require_id()
        if not args.has("title") and not args.has("artist"):
            raise UsageError("library rename <id> requires --title and/or --artist")
        return {"entry": library.rename(eid, title=args.one("title"), artist=args.one("artist")).to_json()}

    if sub == "tag":
        eid = require_id()
        if args.has("set"):
            updated = library.set_tags(eid, [t for raw in args.all("set") for t in raw.split(",")])
        elif args.has("add"):
            updated = library.add_tag(eid, args.one("add"))
        elif args.has("remove"):
            updated = library.remove_tag(eid, args.one("remove"))
        else:
            raise UsageError("library tag <id> requires --add, --remove, or --set")
        return {"entry": updated.to_json()}

    if sub == "favourite":
        eid = require_id()
        if len(args.words) > 3:
            updated = library.set_favourite(eid, _parse_on_off(args.words[3], "favourite"))
        else:
            updated = library.toggle_favourite(eid)
        return {"entry": updated.to_json()}

    if sub == "style":
        eid = require_id()
        if len(args.words) < 4:
            raise UsageError("library style <id> <style|none>")
        raw = " ".join(args.words[3:])
        return {"entry": library.set_style(eid, None if raw.strip().lower() == "none" else raw).to_json()}

    if sub == "categories":
        eid = require_id()
        if len(args.words) < 4:
            raise UsageError("library categories <id> <category id|name>... (none clears)")
        names = args.words[3:]
        if len(names) == 1 and names[0].strip().lower() == "none":
            ids = []
        else:
            ids = [_require_category(library, n).id for n in names]
        return {"entry": library.set_categories(eid, ids).to_json()}

    if sub == "category":
        return _category_command(args, library)

    if sub == "delete":
        eid = require_id()
        library.delete(eid)
        return {"deleted": eid}

    if sub == "undo":
        return {"entry": library.undo_delete(require_id()).to_json()}

    if sub == "trash":
        return {"trash": [e.to_json() for e in library.list_trash()]}

    if sub == "remove-audio":
        return {"entry": library.remove_audio(require_id()).to_json()}

    if sub == "size":
        if len(args.words) > 2:
            eid = args.words[2]
            return {"id": eid, "size_bytes": library.entry_size_bytes(eid)}
        return {"total_size_bytes": library.total_size_bytes()}

    raise UsageError(f'Unknown library subcommand "{sub}"')


def _require_category(library: SongLibrary, id_or_name: str):
    found = library.find_category(id_or_name)
    if found is None:
        raise LibraryError("category_not_found", f"No such category: {id_or_name}")
    return found


def _category_command(args: CliArgs, library: SongLibrary) -> dict:
    sub = args.words[2] if len(args.words) > 2 else "list"

    def word(index: int, usage: str) -> str:
        if len(args.words) <= index:
            raise UsageError(usage)
        return args.words[index]

    if sub == "list":
        categories, ok = library.read_categories()
        counts = library.category_song_counts()
        out = {"categories": [{**c.to_json(), "songs": counts.get(c.id, 0)} for c in categories]}
        if not ok:
            out["broken"] = True
        return out
    if sub == "add":
        name = " ".join(args.words[3:])
        if not name.strip():
            raise UsageError("library category add <name> [--color #rrggbb]")
        color = args.one("color")
        return {"category": library.add_category(
            name, color=None if color is None or color.lower() == "none" else color).to_json()}
    if sub == "rename":
        usage = "library category rename <id|name> <new name>"
        which = word(3, usage)
        name = " ".join(args.words[4:])
        if not name.strip():
            raise UsageError(usage)
        return {"category": library.rename_category(which, name).to_json()}
    if sub in ("color", "colour"):
        usage = "library category color <id|name> <#rrggbb|none>"
        which = word(3, usage)
        color = word(4, usage)
        return {"category": library.set_category_color(which, None if color.lower() == "none" else color).to_json()}
    if sub == "delete":
        found = _require_category(library, word(3, "library category delete <id|name>"))
        return {"deleted": found.id, "songs": library.delete_category(found.id)}
    raise UsageError(f'Unknown library category subcommand "{sub}" (expected list|add|rename|color|delete)')


def main(argv=None) -> int:
    return run_cli(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main())
