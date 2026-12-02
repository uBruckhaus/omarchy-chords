"""Persistent song library under ``~/.local/share/omarchy-chords/library/<id>/`` (port of library.dart).

Same per-song files and JSON keys as Maprisma Chords (``entry.json``, ``song.cho``,
``analysis.json``, ``practice.json``, ``audio.<ext>``), so a song folder can move between the apps.

Every write is private and atomic (``0700`` folders, ``0600`` files, ``O_EXCL|O_NOFOLLOW`` temp +
fsync + rename, see ``chords.files``); reads are bounded and never follow a symlink; symlinked
entry folders are not entries.

Naming: the Dart ``extractYouTubeVideoId`` / ``normalizeYouTubeUrl`` / ``findYouTubeUrl`` /
``isYouTubeHostUrl`` are ``extract_youtube_video_id`` / ``normalize_youtube_url`` /
``find_youtube_url`` / ``is_youtube_host_url``. ``SongLibrary.reanalyse`` takes a synchronous
engine (``FakeEngine`` or anything with the same methods).
"""

from __future__ import annotations

import dataclasses
import enum
import functools
import json
import math
import os
import re
import secrets
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl, unquote, urlsplit

from chords.files import (FileLock, atomic_private_write, chmod_path, copy_private_file, file_type,
                          make_private_folder, read_regular_no_follow)
from chords.settings import PRACTICE_SPEED_RANGES, clamp_practice_speed
from chords.song import TimeSignature
from chords.styles import MAX_STYLE_CHARS, normalize_style, style_key

__all__ = [
    "LibraryError", "SourceKind", "SUPPORTED_AUDIO_EXTENSIONS", "supported_audio_extensions",
    "extract_youtube_video_id", "normalize_youtube_url", "find_youtube_url", "is_youtube_host_url",
    "SongSource", "PracticeView", "valid_strum", "valid_tempo_factor", "valid_practice_speed",
    "PRACTICE_SPEED_MIN", "PRACTICE_SPEED_MAX", "PracticeState", "LibraryEntry",
    "LibrarySort", "ExportResult", "SongLibrary", "dart_iso", "parse_dart_time", "audio_copy_limit_bytes",
    "valid_audio_file_name", "AUDIO_COPY_BYTES_PER_SECOND", "MIN_AUDIO_COPY_BYTES",
    "MAX_CATEGORIES", "MAX_SONG_CATEGORIES", "MAX_CATEGORY_NAME_CHARS", "valid_category_id", "normalize_category_name",
    "normalize_category_color", "LibraryCategory", "parse_categories_json", "categories_json_text", "LibraryGroupBy",
    "artist_key", "LibraryGroup", "group_entries", "FacetValue", "library_facets", "filter_by_facets",
]


class LibraryError(Exception):
    """Error of a SongLibrary operation (``code``: not_found, invalid_id, already_exists, …)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"LibraryError({code}): {message}")
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"LibraryError({self.code}): {self.message}"


class SourceKind(enum.Enum):
    """Origin of a library entry (``capture`` = recorded with Listen; may keep its YouTube link)."""

    youtube = "youtube"
    file = "file"
    paste = "paste"
    ai = "ai"
    capture = "capture"

    @classmethod
    def parse(cls, value: str) -> "SourceKind":
        for kind in cls:
            if kind.value == value:
                return kind
        raise ValueError(f'Invalid source kind: "{value}"')


SUPPORTED_AUDIO_EXTENSIONS = frozenset({".m4a", ".mp3", ".wav", ".flac", ".ogg", ".aac", ".opus"})
supported_audio_extensions = SUPPORTED_AUDIO_EXTENSIONS

_MAX_META_BYTES = 2 * 1024 * 1024
_MAX_ANALYSIS_BYTES = 16 * 1024 * 1024
# The audio copy into a song folder is capped by the import length (Settings › Maximum import
# length, 1…120 min): 1 MB per second covers stereo PCM up to 32-bit/96 kHz (and 5.1 at 24-bit/48 kHz),
# never below the original's fixed 350 MB. The engine refuses tracks longer than the setting anyway.
AUDIO_COPY_BYTES_PER_SECOND = 1_000_000
MIN_AUDIO_COPY_BYTES = 350 * 1024 * 1024
_DEFAULT_IMPORT_MINUTES = 30
_MAX_IMPORT_MINUTES = 120


def audio_copy_limit_bytes(max_import_minutes: int | None = None) -> int:
    """Largest audio file ``add`` copies for the given maximum import length (minutes, 1…120;
    None = the default 30)."""
    minutes = _DEFAULT_IMPORT_MINUTES if max_import_minutes is None else max_import_minutes
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        raise ValueError(f"max_import_minutes must be an int, got {minutes!r}")
    minutes = _clamp(minutes, 1, _MAX_IMPORT_MINUTES)
    return max(MIN_AUDIO_COPY_BYTES, minutes * 60 * AUDIO_COPY_BYTES_PER_SECOND)

_VALID_ENTRY_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}\Z")
_HAS_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_YOUTUBE_HOSTS = frozenset({
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be",
    "www.youtube-nocookie.com", "youtube-nocookie.com",
})
_PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OverflowError, IndexError)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _valid_id(value) -> bool:
    return isinstance(value, str) and _VALID_ENTRY_ID.match(value) is not None


def _reject_constant(name: str):
    raise ValueError(f"Non-standard JSON number: {name}")  # NaN/Infinity: Dart's jsonDecode refuses them too


def _loads(raw: str):
    try:
        return json.loads(raw, parse_constant=_reject_constant)
    except RecursionError:
        # deeply nested JSON (a hand-edited or copied library file) is malformed input, not a crash
        raise ValueError("Library JSON is too deeply nested") from None


def valid_audio_file_name(name) -> bool:
    """An entry's own audio file: ``audio.<supported ext>`` with no path parts (so a shared or
    edited ``entry.json`` can never make remove/export touch ``song.cho``, ``entry.json`` …)."""
    if not isinstance(name, str) or not name.startswith("audio.") or len(name) > 64:
        return False
    if "/" in name or "\\" in name or "\x00" in name or ".." in name:
        return False
    return os.path.splitext(name)[1].lower() in SUPPORTED_AUDIO_EXTENSIONS


def dart_iso(when: datetime) -> str:
    """Dart's ``toUtc().toIso8601String()`` (``2026-11-27T12:00:00.000Z``, µs only when set)."""
    if when.tzinfo is None:
        when = when.astimezone()
    u = when.astimezone(timezone.utc)
    ms, us = divmod(u.microsecond, 1000)
    frac = f"{ms:03d}" + (f"{us:03d}" if us else "")
    return f"{u.year:04d}-{u.month:02d}-{u.day:02d}T{u.hour:02d}:{u.minute:02d}:{u.second:02d}.{frac}Z"


def parse_dart_time(text: str) -> datetime:
    """``DateTime.parse(text).toUtc()``: ISO 8601; without a zone it is local time."""
    if not isinstance(text, str):
        raise ValueError(f"Invalid date: {text!r}")
    raw = text.strip()
    when = datetime.fromisoformat(raw)
    if when.tzinfo is None:
        when = when.astimezone()
    return when.astimezone(timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- YouTube links


def _split_url(candidate: str):
    try:
        parts = urlsplit(candidate)
        host = parts.hostname or ""
    except ValueError:
        return None
    return parts, host.lower()


def _path_segments(path: str) -> list[str]:
    """Dart's ``Uri.pathSegments``."""
    if path.startswith("/"):
        path = path[1:]
    if not path:
        return []
    return [unquote(s) for s in path.split("/")]


def _query(parts) -> dict:
    out = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        out[key] = value
    return out


def extract_youtube_video_id(raw_url: str) -> str | None:
    """The 11-character video id of a watch, shorts, embed, live or youtu.be link (with or
    without ``http(s)://``), else None."""
    trimmed = (raw_url or "").strip()
    if not trimmed:
        return None
    candidate_url = trimmed if _HAS_SCHEME.match(trimmed) else f"https://{trimmed}"
    split = _split_url(candidate_url)
    if split is None:
        return None
    parts, host = split
    if parts.scheme.lower() not in ("https", "http") or host not in _YOUTUBE_HOSTS:
        return None
    candidate = None
    segs = _path_segments(parts.path)
    if host in ("youtu.be", "www.youtu.be"):
        if segs:
            candidate = segs[0]
    elif segs and segs[0] == "watch":
        candidate = _query(parts).get("v")
    elif len(segs) >= 2 and segs[0] in ("shorts", "embed", "live", "v"):
        candidate = segs[1]
    elif not segs:
        candidate = _query(parts).get("v")
    if candidate is None or not _YOUTUBE_ID.match(candidate):
        return None
    return candidate


def normalize_youtube_url(raw_url: str) -> str | None:
    """``https://www.youtube.com/watch?v=<id>`` or None."""
    vid = extract_youtube_video_id(raw_url)
    return None if vid is None else f"https://www.youtube.com/watch?v={vid}"


_STRIP_LEAD = "<(\"'[{"
_STRIP_TRAIL = ">)\"']},;"
_URL_IN_TEXT = re.compile(r"""https?://[^\s<>"\)\]]+""", re.IGNORECASE)


def find_youtube_url(raw_text: str) -> str | None:
    """Finds and normalizes a YouTube video link anywhere in ``raw_text`` (a bare link,
    ``text/x-moz-url``, ``<…>`` or quotes, share text like ``"Title https://youtu.be/…"``)."""
    trimmed = (raw_text or "").strip()
    if not trimmed:
        return None
    direct = normalize_youtube_url(trimmed)
    if direct is not None:
        return direct
    for token in re.split(r"\s+", trimmed):
        cleaned = token.lstrip(_STRIP_LEAD).rstrip(_STRIP_TRAIL)  # linear (the regex was quadratic)
        if not cleaned:
            continue
        found = normalize_youtube_url(cleaned)
        if found is not None:
            return found
    for match in _URL_IN_TEXT.finditer(trimmed):
        found = normalize_youtube_url(match.group(0))
        if found is not None:
            return found
    return None


def is_youtube_host_url(raw_url: str) -> bool:
    """True for any YouTube host link (also a playlist, channel, search or home page)."""
    trimmed = (raw_url or "").strip()
    if not trimmed or "\n" in trimmed or " " in trimmed:
        return False
    split = _split_url(trimmed if _HAS_SCHEME.match(trimmed) else f"https://{trimmed}")
    if split is None:
        return False
    parts, host = split
    return parts.scheme.lower() in ("https", "http") and host in _YOUTUBE_HOSTS


# ---------------------------------------------------------------- SongSource


@dataclass(frozen=True)
class SongSource:
    """Where a library song came from. A YouTube (or capture) link is normalized and its video id
    filled in."""

    kind: SourceKind
    url: str | None = None
    video_id: str | None = None
    original_path: str | None = None

    def __post_init__(self):
        if self.kind in (SourceKind.youtube, SourceKind.capture) and self.url is not None:
            extracted = extract_youtube_video_id(self.url)
            if extracted is not None:
                if self.video_id is None:
                    object.__setattr__(self, "video_id", extracted)
                object.__setattr__(self, "url", f"https://www.youtube.com/watch?v={extracted}")

    def to_json(self) -> dict:
        out = {"kind": self.kind.value}
        if self.url is not None:
            out["url"] = self.url
        if self.video_id is not None:
            out["video_id"] = self.video_id
        if self.original_path is not None:
            out["original_path"] = self.original_path
        return out

    @classmethod
    def from_json(cls, data: dict) -> "SongSource":
        kind = data.get("kind")
        if not isinstance(kind, str):
            raise ValueError("SongSource missing kind")
        url, vid, orig = data.get("url"), data.get("video_id"), data.get("original_path")
        if any(v is not None and not isinstance(v, str) for v in (url, vid, orig)):
            raise ValueError(f"Invalid SongSource JSON: {data}")
        return cls(kind=SourceKind.parse(kind), url=url, video_id=vid, original_path=orig)

    @property
    def youtube_id(self) -> str | None:
        """The video id of a YouTube or capture source (stored or from its link)."""
        if self.kind not in (SourceKind.youtube, SourceKind.capture):
            return None
        if self.video_id is not None:
            return self.video_id
        return None if self.url is None else extract_youtube_video_id(self.url)


# ---------------------------------------------------------------- practice.json


class PracticeView(enum.Enum):
    """Practice's view of a song: the timeline (default) or the big chord diagram."""

    timeline = "timeline"
    big = "big"

    @classmethod
    def parse(cls, value) -> "PracticeView":
        return cls.big if value == "big" else cls.timeline


_STRUM = re.compile(r"^[DUXdux\- ]{1,32}\Z")


def valid_strum(v) -> bool:
    """A strumming pattern: D, U, X, - and spaces (≤ 32) with at least one D or U stroke."""
    return isinstance(v, str) and _STRUM.match(v) is not None and re.search("[DUdu]", v) is not None


#: A saved practice speed is kept in 40–120 % (what Practice offers with the "wide" speed range);
#: under "normal" it plays clamped into 50–100 % (``PracticeState.speed_for``), the file unchanged.
PRACTICE_SPEED_MIN, PRACTICE_SPEED_MAX = PRACTICE_SPEED_RANGES["wide"]


def valid_practice_speed(v, speed_range: str = "wide") -> bool:
    """A practice speed (factor) Practice can set in ``speed_range`` ("normal" 0.5–1.0, "wide" 0.4–1.2)."""
    if not _is_num(v) or not math.isfinite(v):
        return False
    lo, hi = PRACTICE_SPEED_RANGES.get(speed_range, PRACTICE_SPEED_RANGES["normal"])
    return lo - 1e-9 <= v <= hi + 1e-9


def valid_tempo_factor(v) -> bool:
    """Half time, as detected, double time."""
    return _is_num(v) and v in (0.5, 1, 2)


def _normalize_time_signature(v) -> str | None:
    parsed = TimeSignature.try_parse(v)
    return None if parsed is None else parsed.label


@dataclass(frozen=True)
class PracticeState:
    """Saved practice state in ``practice.json``."""

    speed: float = 1.0
    loop_start: float | None = None
    loop_end: float | None = None
    progress: float = 0.0
    transpose: int = 0
    capo: int | None = None
    easy: bool = False
    reduce: bool = False
    strum: str | None = None
    tempo_factor: float = 1.0
    time_signature: str | None = None
    main_chords: bool | None = None
    view: PracticeView = PracticeView.timeline

    def __post_init__(self):
        if self.time_signature is not None:
            norm = _normalize_time_signature(self.time_signature)
            object.__setattr__(self, "time_signature", norm)

    @property
    def parsed_time_signature(self) -> TimeSignature | None:
        return TimeSignature.try_parse(self.time_signature)

    def copy_with(self, *, speed=None, loop_start=None, loop_end=None, clear_loop=False, progress=None,
                  transpose=None, capo=None, clear_capo=False, easy=None, reduce=None, strum=None,
                  clear_strum=False, tempo_factor=None, time_signature=None, clear_time_signature=False,
                  main_chords=None, view=None) -> "PracticeState":
        next_capo = None if clear_capo else (capo if capo is not None else self.capo)
        if clear_time_signature:
            next_ts = None
        elif time_signature is not None:
            parsed_ts = _normalize_time_signature(time_signature)
            next_ts = parsed_ts if parsed_ts is not None else self.time_signature
        else:
            next_ts = self.time_signature
        return PracticeState(
            speed=float(_clamp(speed if speed is not None else self.speed, PRACTICE_SPEED_MIN, PRACTICE_SPEED_MAX)),
            loop_start=None if clear_loop else (loop_start if loop_start is not None else self.loop_start),
            loop_end=None if clear_loop else (loop_end if loop_end is not None else self.loop_end),
            progress=float(_clamp(progress if progress is not None else self.progress, 0.0, 1.0)),
            transpose=int(_clamp(transpose if transpose is not None else self.transpose, -11, 11)),
            capo=None if next_capo is None else int(_clamp(next_capo, 0, 12)),
            easy=self.easy if easy is None else easy,
            reduce=self.reduce if reduce is None else reduce,
            strum=None if clear_strum else (strum.upper() if valid_strum(strum) else self.strum),
            tempo_factor=float(tempo_factor) if valid_tempo_factor(tempo_factor) else self.tempo_factor,
            time_signature=next_ts,
            main_chords=self.main_chords if main_chords is None else main_chords,
            view=self.view if view is None else view,
        )

    def speed_for(self, speed_range) -> float:
        """The saved speed as Practice plays it in ``speed_range`` (a 0.45 saved under "wide" plays at
        0.5 under "normal"; the state itself keeps 0.45)."""
        return clamp_practice_speed(self.speed, speed_range)

    def to_json(self) -> dict:
        out = {"speed": self.speed}
        if self.loop_start is not None and self.loop_end is not None:
            out["loop"] = {"a": self.loop_start, "b": self.loop_end}
        out["progress"] = self.progress
        if self.transpose != 0 or self.capo is not None or self.easy or self.reduce:
            view = {"transpose": self.transpose}
            if self.capo is not None:
                view["capo"] = self.capo
            view["easy"] = self.easy
            view["reduce"] = self.reduce
            out["view"] = view
        if self.strum is not None:
            out["strum"] = self.strum
        if self.tempo_factor != 1.0:
            out["tempo_factor"] = self.tempo_factor
        if self.time_signature is not None:
            out["time_signature"] = self.time_signature
        if self.main_chords is not None:
            out["main_chords"] = self.main_chords
        if self.view != PracticeView.timeline:
            out["practice_view"] = self.view.value
        return out

    @classmethod
    def from_json(cls, data: dict) -> "PracticeState":
        raw_speed, raw_progress = data.get("speed"), data.get("progress")
        if (raw_speed is not None and not _is_num(raw_speed)) or (raw_progress is not None and not _is_num(raw_progress)):
            raise ValueError(f"Invalid PracticeState JSON: {data}")
        speed = float(raw_speed) if _is_num(raw_speed) else 1.0
        progress = float(raw_progress) if _is_num(raw_progress) else 0.0
        if not math.isfinite(speed) or not math.isfinite(progress):
            raise ValueError(f"Non-finite PracticeState values: {data}")
        loop_start = loop_end = None
        loop = data.get("loop")
        if loop is not None:
            if not isinstance(loop, dict):
                raise ValueError(f"Invalid PracticeState loop: {data}")
            a, b = loop.get("a"), loop.get("b")
            if (a is not None and not _is_num(a)) or (b is not None and not _is_num(b)):
                raise ValueError(f"Invalid PracticeState loop bounds: {data}")
            loop_start = float(a) if _is_num(a) else None
            loop_end = float(b) if _is_num(b) else None
            # a loop must start at 0 or later and end after it starts; else there is none
            if (loop_start is None or loop_end is None or not math.isfinite(loop_start)
                    or not math.isfinite(loop_end) or loop_start < 0 or loop_end <= loop_start):
                loop_start = loop_end = None
        view = data.get("view") if isinstance(data.get("view"), dict) else {}
        raw_strum = data.get("strum")
        tempo = data.get("tempo_factor")
        main = data.get("main_chords")
        return cls(
            speed=float(_clamp(speed, PRACTICE_SPEED_MIN, PRACTICE_SPEED_MAX)),
            loop_start=loop_start,
            loop_end=loop_end,
            progress=float(_clamp(progress, 0.0, 1.0)),
            transpose=_clamp(view["transpose"], -11, 11) if _is_int(view.get("transpose")) else 0,
            capo=_clamp(view["capo"], 0, 12) if _is_int(view.get("capo")) else None,
            easy=view.get("easy") is True,
            reduce=view.get("reduce") is True,
            strum=raw_strum.upper() if valid_strum(raw_strum) else None,
            tempo_factor=float(tempo) if valid_tempo_factor(tempo) else 1.0,
            time_signature=_normalize_time_signature(data.get("time_signature")),
            main_chords=main if isinstance(main, bool) else None,
            view=PracticeView.parse(data.get("practice_view")),
        )


# ---------------------------------------------------------------- entry.json


def _musical_key():
    from chords.theory import MusicalKey

    return MusicalKey


@dataclass(frozen=True)
class LibraryEntry:
    """Metadata in ``entry.json`` for one song. ``key`` is the sounding (concert) key."""

    id: str
    title: str
    source: SongSource
    added_at: datetime
    artist: str = ""
    last_played_at: datetime | None = None
    duration_seconds: float | None = None
    key: object | None = None  # MusicalKey
    capo: int = 0
    tags: tuple = ()
    favourite: bool = False
    notes: str = ""
    audio_file: str | None = None  # relative file name, e.g. audio.m4a
    #: a built-in style key (chords.styles.BUILT_IN_STYLES) or the user's own text (1–40 characters)
    style: str | None = None
    #: ids of the library's categories (categories.json), at most MAX_SONG_CATEGORIES; ids no category
    #: has (any more) are ignored when shown and dropped on the entry's next write
    categories: tuple = ()

    def __post_init__(self):
        object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "categories", tuple(self.categories))

    @property
    def played_key(self):
        """The played key of the written shapes (``key − capo``)."""
        return None if self.key is None else self.key.transpose(-self.capo)

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_file)

    def _with_id(self, next_id: str) -> "LibraryEntry":
        return dataclasses.replace(self, id=next_id)

    def copy_with(self, *, title=None, artist=None, source=None, added_at=None, last_played_at=None,
                  duration_seconds=None, key=None, clear_key=False, capo=None, tags=None, favourite=None,
                  notes=None, audio_file=None, clear_audio_file=False, style=None, clear_style=False,
                  categories=None) -> "LibraryEntry":
        def pick(new, old):
            return old if new is None else new
        return LibraryEntry(
            id=self.id,
            title=pick(title, self.title),
            artist=pick(artist, self.artist),
            source=pick(source, self.source),
            added_at=pick(added_at, self.added_at),
            last_played_at=pick(last_played_at, self.last_played_at),
            duration_seconds=pick(duration_seconds, self.duration_seconds),
            key=None if clear_key else pick(key, self.key),
            capo=pick(capo, self.capo),
            tags=pick(tags, self.tags),
            favourite=pick(favourite, self.favourite),
            notes=pick(notes, self.notes),
            audio_file=None if clear_audio_file else pick(audio_file, self.audio_file),
            style=None if clear_style else pick(style, self.style),
            categories=pick(categories, self.categories),
        )

    def to_json(self) -> dict:
        out = {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "source": self.source.to_json(),
            "added_at": dart_iso(self.added_at),
        }
        if self.last_played_at is not None:
            out["last_played_at"] = dart_iso(self.last_played_at)
        if self.duration_seconds is not None:
            out["duration_seconds"] = self.duration_seconds
        if self.key is not None:
            out["key"] = self.key.to_json()
        out.update({"capo": self.capo, "tags": list(self.tags), "favourite": self.favourite, "notes": self.notes})
        if self.audio_file is not None:
            out["audio_file"] = self.audio_file
        if self.style is not None:
            out["style"] = self.style
        if self.categories:
            out["categories"] = list(self.categories)
        return out

    @classmethod
    def from_json(cls, data: dict) -> "LibraryEntry":
        eid, title, source, added = data.get("id"), data.get("title"), data.get("source"), data.get("added_at")
        if not isinstance(eid, str) or not isinstance(title, str) or not isinstance(source, dict) or not isinstance(added, str):
            raise ValueError(f"Invalid LibraryEntry JSON: {data}")
        added_at = parse_dart_time(added)
        last = data.get("last_played_at")
        if last is not None and not isinstance(last, str):
            raise ValueError(f"Invalid last_played_at in LibraryEntry: {data}")
        last_played_at = None if last is None else parse_dart_time(last)
        artist = data.get("artist")
        if artist is not None and not isinstance(artist, str):
            raise ValueError(f"Invalid artist in LibraryEntry: {data}")
        duration = data.get("duration_seconds")
        if duration is not None and not _is_num(duration):
            raise ValueError(f"Invalid duration_seconds in LibraryEntry: {data}")
        duration = None if duration is None else float(duration)
        if duration is not None and (not math.isfinite(duration) or duration < 0):
            raise ValueError(f"Invalid duration_seconds value in LibraryEntry: {data}")
        capo = data.get("capo")
        if capo is not None and not _is_int(capo):
            raise ValueError(f"Invalid capo in LibraryEntry: {data}")
        capo = 0 if capo is None else capo
        if capo < 0 or capo > 12:
            raise ValueError(f"Capo out of range in LibraryEntry: {capo}")
        fav = data.get("favourite")
        if fav is not None and not isinstance(fav, bool):
            raise ValueError(f"Invalid favourite in LibraryEntry: {data}")
        notes = data.get("notes")
        if notes is not None and not isinstance(notes, str):
            raise ValueError(f"Invalid notes in LibraryEntry: {data}")
        audio = data.get("audio_file")
        if audio is not None and not isinstance(audio, str):
            raise ValueError(f"Invalid audio_file in LibraryEntry: {data}")
        raw_tags = data.get("tags")
        if raw_tags is not None and not isinstance(raw_tags, list):
            raise ValueError(f"Invalid tags in LibraryEntry: {data}")
        tags = []
        for t in raw_tags or []:
            if not isinstance(t, str):
                raise ValueError(f"Invalid tag entry in LibraryEntry: {t}")
            tags.append(t)
        raw_key = data.get("key")
        return cls(
            id=eid,
            title=title,
            artist=artist or "",
            source=SongSource.from_json(source),
            added_at=added_at,
            last_played_at=last_played_at,
            duration_seconds=duration,
            key=None if raw_key is None else _musical_key().from_json(raw_key),
            capo=capo,
            tags=tuple(tags),
            favourite=bool(fav),
            notes=notes or "",
            audio_file=audio,
            # both optional and written by two apps: a broken value reads as none, never as a broken entry
            style=normalize_style(data.get("style")),
            categories=_category_ids_of(data.get("categories")),
        )


# ---------------------------------------------------------------- categories (<library>/categories.json)

#: At most this many categories per library.
MAX_CATEGORIES = 200
#: At most this many categories per song.
MAX_SONG_CATEGORIES = 20
#: The longest category name.
MAX_CATEGORY_NAME_CHARS = 40
_MAX_CATEGORIES_BYTES = 256 * 1024
_CATEGORY_ID = re.compile(r"^c-[0-9a-f]{12}\Z")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}\Z")
_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f  ]")


def valid_category_id(value) -> bool:
    """A category id: ``c-`` and 12 lower-case hex digits."""
    return isinstance(value, str) and _CATEGORY_ID.match(value) is not None


def normalize_category_name(raw) -> str | None:
    """``raw`` trimmed when it is a valid category name (1–40 characters, no control characters), else None."""
    if not isinstance(raw, str):
        return None
    t = raw.strip()
    if not t or len(t) > MAX_CATEGORY_NAME_CHARS or _CONTROL_CHARS.search(t):
        return None
    return t


def normalize_category_color(raw) -> str | None:
    """``raw`` as a stored colour: ``#rrggbb`` in lower case, or None (the theme's accent) for None.
    Raises ``LibraryError("invalid_color")`` for anything else."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not _COLOR.match(raw.strip()):
        raise LibraryError("invalid_color", "A category colour is #rrggbb or none")
    return raw.strip().lower()


def _category_ids_of(raw) -> tuple:
    if not isinstance(raw, list):
        return ()
    out = []
    for v in raw:
        if len(out) >= MAX_SONG_CATEGORIES:
            break
        if valid_category_id(v) and v not in out:
            out.append(v)
    return tuple(out)


@dataclass(frozen=True)
class LibraryCategory:
    """One user-defined category of the library (``color``: ``#rrggbb``, None = the theme's accent)."""

    id: str
    name: str
    color: str | None = None

    def to_json(self) -> dict:
        return {"id": self.id, "name": self.name, "color": self.color}


def parse_categories_json(text: str) -> list:
    """Parses a ``categories.json`` text. Invalid items (bad id, name or colour, a repeated id or
    name) are skipped; more than MAX_CATEGORIES are cut. Raises ValueError for a file that is not
    ``{"version": 1, "categories": [...]}``."""
    data = _loads(text)
    if not isinstance(data, dict):
        raise ValueError("categories.json is not an object")
    version = data.get("version")
    if version is not None and (not _is_int(version) or version != 1):
        raise ValueError(f"Unknown categories.json version {version!r}")
    raw = data.get("categories")
    if not isinstance(raw, list):
        raise ValueError("categories.json has no category list")
    out, ids, names = [], set(), set()
    for item in raw:
        if len(out) >= MAX_CATEGORIES:
            break
        if not isinstance(item, dict):
            continue
        cid, name, color = item.get("id"), normalize_category_name(item.get("name")), item.get("color")
        if not valid_category_id(cid) or name is None:
            continue
        if color is not None and (not isinstance(color, str) or not _COLOR.match(color)):
            continue
        if cid in ids or name.lower() in names:
            continue
        ids.add(cid)
        names.add(name.lower())
        out.append(LibraryCategory(id=cid, name=name, color=None if color is None else color.lower()))
    return out


def categories_json_text(categories) -> str:
    """The ``categories.json`` text for ``categories`` (the file's order is the display order)."""
    return _pretty({"version": 1, "categories": [c.to_json() for c in categories]})


# ---------------------------------------------------------------- filters and groups


class LibraryGroupBy(enum.Enum):
    """What the Library groups its songs by (setting ``library_group``, CLI ``--group``)."""

    none = "none"
    artist = "artist"
    style = "style"
    category = "category"

    @classmethod
    def parse(cls, value) -> "LibraryGroupBy":
        """The setting / CLI value (``none|artist|style|category``); anything else is ``none``."""
        for g in cls:
            if g.value == value:
                return g
        return cls.none


def artist_key(artist: str) -> str:
    """The artist's grouping key: trimmed, lower case (``''`` = no artist)."""
    return (artist or "").strip().lower()


@dataclass(frozen=True)
class LibraryGroup:
    """One group of songs. ``key`` is the comparison key (artist and style in lower case, a
    category's id; ``''`` for the "No artist / style / category" group), ``name`` what the group
    shows (the artist as first written, the stored style, the category's name; ``''`` for the
    "No …" group)."""

    by: LibraryGroupBy
    key: str
    name: str
    entries: tuple
    category: LibraryCategory | None = None

    @property
    def is_none(self) -> bool:
        return self.key == ""

    @property
    def collapse_key(self) -> str:
        """The key under which a collapsed group is remembered (``library_collapsed_groups``):
        ``<kind>:<key>``, e.g. ``artist:the beatles``, ``style:rock``, ``category:c-1a2b3c4d5e6f``, ``style:``."""
        return f"{self.by.value}:{self.key}"

    def to_json(self) -> dict:
        return {"key": self.key, "name": self.name, "count": len(self.entries), "ids": [e.id for e in self.entries]}


def group_entries(entries, by: LibraryGroupBy, categories=(), sort_name=None) -> list:
    """``entries`` in groups (the entries keep their order inside each group). Artist and style
    groups are sorted by name A–Z (``sort_name(group)`` gives a style group's shown, translated
    name), category groups follow the categories' order; the "No …" group is last, empty groups
    are left out. A song in several categories is in each of its category groups; ids of unknown
    categories are ignored."""
    entries = list(entries)
    if by == LibraryGroupBy.none:
        return [LibraryGroup(by=by, key="", name="", entries=tuple(entries))]
    buckets: dict = {}
    spellings: dict = {}
    none = []
    known = {c.id: c for c in categories}
    for e in entries:
        if by == LibraryGroupBy.artist:
            k = artist_key(e.artist)
            if not k:
                none.append(e)
            else:
                _count(spellings, k, e.artist.strip())
                buckets.setdefault(k, []).append(e)
        elif by == LibraryGroupBy.style:
            if e.style is None:
                none.append(e)
            else:
                k = style_key(e.style)
                _count(spellings, k, e.style)
                buckets.setdefault(k, []).append(e)
        else:
            ids = list(dict.fromkeys(c for c in e.categories if c in known))
            if not ids:
                none.append(e)
            for cid in ids:
                buckets.setdefault(cid, []).append(e)
    groups = []
    if by == LibraryGroupBy.category:
        for c in categories:
            items = buckets.get(c.id)
            if items:
                groups.append(LibraryGroup(by=by, key=c.id, name=c.name, entries=tuple(items), category=c))
    else:
        groups = [LibraryGroup(by=by, key=k, name=_best_spelling(spellings[k]), entries=tuple(v))
                  for k, v in buckets.items()]

        def shown(g):
            return ((sort_name(g) if sort_name is not None else None) or g.name).lower()
        groups.sort(key=lambda g: (shown(g), g.key))
    if none:
        groups.append(LibraryGroup(by=by, key="", name="", entries=tuple(none)))
    return groups


def _count(spellings: dict, key: str, spelling: str) -> None:
    m = spellings.setdefault(key, {})
    m[spelling] = m.get(spelling, 0) + 1


def _best_spelling(counts: dict) -> str:
    """The spelling most songs use (a tie: the one sorting first, so "Oasis" before "oasis"), the
    same whatever order the songs come in."""
    return min(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]


@dataclass(frozen=True)
class FacetValue:
    """One value of a Library drop-down: ``key`` as in LibraryGroup.key, ``name`` as first written,
    ``count`` songs with it."""

    key: str
    name: str
    count: int


def library_facets(entries, categories=()) -> dict:
    """The artists, styles and categories present in ``entries`` with their song counts:
    ``{"artists": [...], "styles": [...], "categories": [...]}`` of FacetValue (artists and styles in
    the spelling most of their songs use, sorted by key; categories in their order, only those with
    songs)."""
    artists: dict = {}
    styles: dict = {}
    cats: dict = {}
    known = {c.id for c in categories}
    for e in entries:
        a = artist_key(e.artist)
        if a:
            _count(artists, a, e.artist.strip())
        if e.style is not None:
            _count(styles, style_key(e.style), e.style)
        for cid in set(e.categories):
            if cid in known:
                cats[cid] = cats.get(cid, 0) + 1

    def values(m):
        return [FacetValue(k, _best_spelling(m[k]), sum(m[k].values())) for k in sorted(m)]
    return {
        "artists": values(artists),
        "styles": values(styles),
        "categories": [FacetValue(c.id, c.name, cats[c.id]) for c in categories if c.id in cats],
    }


def filter_by_facets(entries, artist=None, style=None, category=None) -> list:
    """``entries`` with the given ``artist`` (trimmed, any case), ``style`` (a stored style, any case)
    and ``category`` (an id); None or empty filters nothing."""
    a = artist_key(artist) if isinstance(artist, str) else ""
    st = style_key(normalize_style(style) or style) if isinstance(style, str) and style.strip() else ""
    cat = category.strip() if isinstance(category, str) else ""
    if not a and not st and not cat:
        return list(entries)
    return [e for e in entries
            if (not a or artist_key(e.artist) == a)
            and (not st or (e.style is not None and style_key(e.style) == st))
            and (not cat or cat in e.categories)]


class LibrarySort(enum.Enum):
    added_desc = "addedDesc"
    added_asc = "addedAsc"
    title_asc = "titleAsc"
    title_desc = "titleDesc"
    last_played_desc = "lastPlayedDesc"


@dataclass(frozen=True)
class ExportResult:
    chord_pro_path: str | None = None
    audio_path: str | None = None

    def to_json(self) -> dict:
        out = {}
        if self.chord_pro_path is not None:
            out["chordpro_path"] = self.chord_pro_path
        if self.audio_path is not None:
            out["audio_path"] = self.audio_path
        return out


def _pretty(data) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _extension(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[1]


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def _canonical_path(path: str) -> str:
    try:
        return os.path.realpath(path, strict=True)
    except OSError:
        try:
            parent = os.path.realpath(os.path.dirname(path), strict=True)
            return os.path.join(parent, os.path.basename(path))
        except OSError:
            return os.path.normpath(os.path.abspath(path))


def _is_within(parent: str, child: str) -> bool:
    parent = os.path.normpath(parent)
    child = os.path.normpath(child)
    return child != parent and child.startswith(parent.rstrip("/") + "/")


def _source_too_big(path: str, limit: int) -> bool:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return False
    return st.st_size > limit


def _remove_tree(path: str) -> None:
    """Deletes a real folder recursively (symlinks inside are removed, never followed) or a link/file."""
    if file_type(path) == "directory":
        shutil.rmtree(path)
    else:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _dir_size_bytes(folder: str) -> int:
    if file_type(folder) != "directory":
        return 0
    total = 0
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return 0
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
            elif entry.is_dir(follow_symlinks=False):
                total += _dir_size_bytes(entry.path)
        except OSError:
            pass
    return total


def _normalize_tags(tags) -> list[str]:
    seen = set()
    out = []
    for raw in tags:
        t = raw.strip()
        if not t:
            continue
        low = t.lower()
        if low not in seen:
            seen.add(low)
            out.append(t)
    return out


_UNSAFE = re.compile(r"[/\\\x00-\x1f\x7f\u0080-\u009f]+")


def _safe_file_stem(title: str) -> str:
    cleaned = _UNSAFE.sub("", title.strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"^[_.\s]+|[_.\s]+$", "", cleaned)
    if not cleaned:
        return "song"
    return cleaned[:64]


def _chord_pro():
    from chords.formats import ChordPro

    return ChordPro


def _locked(method):
    """Runs a mutating SongLibrary method under the library's lock (see ``SongLibrary.lock``)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.lock():
            return method(self, *args, **kwargs)
    return wrapper


class SongLibrary:
    """File-backed song library under ``root_dir``."""

    def __init__(self, root_dir: str, clock=None):
        self.root_dir = str(root_dir)
        self._clock = clock or _now_utc

    def _now(self) -> datetime:
        when = self._clock()
        if when.tzinfo is None:
            when = when.astimezone()
        return when.astimezone(timezone.utc)

    @property
    def trash_dir(self) -> str:
        return os.path.join(self.root_dir, ".trash")

    def lock(self) -> FileLock:
        """The library's exclusive lock (``<root>/.lock``, ``fcntl.flock``, re-entrant in this
        process). Every read-modify-write of the library holds it, so the window and
        ``chords-core`` never lose each other's changes. The file is empty and, like ``.trash``,
        not an entry (Maprisma Chords ignores it)."""
        self._ensure_root()
        return FileLock(os.path.join(self.root_dir, ".lock"))

    def _ensure_root(self) -> None:
        make_private_folder(self.root_dir)
        chmod_path(self.root_dir, 0o700)

    def _ensure_trash(self) -> None:
        self._ensure_root()
        make_private_folder(self.trash_dir)
        chmod_path(self.trash_dir, 0o700)

    @staticmethod
    def _validate_id(eid: str) -> None:
        if not _valid_id(eid):
            raise LibraryError("invalid_id", f'Invalid library entry id: "{eid}"')

    def entry_dir(self, eid: str) -> str:
        """Folder path for entry ``eid``."""
        self._validate_id(eid)
        return os.path.join(self.root_dir, eid)

    def _trash_entry_dir(self, eid: str) -> str:
        self._validate_id(eid)
        return os.path.join(self.trash_dir, eid)

    def prepare_entry_dir(self, eid: str) -> str:
        """Ensures the private 0700 folder of ``eid`` exists and returns its path."""
        self._ensure_root()
        folder = self.entry_dir(eid)
        make_private_folder(folder)
        chmod_path(folder, 0o700)
        return folder

    def generate_id(self) -> str:
        """A unique URL-safe entry id (base-36 milliseconds + 6 random characters)."""
        self._ensure_root()
        for _ in range(32):
            ts = _base36(int(self._now().timestamp() * 1000))
            rand = "".join(secrets.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(6))
            eid = f"{ts}-{rand}"
            if file_type(self.entry_dir(eid)) == "notFound" and file_type(self._trash_entry_dir(eid)) == "notFound":
                return eid
        raise LibraryError("id_collision", "Could not allocate unique entry id")

    # -- reading

    def get(self, eid: str) -> LibraryEntry | None:
        """One entry, or None."""
        if not _valid_id(eid):
            return None
        return self._read_entry_from_dir(self.entry_dir(eid))

    def _require(self, eid: str) -> LibraryEntry:
        entry = self.get(eid)
        if entry is None:
            raise LibraryError("not_found", f"Library entry not found: {eid}")
        return entry

    def _read_entry_from_dir(self, folder: str, folder_id: str | None = None) -> LibraryEntry | None:
        if file_type(folder) != "directory":
            return None
        raw = read_regular_no_follow(os.path.join(folder, "entry.json"), max_bytes=_MAX_META_BYTES)
        if not raw:
            return None
        try:
            data = _loads(raw)
            if not isinstance(data, dict):
                return None
            parsed = LibraryEntry.from_json(data)
        except _PARSE_ERRORS:
            return None
        # the folder name is the canonical id; repair mismatches (e.g. copied folders)
        expected = folder_id or os.path.basename(folder)
        return parsed if parsed.id == expected else parsed._with_id(expected)

    def _write_entry(self, entry: LibraryEntry, known_categories=None) -> LibraryEntry:
        """Writes ``entry.json``. Ids of categories that are gone are dropped here (not while a broken
        ``categories.json`` reads as none: the songs keep them until the file is fixed or the user
        changes the categories). ``known_categories`` (a set of ids) skips reading the file again."""
        if entry.categories:
            if known_categories is None:
                cats, ok = self.read_categories()
                known_categories = {c.id for c in cats} if ok else None
            if known_categories is not None:
                kept = tuple(c for c in entry.categories if c in known_categories)
                if kept != entry.categories:
                    entry = entry.copy_with(categories=kept)
        folder = self.prepare_entry_dir(entry.id)
        atomic_private_write(os.path.join(folder, "entry.json"), _pretty(entry.to_json()), private_folder=True)
        return entry

    # -- categories

    @property
    def categories_file(self) -> str:
        """``<library>/categories.json``."""
        return os.path.join(self.root_dir, "categories.json")

    def read_categories(self) -> tuple:
        """``(categories, ok)``: the library's categories in their order, and whether the file could be
        read (a missing file is fine: no categories). A broken file (not JSON, wrong shape, a
        symlink, too big) reads as no categories with ``ok`` False: nothing prunes songs' ids or
        overwrites it until the user changes the categories. Bounded, never through a symlink."""
        path = self.categories_file
        if file_type(path) == "notFound":
            return [], True
        raw = read_regular_no_follow(path, max_bytes=_MAX_CATEGORIES_BYTES)
        if not raw:
            return [], False
        try:
            return parse_categories_json(raw), True
        except (*_PARSE_ERRORS, RecursionError):
            return [], False

    def categories(self) -> list:
        """The library's categories in their order (none when ``categories.json`` is broken)."""
        return self.read_categories()[0]

    def _write_categories(self, categories) -> None:
        self._ensure_root()
        atomic_private_write(self.categories_file, categories_json_text(categories), private_folder=True)

    @staticmethod
    def _pick_category(all_categories, id_or_name: str) -> LibraryCategory | None:
        for c in all_categories:
            if c.id == id_or_name:
                return c
        low = (id_or_name or "").strip().lower()
        for c in all_categories:
            if c.name.lower() == low:
                return c
        return None

    def find_category(self, id_or_name: str) -> LibraryCategory | None:
        """The category with id ``id_or_name``, else the one named so (any case)."""
        return self._pick_category(self.categories(), id_or_name)

    def _require_category(self, all_categories, id_or_name: str) -> LibraryCategory:
        c = self._pick_category(all_categories, id_or_name)
        if c is None:
            raise LibraryError("category_not_found", f"No such category: {id_or_name}")
        return c

    @staticmethod
    def _checked_name(all_categories, name, except_id: str | None = None) -> str:
        clean = normalize_category_name(name)
        if clean is None:
            raise LibraryError("invalid_category_name",
                               f"A category name has 1 to {MAX_CATEGORY_NAME_CHARS} characters")
        low = clean.lower()
        if any(c.id != except_id and c.name.lower() == low for c in all_categories):
            raise LibraryError("category_exists", f'There is a category "{clean}" already')
        return clean

    @staticmethod
    def _new_category_id(all_categories) -> str:
        taken = {c.id for c in all_categories}
        while True:
            cid = f"c-{secrets.token_hex(6)}"
            if cid not in taken:
                return cid

    @_locked
    def add_category(self, name: str, color: str | None = None) -> LibraryCategory:
        """Adds a category named ``name`` (1–40 characters, unique in any case) with ``color``
        (``#rrggbb``, None = the theme's accent) at the end."""
        all_categories = self.categories()
        if len(all_categories) >= MAX_CATEGORIES:
            raise LibraryError("too_many_categories", f"A library has at most {MAX_CATEGORIES} categories")
        category = LibraryCategory(id=self._new_category_id(all_categories), name=self._checked_name(all_categories, name),
                                   color=normalize_category_color(color))
        self._write_categories([*all_categories, category])
        return category

    @_locked
    def rename_category(self, id_or_name: str, name: str) -> LibraryCategory:
        all_categories = self.categories()
        old = self._require_category(all_categories, id_or_name)
        renamed = dataclasses.replace(old, name=self._checked_name(all_categories, name, except_id=old.id))
        self._write_categories([renamed if c.id == old.id else c for c in all_categories])
        return renamed

    @_locked
    def set_category_color(self, id_or_name: str, color: str | None) -> LibraryCategory:
        """Sets the colour of a category: ``#rrggbb``, or None for the theme's accent."""
        all_categories = self.categories()
        old = self._require_category(all_categories, id_or_name)
        updated = dataclasses.replace(old, color=normalize_category_color(color))
        self._write_categories([updated if c.id == old.id else c for c in all_categories])
        return updated

    @_locked
    def move_category(self, id_or_name: str, delta: int) -> list:
        """Moves a category ``delta`` places (−1 up, +1 down), clamped to the list."""
        all_categories = list(self.categories())
        c = self._require_category(all_categories, id_or_name)
        frm = next(i for i, x in enumerate(all_categories) if x.id == c.id)
        to = _clamp(frm + int(delta), 0, len(all_categories) - 1)
        if to != frm:
            all_categories.insert(to, all_categories.pop(frm))
            self._write_categories(all_categories)
        return all_categories

    def category_song_count(self, cid: str) -> int:
        """How many songs are in the category ``cid``."""
        return sum(1 for e in self._all_entries(self.root_dir) if cid in e.categories)

    def category_song_counts(self) -> dict[str, int]:
        """Songs per category id, in one scan of the library (``category list`` with hundreds of
        categories must not read every ``entry.json`` once per category)."""
        counts: dict[str, int] = {}
        for e in self._all_entries(self.root_dir):
            for cid in set(e.categories):
                counts[cid] = counts.get(cid, 0) + 1
        return counts

    @_locked
    def delete_category(self, id_or_name: str) -> int:
        """Deletes a category and takes its id off every song, in one locked pass. Returns how many
        songs lost it."""
        all_categories = self.categories()
        gone = self._require_category(all_categories, id_or_name)
        rest = [c for c in all_categories if c.id != gone.id]
        self._write_categories(rest)
        known = {c.id for c in rest}
        count = 0
        for e in self._all_entries(self.root_dir):
            if gone.id not in e.categories:
                continue
            self._write_entry(e.copy_with(categories=tuple(c for c in e.categories if c != gone.id)), known)
            count += 1
        return count

    @_locked
    def set_style(self, eid: str, style: str | None) -> LibraryEntry:
        """Sets the song's style (``normalize_style``; None or empty clears it)."""
        entry = self._require(eid)
        clean = normalize_style(style)
        if clean is None and isinstance(style, str) and style.strip():
            raise LibraryError("invalid_style", f"A style has 1 to {MAX_STYLE_CHARS} characters")
        updated = entry.copy_with(clear_style=True) if clean is None else entry.copy_with(style=clean)
        return self._write_entry(updated)

    @_locked
    def set_categories(self, eid: str, category_ids) -> LibraryEntry:
        """Sets the song's categories (ids of existing categories, at most MAX_SONG_CATEGORIES)."""
        entry = self._require(eid)
        known = {c.id for c in self.categories()}
        ids = []
        for c in category_ids:
            if c not in known:
                raise LibraryError("category_not_found", f"No such category: {c}")
            if c not in ids:
                ids.append(c)
        if len(ids) > MAX_SONG_CATEGORIES:
            raise LibraryError("too_many_categories", f"A song is in at most {MAX_SONG_CATEGORIES} categories")
        return self._write_entry(entry.copy_with(categories=tuple(ids)), known)

    def find_by_youtube_id(self, video_id: str) -> LibraryEntry | None:
        """The entry of a YouTube video id (a Listen recording of it counts as that video)."""
        if not isinstance(video_id, str) or not _YOUTUBE_ID.match(video_id):
            return None
        for entry in self._all_entries(self.root_dir):
            if entry.source.youtube_id == video_id:
                return entry
        return None

    def find_by_youtube_url(self, url: str) -> LibraryEntry | None:
        vid = extract_youtube_video_id(url)
        return None if vid is None else self.find_by_youtube_id(vid)

    def list(self, search: str | None = None, sort: LibrarySort = LibrarySort.added_desc, tag: str | None = None,
             source: SourceKind | None = None, favourite_only: bool | None = None, artist: str | None = None,
             style: str | None = None, category: str | None = None) -> list[LibraryEntry]:
        """Entries with optional search (title, artist, notes, tags), filters (``artist`` any case,
        ``style`` a stored style any case, ``category`` an id) and sort order."""
        entries = filter_by_facets(self._all_entries(self.root_dir), artist=artist, style=style, category=category)
        if source is not None:
            entries = [e for e in entries if e.source.kind == source]
        if favourite_only is True:
            entries = [e for e in entries if e.favourite]
        if tag is not None and tag.strip():
            want = tag.strip().lower()
            entries = [e for e in entries if any(t.lower() == want for t in e.tags)]
        if search is not None and search.strip():
            q = search.strip().lower()
            entries = [e for e in entries if q in e.title.lower() or q in e.artist.lower() or q in e.notes.lower()
                       or any(q in t.lower() for t in e.tags)]
        if sort == LibrarySort.added_desc:
            entries.sort(key=lambda e: e.added_at, reverse=True)
        elif sort == LibrarySort.added_asc:
            entries.sort(key=lambda e: e.added_at)
        elif sort == LibrarySort.title_asc:
            entries.sort(key=lambda e: e.title.lower())
        elif sort == LibrarySort.title_desc:
            entries.sort(key=lambda e: e.title.lower(), reverse=True)
        else:
            played = sorted((e for e in entries if e.last_played_at is not None), key=lambda e: e.last_played_at,
                            reverse=True)
            never = sorted((e for e in entries if e.last_played_at is None), key=lambda e: e.added_at, reverse=True)
            entries = played + never
        return entries

    def _all_entries(self, base_dir: str) -> list[LibraryEntry]:
        if file_type(base_dir) != "directory":
            return []
        out = []
        try:
            items = list(os.scandir(base_dir))
        except OSError:
            return []
        for item in items:
            try:
                if not item.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name = item.name
            if name.startswith(".") or not _valid_id(name):
                continue
            entry = self._read_entry_from_dir(item.path, folder_id=name)
            if entry is not None:
                out.append(entry)
        return out

    # -- writing

    def add(self, *, title: str, source: SongSource, id: str | None = None, artist: str = "",
            duration_seconds: float | None = None, key=None, capo: int = 0, tags=(), favourite: bool = False,
            notes: str = "", song=None, analysis=None, audio_source_path: str | None = None,
            keep_audio: bool = True, max_import_minutes: int | None = None, cancel=None,
            style: str | None = None) -> LibraryEntry:
        """Adds a song. A YouTube video already in the library (downloaded or recorded with
        Listen) gives the existing entry instead of a duplicate.

        The audio copy streams in 1 MiB chunks (bounded memory) and may take seconds for a big
        file, so call it off the GTK main loop. It is capped by ``max_import_minutes`` (the
        Settings value, see :func:`audio_copy_limit_bytes`); ``cancel`` (``is_set()``) stops it
        with ``LibraryError("cancelled")``. The library lock is not held while copying. On any
        failure the new song folder is removed again."""
        resolved_key = key
        if resolved_key is None and song is not None:
            resolved_key = song.key
        if resolved_key is None and analysis is not None and analysis.key is not None:
            resolved_key = analysis.key.key
        resolved_capo = capo if capo != 0 else (song.capo if song is not None else 0)
        ext = None
        if keep_audio and audio_source_path:
            ext = _extension(audio_source_path).lower()
            if ext not in SUPPORTED_AUDIO_EXTENSIONS:
                raise LibraryError("unsupported_audio", f"Unsupported audio extension: {ext}")
        limit = audio_copy_limit_bytes(max_import_minutes)
        if id is not None:
            self._validate_id(id)
        video_id = source.youtube_id

        with self.lock():
            if video_id is not None:
                existing = self.find_by_youtube_id(video_id)
                if existing is not None:
                    return existing
            entry_id = id if id is not None else self.generate_id()
            if file_type(self.entry_dir(entry_id)) != "notFound":
                raise LibraryError("already_exists", f'Library entry "{entry_id}" already exists')
            folder = self.prepare_entry_dir(entry_id)
        try:
            audio_file = None
            if ext is not None:
                audio_file = f"audio{ext}"
                try:
                    copied = copy_private_file(audio_source_path, os.path.join(folder, audio_file), limit,
                                               follow=True, private_folder=True, cancel=cancel)
                except InterruptedError:
                    raise LibraryError("cancelled", "Import cancelled") from None
                if not copied:
                    if _source_too_big(audio_source_path, limit):
                        raise LibraryError("audio_too_large",
                                           f"Audio file is larger than {limit // 1_000_000} MB: {audio_source_path}")
                    raise LibraryError("audio_unreadable", f"Could not read audio file: {audio_source_path}")

            entry = LibraryEntry(
                id=entry_id,
                title=title.strip() or "Untitled",
                artist=artist.strip(),
                source=source,
                added_at=self._now(),
                duration_seconds=duration_seconds,
                key=resolved_key,
                capo=resolved_capo,
                tags=tuple(_normalize_tags(tags)),
                favourite=favourite,
                notes=notes,
                audio_file=audio_file,
                style=normalize_style(style),
            )
            with self.lock():
                if video_id is not None:
                    existing = self.find_by_youtube_id(video_id)
                    if existing is not None:  # added meanwhile by another writer
                        _remove_tree(folder)
                        return existing
                if song is not None:
                    atomic_private_write(os.path.join(folder, "song.cho"), _chord_pro().write(song),
                                         private_folder=True)
                if analysis is not None:
                    atomic_private_write(os.path.join(folder, "analysis.json"), _pretty(analysis.to_json()),
                                         private_folder=True)
                entry = self._write_entry(entry)  # last: the folder becomes an entry only when complete
        except BaseException:
            _remove_tree(folder)
            raise
        return entry

    @_locked
    def attach_audio_file(self, eid: str, file_name: str, duration_seconds: float | None = None) -> LibraryEntry:
        """Registers an audio file the engine already wrote into the entry folder (``audio.m4a``)."""
        entry = self._require(eid)
        if (not isinstance(file_name, str) or "/" in file_name or "\\" in file_name or "\x00" in file_name
                or ".." in file_name or not file_name.startswith("audio.") or len(file_name) > 64):
            raise LibraryError("invalid_audio", f"Invalid audio filename: {file_name!r:.80}")
        ext = _extension(file_name).lower()
        if ext not in SUPPORTED_AUDIO_EXTENSIONS:
            raise LibraryError("unsupported_audio", f"Unsupported audio extension: {ext}")
        full = os.path.join(self.entry_dir(eid), file_name)
        if file_type(full) != "file":
            raise LibraryError("audio_missing", f"Audio file missing: {file_name}")
        chmod_path(full, 0o600)
        updated = entry.copy_with(audio_file=file_name,
                                  duration_seconds=duration_seconds if duration_seconds is not None else entry.duration_seconds)
        return self._write_entry(updated)

    @_locked
    def rename(self, eid: str, title: str | None = None, artist: str | None = None) -> LibraryEntry:
        entry = self._require(eid)
        next_title = entry.title if title is None else title.strip()
        if not next_title:
            raise LibraryError("invalid_title", "Title cannot be empty")
        updated = entry.copy_with(title=next_title, artist=entry.artist if artist is None else artist.strip())
        return self._write_entry(updated)

    @_locked
    def set_notes(self, eid: str, notes: str) -> LibraryEntry:
        return self._write_entry(self._require(eid).copy_with(notes=notes))

    @_locked
    def set_tags(self, eid: str, tags) -> LibraryEntry:
        return self._write_entry(self._require(eid).copy_with(tags=tuple(_normalize_tags(tags))))

    @_locked
    def add_tag(self, eid: str, tag: str) -> LibraryEntry:
        entry = self._require(eid)
        return self.set_tags(eid, [*entry.tags, tag])

    @_locked
    def remove_tag(self, eid: str, tag: str) -> LibraryEntry:
        entry = self._require(eid)
        drop = tag.strip().lower()
        return self.set_tags(eid, [t for t in entry.tags if t.lower() != drop])

    @_locked
    def set_favourite(self, eid: str, favourite: bool) -> LibraryEntry:
        return self._write_entry(self._require(eid).copy_with(favourite=favourite))

    @_locked
    def toggle_favourite(self, eid: str) -> LibraryEntry:
        return self.set_favourite(eid, not self._require(eid).favourite)

    @_locked
    def mark_played(self, eid: str) -> LibraryEntry:
        return self._write_entry(self._require(eid).copy_with(last_played_at=self._now()))

    # -- song.cho, analysis.json, practice.json

    def read_song(self, eid: str):
        """The saved ChordPro sheet (``song.cho``) as a Song, or None."""
        self._require(eid)
        raw = read_regular_no_follow(os.path.join(self.entry_dir(eid), "song.cho"), max_bytes=_MAX_META_BYTES)
        if not raw:
            return None
        return _chord_pro().parse(raw)

    @_locked
    def write_song(self, eid: str, song) -> None:
        """Writes ``song.cho`` and syncs the sounding key (kept when ``song.key`` is None) and capo."""
        entry = self._require(eid)
        atomic_private_write(os.path.join(self.entry_dir(eid), "song.cho"), _chord_pro().write(song), private_folder=True)
        self._write_entry(entry.copy_with(key=song.key if song.key is not None else entry.key, capo=song.capo))

    def read_analysis(self, eid: str):
        """The cached engine analysis (``analysis.json``) as an AnalysisResult, or None."""
        from chords.song import AnalysisResult

        self._require(eid)
        raw = read_regular_no_follow(os.path.join(self.entry_dir(eid), "analysis.json"), max_bytes=_MAX_ANALYSIS_BYTES)
        if not raw:
            return None
        try:
            data = _loads(raw)
            if not isinstance(data, dict):
                return None
            return AnalysisResult.from_json(data)
        except _PARSE_ERRORS:
            return None

    @_locked
    def write_analysis(self, eid: str, analysis) -> None:
        entry = self._require(eid)
        atomic_private_write(os.path.join(self.entry_dir(eid), "analysis.json"), _pretty(analysis.to_json()),
                             private_folder=True)
        if analysis.key is not None and entry.key is None:
            self._write_entry(entry.copy_with(key=analysis.key.key))

    def read_practice(self, eid: str) -> PracticeState:
        """``practice.json`` (defaults when missing or broken)."""
        self._require(eid)
        raw = read_regular_no_follow(os.path.join(self.entry_dir(eid), "practice.json"), max_bytes=_MAX_META_BYTES)
        if not raw:
            return PracticeState()
        try:
            data = _loads(raw)
            if not isinstance(data, dict):
                return PracticeState()
            return PracticeState.from_json(data)
        except _PARSE_ERRORS:
            return PracticeState()

    @_locked
    def write_practice(self, eid: str, state: PracticeState) -> None:
        self._require(eid)
        atomic_private_write(os.path.join(self.entry_dir(eid), "practice.json"), _pretty(state.to_json()),
                             private_folder=True)

    # -- audio

    def audio_file_path(self, eid: str) -> str | None:
        """Full path of the stored audio file, or None."""
        entry = self._require(eid)
        name = entry.audio_file
        if not valid_audio_file_name(name):
            return None
        full = os.path.join(self.entry_dir(eid), name)
        return full if file_type(full) == "file" else None

    @_locked
    def remove_audio(self, eid: str) -> LibraryEntry:
        """Removes the audio file, keeps the sheet, analysis, metadata and practice state."""
        entry = self._require(eid)
        path = self.audio_file_path(eid)
        if path is not None:
            try:
                os.unlink(path)
            except OSError:
                pass
        return self._write_entry(entry.copy_with(clear_audio_file=True))

    def reanalyse(self, eid: str, engine, update_sheet: bool = True, beats_per_bar: int = 4,
                  max_seconds: int | None = None, capture: str | None = None) -> LibraryEntry:
        """Re-analyses an entry with ``engine`` (local audio, its YouTube link or the original
        file), saves ``analysis.json`` and (``update_sheet``) a new ``song.cho``. ``engine`` has
        synchronous ``load_file``/``load_url``/``analyse`` (``FakeEngine``)."""
        from chords.simplifier import Simplifier

        entry = self._require(eid)
        folder = self.entry_dir(eid)
        local_audio = self.audio_file_path(eid)
        if local_audio is not None:
            loaded = engine.load_file(local_audio, dest_dir=folder, max_seconds=max_seconds)
        elif entry.source.kind == SourceKind.youtube and entry.source.url is not None:
            loaded = engine.load_url(entry.source.url, dest_dir=folder, max_seconds=max_seconds)
        elif (entry.source.kind == SourceKind.file and entry.source.original_path is not None
              and os.path.isfile(entry.source.original_path)):
            loaded = engine.load_file(entry.source.original_path, dest_dir=folder, max_seconds=max_seconds)
        else:
            raise LibraryError("no_audio", f'Entry "{eid}" has no audio source to analyse')

        analysis = engine.analyse(capture=capture)
        with self.lock():
            self.write_analysis(eid, analysis)
            new_key = analysis.key.key if analysis.key is not None else entry.key
            updated = self._require(eid).copy_with(duration_seconds=loaded.duration, key=new_key)
            if loaded.audio_path:
                canonical_dir = _canonical_path(folder)
                canonical_audio = _canonical_path(loaded.audio_path)
                name = os.path.basename(canonical_audio)
                if (_is_within(canonical_dir, canonical_audio) and os.path.dirname(canonical_audio) == canonical_dir
                        and valid_audio_file_name(name) and file_type(canonical_audio) == "file"):
                    chmod_path(canonical_audio, 0o600)
                    updated = updated.copy_with(audio_file=name)
            updated = self._write_entry(updated)

        if update_sheet:
            generated = Simplifier.from_timeline(
                analysis.chords, analysis.beats, downbeats=analysis.downbeats, beats_per_bar=beats_per_bar,
                title=updated.title, artist=updated.artist, key=updated.key,
                tempo=analysis.tempo_bpm if analysis.tempo_bpm > 0 else None,
            )
            self.write_song(eid, generated)
            updated = self._require(eid)
        return updated

    # -- trash

    def _allocate_unique_trash_dir(self, eid: str) -> str:
        for n in range(2, 10000):
            suffix = f"_{n}"
            prefix = eid[:64 - len(suffix)]
            candidate = os.path.join(self.trash_dir, f"{prefix}{suffix}")
            if file_type(candidate) == "notFound":
                return candidate
        raise LibraryError("trash_collision", f'Could not allocate unique trash folder for "{eid}"')

    @_locked
    def delete(self, eid: str) -> None:
        """Moves the entry folder to ``.trash/<id>/`` (see ``undo_delete``); an older trashed copy
        of the same id is kept as ``<id>_2``, ``<id>_3``, …"""
        self._require(eid)
        self._ensure_trash()
        src = self.entry_dir(eid)
        dst = self._trash_entry_dir(eid)
        if file_type(dst) != "notFound":
            os.rename(dst, self._allocate_unique_trash_dir(eid))
        os.rename(src, dst)

    @_locked
    def undo_delete(self, eid: str) -> LibraryEntry:
        """Restores an entry from the trash."""
        self._validate_id(eid)
        src = self._trash_entry_dir(eid)
        if file_type(src) != "directory":
            raise LibraryError("not_in_trash", f'Entry "{eid}" is not in trash')
        dst = self.entry_dir(eid)
        if file_type(dst) != "notFound":
            raise LibraryError("already_exists", f'Entry "{eid}" already exists in library')
        trashed = self._read_entry_from_dir(src, folder_id=eid)
        if trashed is None:  # no readable entry.json: never move a broken folder into the library
            raise LibraryError("not_found", f'Trashed entry "{eid}" is unreadable')
        vid = trashed.source.youtube_id
        if vid is not None and self.find_by_youtube_id(vid) is not None:
            raise LibraryError("duplicate_youtube", f'An active library entry for YouTube video "{vid}" already exists')
        os.rename(src, dst)
        try:
            restored = self._write_entry(self._require(eid))
        except BaseException:
            # Not restored after all (entry.json not writable …): back into the trash, so the
            # library never shows a half-restored entry and a later undo can try again.
            try:
                if file_type(src) == "notFound":
                    os.rename(dst, src)
            except OSError:
                pass
            raise
        return restored

    def list_trash(self) -> list[LibraryEntry]:
        return self._all_entries(self.trash_dir)

    @_locked
    def purge_from_trash(self, eid: str) -> None:
        self._validate_id(eid)
        target = self._trash_entry_dir(eid)
        if file_type(target) == "directory":
            shutil.rmtree(target)

    @_locked
    def empty_trash(self) -> None:
        if file_type(self.trash_dir) != "directory":
            return
        for item in list(os.scandir(self.trash_dir)):
            _remove_tree(item.path)

    # -- export and size

    def export_entry(self, eid: str, dest_dir: str, include_audio: bool = False) -> ExportResult:
        """Writes ``<safe-title>.cho`` (when there is a sheet) into ``dest_dir`` and copies the audio
        only with ``include_audio`` for a file source (never YouTube audio); ``-2``, ``-3`` … on clashes."""
        entry = self._require(eid)
        os.makedirs(dest_dir, exist_ok=True)
        base = _safe_file_stem(entry.title)
        song = self.read_song(eid)
        src_audio = audio_ext = None
        if include_audio and entry.source.kind == SourceKind.file:
            src_audio = self.audio_file_path(eid)
            if src_audio is not None:
                audio_ext = _extension(src_audio)
        extensions = ([".cho"] if song is not None else []) + ([audio_ext] if audio_ext is not None else [])
        stem = self._unique_export_stem(dest_dir, base, extensions)
        chord_pro_path = None
        if song is not None:
            chord_pro_path = os.path.join(dest_dir, f"{stem}.cho")
            atomic_private_write(chord_pro_path, _chord_pro().write(song))
        exported_audio = None
        if src_audio is not None and audio_ext is not None:
            target = os.path.join(dest_dir, f"{stem}{audio_ext}")
            if copy_private_file(src_audio, target, audio_copy_limit_bytes(_MAX_IMPORT_MINUTES), follow=False):
                exported_audio = target
        return ExportResult(chord_pro_path=chord_pro_path, audio_path=exported_audio)

    @staticmethod
    def _unique_export_stem(dest_dir: str, base: str, extensions) -> str:
        def clashes(stem: str) -> bool:
            return any(file_type(os.path.join(dest_dir, f"{stem}{ext}")) != "notFound" for ext in extensions)
        if not clashes(base):
            return base
        for n in range(2, 10000):
            candidate = f"{base}-{n}"
            if not clashes(candidate):
                return candidate
        raise LibraryError("export_collision", f'Could not allocate unique export filename for "{base}"')

    def entry_size_bytes(self, eid: str) -> int:
        """Bytes of one entry (regular files only, links not followed)."""
        self._require(eid)
        return _dir_size_bytes(self.entry_dir(eid))

    def total_size_bytes(self, include_trash: bool = False) -> int:
        """Bytes of all active entries (and the trash with ``include_trash``)."""
        total = sum(_dir_size_bytes(self.entry_dir(e.id)) for e in self._all_entries(self.root_dir))
        if include_trash:
            total += sum(_dir_size_bytes(self._trash_entry_dir(e.id)) for e in self._all_entries(self.trash_dir))
        return total
