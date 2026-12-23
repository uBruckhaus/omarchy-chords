"""The window's state: the library list, a running import, the open song with its sheet options,
and the practice player. Pages listen to it; the practice clock has its own notifier so the 30 ms
position ticks only redraw the practice page. Port of model.dart (names 1:1, snake_case).

Async: every Dart `Future` method is an `async def` wrapped by `@fire`, so calling it schedules it
on the running asyncio loop (GLib's in the window, a plain one in tests) and returns the Task.
"""
from __future__ import annotations

import asyncio
import copy
import inspect
import math
import functools
import os
import re
import sys
import warnings
from datetime import datetime

from ui import core_bridge as core
from ui.core_bridge import (EngineError, EventStream, call_maybe_async, naming_of, song_has_lyrics,
                            tr, trf)
from chords.settings import (MAX_COLLAPSED_GROUPS, ai_effective, clamp_practice_speed, practice_speed_limits,
                             valid_collapsed_group_key)
from ui.labels import error_text, style_label
from chords.ai.prompts import clean_instruments
from chords.ai.sanitize import clip_line

# --- async plumbing ------------------------------------------------------------------------------


def _loop() -> asyncio.AbstractEventLoop:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return asyncio.get_event_loop_policy().get_event_loop()


def _report(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    e = task.exception()
    if e is not None:
        print(f"chords: background task failed: {e!r}", file=sys.stderr)


# The event loop keeps only weak references to tasks: every task started here is held until done.
_TASKS: set = set()


def spawn(coro) -> asyncio.Task:
    """Dart's `unawaited(f())`: run it, report a crash on stderr (held strongly until it ends)."""
    task = _loop().create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    task.add_done_callback(_report)
    return task


def _load_ai_helpers(services) -> list[dict]:
    """chords.ai's helper list (agents + model servers) as dicts: id, name, ready, note, kind, tokens."""
    try:
        states = services.ai_helper_states()
    except Exception as e:  # noqa: BLE001 - no helpers is a normal state
        print(f"chords: AI helpers: {e!r}", file=sys.stderr)
        return []
    out = []
    for h in states or []:
        if isinstance(h, dict) and isinstance(h.get("id"), str):
            out.append({"kind": "agent", "tokens": "plan", "ready": True, **h})
    return out


def opened(task, model, id_: str) -> bool:
    """`model.open(id_)`'s task ended with the song open (not deleted meanwhile, not failed, no
    other song opened since): only then a page opens or an export starts."""
    if not task.done() or task.cancelled() or task.exception() is not None:
        return False
    return task.result() is True and model.current_id == id_


def fire(fn):
    """An `async def` that starts when called (returns its Task, awaitable)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return spawn(fn(*args, **kwargs))
    wrapper.coroutine = fn
    return wrapper


def _write_sheet_export(folder: str, name: str, pdf_bytes: bytes, cho_bytes: bytes | None) -> str:
    """Export PDF (and the .cho next to it) into `folder` as new 0600 files numbered " (2)" …;
    the .cho failing takes the PDF back. Plain file work: runs in the export worker thread."""
    dir_fd = core.open_export_folder(folder)
    try:
        for n in range(1, 1000):
            base = name if n == 1 else f"{name} ({n})"
            pdf_name = base + ".pdf"
            cho_name = base + ".cho"
            try:
                pdf_id = core.write_new_private_at(dir_fd, pdf_name, pdf_bytes)
            except FileExistsError:
                continue
            if cho_bytes is not None:
                try:
                    core.write_new_private_at(dir_fd, cho_name, cho_bytes)
                except FileExistsError:
                    core.unlink_if_same_at(dir_fd, pdf_name, pdf_id)
                    continue
                except BaseException:
                    core.unlink_if_same_at(dir_fd, pdf_name, pdf_id)
                    raise
            return os.path.join(folder, pdf_name)
        raise FileExistsError(17, "Too many existing export files", folder)
    finally:
        os.close(dir_fd)


def _write_notes_export(folder: str, name: str, pdf_bytes: bytes) -> str:
    """A Notes PDF into `folder` as a new 0600 file numbered " (2)" …, never over a file. Plain
    file work: runs in the export worker thread."""
    dir_fd = core.open_export_folder(folder)
    try:
        for n in range(1, 1000):
            base = name if n == 1 else f"{name} ({n})"
            filename = base + ".pdf"
            try:
                core.write_new_private_at(dir_fd, filename, pdf_bytes)
                return os.path.join(folder, filename)
            except FileExistsError:
                continue
        raise FileExistsError(17, "Too many existing export files", folder)
    finally:
        os.close(dir_fd)


class ChangeNotifier:
    def __init__(self):
        self._listeners: list = []

    def add_listener(self, fn) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def notify_listeners(self) -> None:
        for fn in list(self._listeners):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - one page's bug must not stop the others
                print(f"chords: listener failed: {e!r}", file=sys.stderr)

    def dispose(self) -> None:
        self._listeners = []


class ValueNotifier(ChangeNotifier):
    def __init__(self, value):
        super().__init__()
        self._value = value

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, v):
        if v == self._value:
            return
        self._value = v
        self.notify_listeners()


def _enum(name: str, member: str):
    e = getattr(core, name, None)
    return getattr(e, member, member) if e is not None else member


#: Sentinel for AI send methods: bind model.ai_helper_shown synchronously before dispatch unless the
#: caller pins the helper id rendered in its visible notice.
_USE_MODEL_SHOWN = object()

#: The most UTF-8 bytes of one part of an export file name (title, instrument).
SAFE_NAME_BYTES = 100
#: How long an AI click right after the start waits for the helper check (seconds).
AI_CHECK_WAIT_SECONDS = 15.0
VIDEO_CACHE_MAX = 64          # YouTube searches kept for this run (oldest dropped first)


def _kind_name(k) -> str:
    return getattr(k, "name", None) or str(k)


PracticeView = getattr(core, "PracticeView", None)

# --- module level (model.dart) ----------------------------------------------------------------------

# Audio the engine reads (the library's supported extensions).
audio_extensions = set(core.SUPPORTED_AUDIO_EXTENSIONS)

# Chord sheet files opened as text.
sheet_extensions = {".cho", ".chopro", ".chordpro", ".crd", ".pro", ".txt"}

MAX_SHEET_FILE = 1024 * 1024
CANCEL_WAIT_SECONDS = 15.0
MAX_ENGINE_SECONDS = 7200


class ImportJob:
    def __init__(self, label: str, stage: str = "decode"):
        self.label = label
        self.stage = stage
        self.fraction: float | None = None
        self.entry_id: str | None = None
        self.cancelled = False
        # Listen: seconds recorded, the level (0…1) and whether it is silent now.
        self.seconds = 0.0
        self.level = 0.0
        self.silent = False
        # Listen started from a YouTube link.
        self.url: str | None = None
        # Listen: the engine is recording (capture_start answered).
        self.started = False
        # The task running this import (Cancel waits for it, so the engine's job slot is free after).
        self.task: asyncio.Task | None = None
        # Reanalyse: the worker thread's future.
        self.worker = None
        # The audio is in the library and the analysis runs: a failure from here on keeps the entry.
        self.analysing = False
        # set by Cancel: stops the library's audio copy on its worker thread
        import threading
        self.cancel_event = threading.Event()

    def attach(self) -> None:
        try:
            self.task = asyncio.current_task()
        except RuntimeError:
            self.task = None

    @property
    def listening(self) -> bool:
        return self.stage == "capture"


class Notice:
    """A snack bar message, optionally with one action (Undo, Listen instead)."""

    def __init__(self, text: str, action: str | None = None, on_action=None):
        self.text = text
        self.action = action
        self.on_action = on_action


class SheetOptions:
    """How the sheet is shown: transposed (the sound moves), a capo (`capo` None: the song's own),
    Easy (the simplifier picks the capo), Reduce. Kept in the song's practice.json."""

    def __init__(self, transpose: int = 0, capo: int | None = None, easy: bool = False, reduce: bool = False):
        self.transpose = transpose
        self.capo = capo
        self.easy = easy
        self.reduce = reduce

    def copy_with(self, transpose=None, capo=None, easy=None, reduce=None) -> "SheetOptions":
        return SheetOptions(transpose=self.transpose if transpose is None else transpose,
                            capo=self.capo if capo is None else capo,
                            easy=self.easy if easy is None else easy,
                            reduce=self.reduce if reduce is None else reduce)

    @staticmethod
    def of(s) -> "SheetOptions":
        return SheetOptions(transpose=s.transpose, capo=s.capo, easy=s.easy, reduce=s.reduce)

    def into(self, s):
        return s.copy_with(transpose=self.transpose, capo=self.capo, clear_capo=self.capo is None, easy=self.easy,
                           reduce=self.reduce)

    def __eq__(self, other):
        return isinstance(other, SheetOptions) and (self.transpose, self.capo, self.easy, self.reduce) == \
            (other.transpose, other.capo, other.easy, other.reduce)

    def __repr__(self):
        return f"SheetOptions(transpose={self.transpose}, capo={self.capo}, easy={self.easy}, reduce={self.reduce})"


class SheetResult:
    """The sheet as it is played: the shapes (with their capo) and the key it sounds in."""

    def __init__(self, played, map):  # noqa: A002 - the Dart name
        self.played = played
        # A sounding chord (the recording's timeline) → the shape played.
        self.map = map

    @property
    def capo(self) -> int:
        return self.played.capo

    @property
    def sounding_key(self):
        """The sounding key (the recording's, moved by Transpose)."""
        return self.played.key


def with_capo(s, capo: int):
    """`s` played with the capo at `capo`: the shapes move by `s.capo − capo`, the sound stays."""
    shift = s.capo - capo
    if shift == 0:
        return s
    played_key = s.key.transpose(-capo) if s.key is not None else None
    return core.Song(title=s.title, artist=s.artist, key=s.key, capo=capo, tempo=s.tempo,
                     sections=[x.transpose(shift, key=played_key) for x in s.sections],
                     time_signature=getattr(s, "time_signature", None))


class SoloTab:
    """One solo section as guitar tab for the sheet and the PDF: its time and the tab's lines
    (high e on top; staves separated by an empty line)."""

    def __init__(self, start: float, end: float, lines: list[str]):
        self.start = start
        self.end = end
        self.lines = lines


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def solo_tabs(melody, *, capo: int, transpose: int = 0, easy_tempo: float | None = None, bar_starts=(),
              width: int = 72) -> list[SoloTab]:
    """The melody's solo sections as tab, played the way the sheet is: with its capo and transpose
    (the sound moves with Transpose like the chords), simplified for beginners when Easy is on."""
    if melody is None:
        return []
    out = []
    for section in melody.solo_sections:
        notes = melody.notes_in(section)
        if easy_tempo is not None and easy_tempo > 0:
            notes = core.TabMapper.simplify(notes, tempo_bpm=easy_tempo)
        if not notes:
            continue
        tab = core.TabMapper.map(notes, capo=_clamp(capo, 0, 12), transpose=_clamp(transpose, -24, 24),
                                 drop_out_of_range=True)
        if not tab:
            continue
        lines = core.ChordPro.tab_section(tab, bar_starts=list(bar_starts), max_line_width=_clamp(width, 16, 400)).lines
        if not lines:
            continue
        out.append(SoloTab(section.start, section.end, [l.lyrics for l in lines]))
    return out


class TimelineSpan:
    """A labelled stretch of the timeline: a sheet section (`name`), or detected solo `number` of
    `solos` (its label is made when it is shown, in the language of the moment)."""

    def __init__(self, start: float, end: float, name: str, solo: bool = False, number: int = 0, solos: int = 0,
                 instrument: str | None = None):
        self.start = start
        self.end = end
        self.name = name
        self.solo = solo
        self.number = number
        self.solos = solos
        self.instrument = instrument

    @property
    def label(self) -> str:
        if self.number == 0:
            return self.name
        base = tr("Solo") if self.solos == 1 else trf("Solo {0}", [self.number])
        if not self.instrument:
            return base
        return f"{instrument_display_name(self.instrument)} · {base}"


def instrument_display_name(id: str) -> str:  # noqa: A002 - the Dart name
    """Human-readable translated name of a timeline instrument id."""
    return {
        "all": tr("All"), "guitar": tr("Guitar"), "guitar1": tr("Guitar 1"), "guitar2": tr("Guitar 2"),
        "guitar3": tr("Guitar 3"), "violin": tr("Violin"), "saxophone": tr("Saxophone"), "trumpet": tr("Trumpet"),
        "flute": tr("Flute"), "keys": tr("Keys"), "bass": tr("Bass"), "drums": tr("Drums"),
    }.get(id, tr("Lead"))


def is_guitar_instrument(id: str) -> bool:  # noqa: A002
    """Whether a timeline instrument id is a 6-string guitar voice."""
    return id in ("guitar", "guitar1", "guitar2", "guitar3")


def compute_sheet(base, o: SheetOptions) -> SheetResult:
    # the sheet without the recording's timeline (that one sounds; it is mapped below)
    s = base.copy_with(clear_timeline=True).transpose(o.transpose)
    if o.reduce:
        s = s.map_chords(lambda c: c.reduce())
    played = core.Simplifier.simplify(s).song if o.easy else \
        with_capo(s, _clamp(o.capo if o.capo is not None else base.capo, 0, 12))
    played_key = played.played_key

    def map_chord(c):
        x = c.transpose(o.transpose)
        if o.reduce:
            x = x.reduce()
        return x if played.capo == 0 else x.transpose(-played.capo, key=played_key)

    return SheetResult(played=played, map=map_chord)


def scale_beats(beats: list[float], factor: float) -> list[float]:
    """`beats` read at another tempo: half time keeps every second beat, double time puts a beat
    between each two."""
    if factor == .5:
        return beats[::2]
    if factor == 2:
        out = []
        for i, b in enumerate(beats):
            out.append(b)
            if i + 1 < len(beats):
                out.append((b + beats[i + 1]) / 2)
        return out
    return beats


def _stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M")


def _split_re():
    return re.compile(r"^(.*?)\s+[–—-]\s+(.*)$")


# --- the model --------------------------------------------------------------------------------------

class _CancellableEngine:
    """SongLibrary.reanalyse's blocking engine, refusing every further step once the job is
    cancelled (so a cancelled "Find the chords again" never starts an analysis or writes files)."""

    def __init__(self, sync, job: "ImportJob"):
        self._sync = sync
        self._job = job

    def __getattr__(self, name):
        target = getattr(self._sync, name)
        if not callable(target):
            return target

        def call(*a, **k):
            if self._job.cancelled:
                raise EngineError("cancelled", "Import cancelled")
            out = target(*a, **k)
            # cancelled while the step ran (Cancel right as the analysis returns): its result is
            # never handed on, so reanalyse writes no files after a Cancel
            if self._job.cancelled:
                raise EngineError("cancelled", "Import cancelled")
            return out
        return call


def filter_entries(entries, search=None, sort=None, tag=None, source=None, favourite_only=None, artist=None,
                   style=None, category=None) -> list:
    """``SongLibrary.list``'s search, filters and sort order on entries already read (the same
    rules: search in title, artist, notes and tags; the tag case-blind; artist and style any case,
    category an id; last played first, then never played by date added)."""
    out = core.filter_by_facets(entries, artist=artist, style=style, category=category)
    if source is not None:
        out = [e for e in out if e.source.kind == source]
    if favourite_only is True:
        out = [e for e in out if e.favourite]
    if tag is not None and str(tag).strip():
        want = str(tag).strip().lower()
        out = [e for e in out if any(t.lower() == want for t in e.tags)]
    if search is not None and str(search).strip():
        q = str(search).strip().lower()
        out = [e for e in out if q in e.title.lower() or q in e.artist.lower() or q in e.notes.lower()
               or any(q in t.lower() for t in e.tags)]
    name = _kind_name(sort) if sort is not None else "added_desc"
    if name == "added_desc":
        out.sort(key=lambda e: e.added_at, reverse=True)
    elif name == "added_asc":
        out.sort(key=lambda e: e.added_at)
    elif name == "title_asc":
        out.sort(key=lambda e: e.title.lower())
    elif name == "title_desc":
        out.sort(key=lambda e: e.title.lower(), reverse=True)
    else:
        played = sorted((e for e in out if e.last_played_at is not None), key=lambda e: e.last_played_at,
                        reverse=True)
        never = sorted((e for e in out if e.last_played_at is None), key=lambda e: e.added_at, reverse=True)
        out = played + never
    return out


class ChordsModel(ChangeNotifier):
    # The timeline's zoom: seconds visible (`0` = Live real-time 1 s view, or 2, 4, 8, 16 s).
    TIMELINE_ZOOMS = (0.0, 2.0, 4.0, 8.0, 16.0)
    LIVE_WINDOW_SECONDS = 1.0
    # Current melody classifier version (MELODY_CLASSIFIER_VERSION in engine/analysis/melody).
    CURRENT_MELODY_VERSION = 11
    DEFAULT_STRUM = "D DU UDU"
    #: the tuner's error while a stop is not confirmed and the engine process not confirmed gone
    TUNER_STOP_UNCONFIRMED = "Could not stop the microphone: the engine did not exit. Close Chords to end it."
    # Dart names (ui-sheet reads these spellings too)
    timeline_zooms = TIMELINE_ZOOMS
    live_window_seconds = LIVE_WINDOW_SECONDS
    current_melody_version = CURRENT_MELODY_VERSION
    default_strum = DEFAULT_STRUM

    def __init__(self, services, *, rhythm_library=None):
        super().__init__()
        self.services = services
        s = services.settings.read()
        self._init_rhythm(rhythm_library)
        sort_setting = s.get("library_sort")
        self.sort = _enum("LibrarySort", "title_asc") if sort_setting == "title" else \
            _enum("LibrarySort", "last_played_desc") if sort_setting == "lastPlayed" else _enum("LibrarySort", "added_desc")
        self.show_chords_lane = s.get("timeline_chords") is not False
        self.show_solo_lane = s.get("timeline_solo") is not False
        self.show_notation_lane = s.get("timeline_notation") is not False
        self.show_griffe_lane = s.get("timeline_griffe") is not False
        self.griffe_prefer_open = True
        self.show_bass_lane = s.get("timeline_bass") is not False
        self.show_drums_lane = s.get("timeline_drums") is not False
        self.show_beat_lane = s.get("timeline_beat") is not False
        self.tuner_instrument = core.TunerInstrument.parse(s.get("tuner_instrument"))
        saved_preset = core.preset_by_id(s.get("tuner_preset"), fallback_instrument=self.tuner_instrument)
        self.tuner_preset = saved_preset if saved_preset.instrument == self.tuner_instrument else core.default_preset_for(self.tuner_instrument)
        raw_a4 = s.get("tuner_a4_hz")
        self.tuner_a4_hz = raw_a4 if isinstance(raw_a4, int) and not isinstance(raw_a4, bool) and 430 <= raw_a4 <= 450 else 440
        self.tuner_listening = False
        self.tuner_busy = False
        #: a `tuner_stop` waits for the engine's confirmation (the tuner still shows as on and busy)
        self.tuner_stopping = False
        self.tuner_event = None
        self._tuner_stabilizer = core.TunerStabilizer()
        self.tuner_error: str | None = None
        self.tuner_locked_string: int | None = None
        self.tuner_chromatic = False
        self.tuner_tuned_strings: set[int] = set()
        self.tuner_playing_string: int | None = None
        self.tuner_repeat_tone = False
        self._tuner_tone_handle = None
        self._tuner_tail_handle = None
        self._tuner_mic_tail = False
        self._tuner_tone_seq = 0
        self._tuner_session_seq = 0
        #: a `tuner_start` was sent and no `tuner_stop` since: the microphone may be open in the engine
        #: (also after a start that timed out or failed on our side), so a stop must reach the engine
        self._tuner_mic_maybe_open = False
        #: a `tuner_stop` was not confirmed and the engine process was not confirmed gone: the
        #: microphone may still be open, so the tuner stays on (with `TUNER_STOP_UNCONFIRMED`) and no
        #: new start goes out until a stop is confirmed, the engine closes it, or the process exits
        self._tuner_mic_stuck = False
        self._tuner_stop_task = None
        self._tuner_listeners: list = []
        self.timeline_split = s.get("timeline_split") is True
        self.timeline_sidebar = s.get("timeline_sidebar") is not False
        raw_zoom = s.get("timeline_seconds")
        raw_zoom = float(raw_zoom) if isinstance(raw_zoom, (int, float)) and not isinstance(raw_zoom, bool) else 8.0
        self.timeline_seconds = raw_zoom if raw_zoom in self.TIMELINE_ZOOMS else 8.0
        raw_order = s.get("timeline_lane_order")
        self.lane_order = [x for x in raw_order if isinstance(x, str) and x] if isinstance(raw_order, list) else []
        self.show_sheet_diagrams = s.get("sheet_diagrams") is not False
        self.show_sheet_chords = s.get("sheet_chords") is not False
        self.show_sheet_solo = s.get("sheet_solo") is not False
        self.chord_diagram_mode = s.get("chord_mode") if s.get("chord_mode") in ("piano", "bass") else "guitar"

        # the list
        self.entries: list = []
        self.query = ""
        self.tag: str | None = None
        self.source = None
        self.favourites = False
        self.disk_usage = 0
        self.all_tags: set = set()
        self._youtube_ids: set = set()
        #: every library entry as read at the last scan (newest first): search, sort and the
        #: filter chips work on it in memory; a library change (refresh()) reads it again
        self.all_entries: list = []
        self._scanned = False
        # Library groups (docs/library-groups.md): the drop-down filters ('' = All: an artist's or
        # style's lower-case key, a category id), the grouping, the collapsed cards ("<kind>:<key>"),
        # the categories and the drop-downs' values (both read at the last scan, like all_entries)
        self.filter_artist = s.get("library_filter_artist") or ""
        self.filter_style = s.get("library_filter_style") or ""
        self.filter_category = s.get("library_filter_category") or ""
        self.group_by = core.LibraryGroupBy.parse(s.get("library_group"))
        self.collapsed_groups: list = list(s.get("library_collapsed_groups") or [])
        self.categories: list = []
        self._categories_by_id: dict = {}
        self._categories_index_of = None
        self._category_deletes: set = set()
        self._category_delete_lock: asyncio.Lock | None = None
        self.categories_ok = True
        self.facets: dict = {"artists": [], "styles": [], "categories": []}
        #: the shown songs in their group cards (one group with every song when not grouping)
        self.groups: list = []

        # notices (Dart: a broadcast Stream<Notice>)
        self.notices = EventStream()
        # Something asks the window to open a page (after an import: the sheet).
        self.on_open_page = None
        # ui-shell's hooks for the pages (see docs/requests/ui-shell-to-ui-sheet.md)
        self.on_back = None
        self.on_ask_ai = None
        self.on_setting = None
        # An import or "Find the chords again" finished: `fn(title)` (the window notifies the desktop).
        self.on_import_finished = None

        self._engine = None
        # dispose(): the (pid, start time) of an engine process not confirmed gone, for the bar icon
        self.engine_left_running: tuple[int, str] | None = None
        self._engine_events = None
        self._loaded: str | None = None

        self.job: ImportJob | None = None
        self._stopping = False

        # Ask AI helpers (None until checked), the token hint closed for this run
        self.ai_helpers: list[dict] | None = None
        self.ai_helpers_loading = False
        self._ai_helpers_task = None
        self.token_hint_closed = False
        self._settings_key = None
        self._settings_cache: dict | None = None
        # the engine's instrument detection: "neural" (onnxruntime) or "approximate"; None = not asked
        self.instrument_tagger: str | None = None
        # AI answers belong to the song and question they were asked for (stale ones are dropped)
        self._ai_seq = 0
        self._coach_seq = 0

        # suggested videos
        self.suggested_videos: list = []
        self.suggested_videos_query: str | None = None
        self.suggested_videos_for_id: str | None = None
        self.video_search_error: str | None = None
        self.importing_video_id: str | None = None
        self.searching_videos = False
        self._video_search_seq = 0
        self._video_cache: dict = {}

        # the open song
        self.current_id: str | None = None
        self.current = None
        self.base = None
        self.analysis = None
        self.practice_state = core.PracticeState() if hasattr(core, "PracticeState") else None
        self.options = SheetOptions()
        self.editing = False
        self.preview_chord = None
        self.tips = None
        self.corrections = None

        self.solo_instrument = "all"
        self.selected_instruments: set = set()
        self.notation_instrument: str | None = None
        self.muted_channels: set = set()
        self.mix_busy = False
        self._mix_synced = True
        self._mix_seq = 0

        self._melody_for: str | None = None
        self._melody_task = None
        self._melody_cancelled = False
        self._melody_tried: set = set()

        self.asking_ai = False
        self.asking_coach = False
        self.coach_question: str | None = None
        self.coach_answer = None
        self.coach_error: str | None = None

        self.practice: PracticeController | None = None
        self._loading_id: str | None = None
        self._loading_task = None
        self._disposed = False
        # refresh_from_outside(): the cooling timer (an asyncio handle) and a read asked meanwhile
        self._outside_handle = None
        self._outside_pending = False

        try:
            self.library.empty_trash()
        except Exception:  # noqa: BLE001 - the trash stays until next time
            pass
        self.refresh()

    # --- settings and ui-shell hooks ----------------------------------------------------------------
    @property
    def library(self):
        return self.services.library

    @property
    def settings(self) -> dict:
        """The settings as saved (with defaults), a fresh dict. The file is parsed again only when it
        changed (inode, size or mtime: every save is an atomic rename, so a new inode); the pages ask
        for it many times per refresh (agy M13)."""
        store = self.services.settings
        path = getattr(store, "file", None)
        key = None
        if isinstance(path, str) and path:
            try:
                st = os.stat(path)
                key = (st.st_ino, st.st_size, st.st_mtime_ns)
            except OSError:
                key = ("missing",)
        if key is not None and key == self._settings_key and self._settings_cache is not None:
            return copy.deepcopy(self._settings_cache)
        data = store.read()
        self._settings_key, self._settings_cache = key, copy.deepcopy(data)
        return data

    def set_setting(self, key: str, value) -> bool:
        """Persist a setting and notify listeners (through ChordsApp.set_setting when attached);
        False when it could not be saved (the listeners are told anyway: selectors show the saved
        value again)."""
        self._settings_key = None
        self._settings_cache = None
        if self.on_setting is not None:
            return self.on_setting(key, value) is not False
        try:
            self.services.settings.set(key, value)
            ok = True
        except Exception:  # noqa: BLE001
            self.notice(tr("Could not save the setting."))
            ok = False
        self.notify_listeners()      # also after a failed save: selectors show the saved value again
        return ok

    # --- Ask AI: helpers, automatic on, token hint ----------------------------------------------------
    @property
    def ai_busy(self) -> bool:
        """True while any Ask AI request (song lookup, coach, tips or chord check) is running."""
        return bool(self.asking_ai or self.asking_coach or (self.job is not None and self.job.stage == "ai"))

    @property
    def ai_ready_helpers(self) -> list[dict]:
        """The helpers (agents, llama-server / LM Studio, Ollama) that can answer now, in Automatic's order
        (``ask_ai.automatic_order``)."""
        return [h for h in core.automatic_order(self.ai_helpers or []) if core.helper_ready(h)]

    @property
    def ai_auto(self) -> bool:
        """True while the user never switched Ask AI on or off (it follows what is installed)."""
        v = self.settings.get("ai_enabled")
        return v is not True and v is not False

    @property
    def ai_enabled(self) -> bool:
        """Settings › AI › Ask AI: the user's switch, else on as soon as an agent or model server is ready."""
        return ai_effective(self.settings.get("ai_enabled"), self.ai_ready_helpers)

    @property
    def ai_possible(self) -> bool:
        """On, or automatic while the helpers are still being checked (don't send people away yet)."""
        return self.ai_enabled or (self.ai_auto and self.ai_helpers is None)

    @property
    def ai_helper_choice(self) -> str:
        """The helper chosen in Settings › AI ('' = Automatic)."""
        chosen = (self.settings.get("ai_helper") or "").strip()
        return "" if chosen == "shared" else chosen

    @property
    def ai_helper_unavailable(self) -> str | None:
        """The name of the helper chosen in Settings › AI while it can not answer (Ask AI then fails
        with "… is not available": it never switches to another helper by itself), else None."""
        chosen = self.ai_helper_choice
        if not chosen or self.ai_helpers is None or any(h.get("id") == chosen for h in self.ai_ready_helpers):
            return None
        return next((str(h.get("name") or chosen) for h in self.ai_helpers if h.get("id") == chosen), chosen)

    @property
    def ai_helper_in_use(self) -> dict | None:
        """The helper Ask AI will use: the chosen one while it is ready (None while it is not: no switch
        to another helper); Automatic: ``ask_ai.automatic_helper`` (agents, then llama-server / LM Studio,
        Ollama last), the same pick ``ChordsAi`` makes when the question is sent."""
        ready = self.ai_ready_helpers
        if not ready:
            return None
        chosen = self.ai_helper_choice
        if chosen:
            return next((h for h in ready if h.get("id") == chosen), None)
        return core.automatic_helper(ready)

    @property
    def ai_helper_shown(self) -> str | None:
        """The id of the helper the window shows for Ask AI (its banner and hints), None for none. Every
        Ask passes it on: ChordsAi sends nothing when the helper it finds then is another one."""
        h = self.ai_helper_in_use
        return h.get("id") if h else None

    def ai_error_text(self, e) -> str:
        """``error_text`` for an Ask AI error; when the helpers changed since the window's last check
        (``HelperChanged``: nothing was sent) or the chosen helper stopped (``HelperUnavailable``), the
        window checks again so its banner and hints show the helpers as they are now."""
        if (getattr(e, "changed_helper", None) or getattr(e, "unavailable_helper", None)) and not self._disposed:
            self.refresh_ai_helpers()
        return error_text(e)

    @property
    def show_token_hint(self) -> bool:
        """The token-use hint on the Ask AI page: until closed (this run) or switched off (saved)."""
        return (not self.token_hint_closed and self.settings.get("ai_token_hint") is not False
                and self.ai_helper_in_use is not None)

    def close_token_hint(self, forever: bool = False) -> None:
        self.token_hint_closed = True
        if forever:
            self.set_setting("ai_token_hint", False)   # a failed save is a notice, not a crash
        self.refresh()

    @fire
    async def refresh_ai_helpers(self):
        """Which agents and model servers are installed and ready (checked off the GTK loop). A second
        call while one check runs waits for that one (and gets its answer), never None."""
        running = self._ai_helpers_task
        if running is not None and not running.done():
            return await asyncio.shield(running)
        self.ai_helpers_loading = True
        self.refresh(sizes=False, rescan=False)   # the library did not change: no scan
        task = spawn(asyncio.to_thread(_load_ai_helpers, self.services))
        self._ai_helpers_task = task
        try:
            helpers = await asyncio.shield(task)
        finally:
            if self._ai_helpers_task is task:
                self.ai_helpers_loading = False
        if self._disposed:
            return helpers
        self.ai_helpers = helpers
        self.refresh(sizes=False, rescan=False)
        return helpers

    @fire
    async def check_tagger(self):
        """Which instrument detection the engine runs (its hello reply's `tagger`); an engine that
        doesn't say, or can't start, counts as "approximate"."""
        if self.instrument_tagger is not None:
            return self.instrument_tagger
        raw = {}
        try:
            fn = getattr(self.engine, "hello_raw", None)
            if fn is not None:
                raw = await fn()
        except Exception as e:  # noqa: BLE001
            print(f"chords: engine hello: {e!r}", file=sys.stderr)
        v = raw.get("tagger") if isinstance(raw, dict) else None
        if self._disposed:
            return None
        self.instrument_tagger = v if v in ("neural", "approximate") else "approximate"
        self.notify_listeners()
        return self.instrument_tagger

    def toast(self, text: str) -> None:
        self.notice(text)

    @property
    def naming(self):
        """Settings › Note names, for parsing pasted sheets and spelling chords."""
        return naming_of(self.settings.get("note_names"))

    @property
    def max_import_minutes(self) -> int:
        """Settings › Maximum import length (minutes, default 30)."""
        v = self.settings.get("max_import_minutes")
        if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 120:
            return v
        return core.DEFAULT_MAX_IMPORT_MINUTES

    @property
    def note_capture(self) -> str:
        """Settings › Note capture level (`standard`, `high`, `max`, default `max`)."""
        v = self.settings.get("note_capture")
        return v if isinstance(v, str) and v in core.NOTE_CAPTURE_LEVELS else "max"

    @property
    def max_import_seconds(self) -> int:
        return self.max_import_minutes * 60

    # --- the list -------------------------------------------------------------------------------------
    def refresh(self, sizes: bool = True, rescan: bool = True) -> None:
        """The Library list. ``rescan`` reads the library folder again (after a change); without
        it (typing a search, a filter chip, the sort) the list read last is filtered in memory:
        no disk scan on the GTK loop per keystroke."""
        try:
            if rescan or not self._scanned:
                everything = self.library.list()
                self.all_entries = everything
                self._scanned = True
                self.all_tags = {t for e in everything for t in e.tags}
                self._youtube_ids = {y for y in (self._youtube_id_of(e) for e in everything) if y}
                self.categories, self.categories_ok = self.library.read_categories()
                self.facets = core.library_facets(everything, self.categories)
                self._drop_gone_filters()
            everything = self.all_entries
            # a tag nobody has any more stops filtering first
            if self.tag is not None and self.tag not in self.all_tags:
                self.tag = None
            importing = self.job.entry_id if self.job else None
            listed = filter_entries(everything, search=self.query, sort=self.sort, tag=self.tag,
                                    source=self.source, favourite_only=self.favourites, artist=self.filter_artist,
                                    style=self.filter_style, category=self.filter_category)
            self.entries = [e for e in listed if e.id != importing]
            self.groups = core.group_entries(self.entries, self.group_by, categories=self.categories,
                                             sort_name=lambda g: style_label(g.name) if g.by.value == "style" else g.name)
            if sizes or self.disk_usage == 0:
                self.disk_usage = self.library.total_size_bytes()
        except Exception as e:  # noqa: BLE001
            print(f"chords: library list failed: {e!r}", file=sys.stderr)
            self.entries = []
        self.notify_listeners()

    #: how long after a read from outside (refresh_from_outside) the next one waits, in seconds
    OUTSIDE_REFRESH_GAP = 1.0

    def refresh_from_outside(self) -> None:
        """The window came back (the focus returned, or it is shown again): songs and categories
        changed meanwhile from outside (``chords-core``, Maprisma Chords on the same library) are
        read again. At most once per OUTSIDE_REFRESH_GAP (a focus that comes and goes reads once
        more at the end) and never while an import or a category delete holds the library (both
        read it when they end). The read is the list's own scan on the GTK loop, without the
        disk-usage walk."""
        if self._disposed:
            return
        if self._outside_handle is not None:
            self._outside_pending = True
            return
        self._outside_pending = False
        if not self.busy and not self.deleting_categories:
            self.refresh(sizes=False)
        try:
            self._outside_handle = _loop().call_later(self.OUTSIDE_REFRESH_GAP, self._outside_cooled)
        except RuntimeError:        # no event loop (a closed one): no throttle needed
            self._outside_handle = None

    def _outside_cooled(self) -> None:
        self._outside_handle = None
        if self._outside_pending and not self._disposed:
            self.refresh_from_outside()

    def _gone(self, id_: str) -> None:
        """The song `id_` was deleted from outside: closed when it is the open one, and the list
        read again (its row goes)."""
        if self.current_id == id_:
            self.close_song()
        self.refresh(sizes=False)

    def _missing(self, id_: str) -> bool:
        """`id_` is not in the library on disk (any more); the list is read again then."""
        try:
            gone = self.library.get(id_) is None
        except Exception:  # noqa: BLE001 - an id the library refuses is not there either
            gone = True
        if gone:
            self._gone(id_)
        return gone

    @staticmethod
    def _youtube_id_of(e):
        try:
            return e.source.youtube_id
        except Exception:  # noqa: BLE001
            return None

    def in_library(self, url: str) -> bool:
        """A YouTube video already imported (from the list read at the last refresh, no disk scan)."""
        vid = core.extract_youtube_video_id(url) if url else None
        return vid is not None and vid in self._youtube_ids

    def set_query(self, q: str) -> None:
        if q == self.query and self._scanned:
            return
        self.query = q
        self.refresh(sizes=False, rescan=False)   # typing in the search: the list in memory

    def set_sort(self, s) -> None:
        self.sort = s
        name = _kind_name(s)
        try:
            self.services.settings.set("library_sort", "title" if name in ("title_asc", "title_desc")
                                       else "lastPlayed" if name == "last_played_desc" else "added")
        except Exception:  # noqa: BLE001 - shown sorted anyway
            pass
        self.refresh(sizes=False, rescan=False)

    def set_filter(self, tag=None, source=None, favourites=None, clear_tag=False, clear_source=False) -> None:
        if clear_tag:
            self.tag = None
        if clear_source:
            self.source = None
        self.tag = tag if tag is not None else self.tag
        self.source = source if source is not None else self.source
        self.favourites = favourites if favourites is not None else self.favourites
        self.refresh(sizes=False, rescan=False)

    # --- Library groups: filters, grouping, collapsed cards, styles, categories ------------------------
    @property
    def filtering(self) -> bool:
        """A search, a chip or a drop-down narrows the list."""
        return bool(self.query) or self.tag is not None or self.source is not None or self.favourites or \
            bool(self.filter_artist or self.filter_style or self.filter_category)

    def _drop_gone_filters(self) -> None:
        """A drop-down filter whose value no longer exists in the library is cleared (and saved)."""
        present = {
            "library_filter_artist": ("filter_artist", {f.key for f in self.facets["artists"]}),
            "library_filter_style": ("filter_style", {f.key for f in self.facets["styles"]}),
            "library_filter_category": ("filter_category", {f.key for f in self.facets["categories"]}),
        }
        for key, (attr, values) in present.items():
            value = getattr(self, attr)
            if value and value not in values:
                setattr(self, attr, "")
                self._save_setting(key, "")

    def _save_setting(self, key: str, value) -> None:
        try:
            self.services.settings.set(key, value)
        except Exception:  # noqa: BLE001 - shown anyway, saved next time
            pass

    def set_library_filter(self, artist=None, style=None, category=None) -> None:
        """The Artist / Style / Category drop-downs ('' = All): remembered in the settings."""
        for key, attr, value in (("library_filter_artist", "filter_artist", artist),
                                 ("library_filter_style", "filter_style", style),
                                 ("library_filter_category", "filter_category", category)):
            if value is None:
                continue
            value = str(value)
            if attr == "filter_artist":
                value = core.artist_key(value)
            elif attr == "filter_style":
                value = core.style_key(value)
            if value != getattr(self, attr):
                setattr(self, attr, value)
                self._save_setting(key, value)
        self.refresh(sizes=False, rescan=False)

    def clear_library_filters(self) -> None:
        self.set_library_filter(artist="", style="", category="")

    def set_group_by(self, by) -> None:
        """Group by None / Artist / Style / Category (setting ``library_group``)."""
        g = by if isinstance(by, core.LibraryGroupBy) else core.LibraryGroupBy.parse(by)
        if g != self.group_by:
            self.group_by = g
            self._save_setting("library_group", g.value)
        self.refresh(sizes=False, rescan=False)

    def is_group_collapsed(self, group) -> bool:
        return group.collapse_key in self.collapsed_groups

    def set_group_collapsed(self, group, collapsed: bool) -> None:
        """A group card folded or opened: remembered per kind and name (the newest 500)."""
        key = group if isinstance(group, str) else group.collapse_key
        keys = [k for k in self.collapsed_groups if k != key]
        if collapsed:
            keys.append(key)
        keys = keys[-MAX_COLLAPSED_GROUPS:]
        if keys != self.collapsed_groups:
            self.collapsed_groups = keys
            # a very long or unprintable artist or style is folded for this session only: the saved list
            # passes the setting's own check, so one such key never stops the others from being saved
            self._save_setting("library_collapsed_groups", [k for k in keys if valid_collapsed_group_key(k)])
        self.notify_listeners()

    def category_by_id(self, cid: str):
        """A category by id, from a dict built once per category list (every song row asks)."""
        cats = self.categories
        if self._categories_index_of is not cats:
            self._categories_by_id = {c.id: c for c in cats}
            self._categories_index_of = cats
        return self._categories_by_id.get(cid)

    def category_song_counts(self) -> dict:
        """Songs per category id, from the facets counted at the last scan (one map for a whole list)."""
        return {f.key: f.count for f in (self.facets or {}).get("categories", ())}

    def set_style(self, id: str, style: str | None) -> None:  # noqa: A002
        """Style… of a song: a built-in key, an own text, or None."""
        try:
            self.library.set_style(id, style)
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        if self.current_id == id:
            self._reload_current()
        self.refresh(sizes=False)

    def set_categories(self, id: str, ids) -> None:  # noqa: A002
        """Categories… of a song (ids of existing categories)."""
        try:
            self.library.set_categories(id, list(ids))
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        if self.current_id == id:
            self._reload_current()
        self.refresh(sizes=False)

    def add_category(self, name: str, color: str | None = None):
        """A new category (None when refused: the notice says why)."""
        try:
            c = self.library.add_category(name, color=color)
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
            c = None
        self.refresh(sizes=False)
        return c

    def rename_category(self, cid: str, name: str) -> bool:
        try:
            self.library.rename_category(cid, name)
            ok = True
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
            ok = False
        self.refresh(sizes=False)
        return ok

    def set_category_color(self, cid: str, color: str | None) -> None:
        try:
            self.library.set_category_color(cid, color)
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        self.refresh(sizes=False)

    def move_category(self, cid: str, delta: int) -> None:
        try:
            self.library.move_category(cid, delta)
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        self.refresh(sizes=False)

    def category_song_count(self, cid: str) -> int:
        """Songs in a category (from the list read at the last scan)."""
        return sum(1 for e in self.all_entries if cid in e.categories)

    @property
    def deleting_categories(self) -> bool:
        return bool(self._category_deletes)

    @fire
    async def delete_category(self, cid: str) -> int:
        """Deletes a category and takes it off every song; returns how many songs lost it. One
        ``entry.json`` write (with fsync) per song: on a worker thread, so the window never stops.
        The same category asked twice runs once; deletes of different categories run one after
        the other. Nothing touches the window after it was closed."""
        if cid in self._category_deletes:
            return 0
        self._category_deletes.add(cid)
        try:
            if self._category_delete_lock is None:
                self._category_delete_lock = asyncio.Lock()
            async with self._category_delete_lock:
                if self._disposed:
                    return 0
                try:
                    n = await asyncio.to_thread(self.library.delete_category, cid)
                except Exception as e:  # noqa: BLE001
                    self.notice(error_text(e))
                    n = 0
        finally:
            self._category_deletes.discard(cid)
        if self._disposed:
            return n
        self.set_group_collapsed(f"category:{cid}", False)
        if self.current_id is not None:
            self._reload_current()
        self.refresh(sizes=False)
        return n

    def _style_from_genre(self, entry, genre) -> None:
        """An imported file's genre tag becomes the song's style (never over one already set)."""
        style = core.style_from_genre(genre)
        if style is None or entry.style is not None:
            return
        try:
            self.library.set_style(entry.id, style)
        except Exception:  # noqa: BLE001 - the user can set it with Style…
            pass

    # --- notices ----------------------------------------------------------------------------------------
    def notice(self, text: str, action: str | None = None, on_action=None) -> None:
        if not self._disposed:
            self.notices.add(Notice(text, action=action, on_action=on_action))

    # --- the engine ---------------------------------------------------------------------------------------
    @property
    def engine(self):
        e = self._engine
        if e is not None:
            return e
        made = self.services.engine_factory()
        self._engine = made
        self._engine_events = made.events.listen(self._engine_event)
        return made

    def engine_process(self) -> tuple[int, str] | None:
        """The engine process that runs now as (pid, start time), else None (`EngineClient.process_identity`)."""
        identity = getattr(self._engine, "process_identity", None)
        if not callable(identity):
            return None
        try:
            found = identity()
        except Exception:  # noqa: BLE001
            return None
        return found if isinstance(found, tuple) else None

    def _live_engine(self):
        """The engine when its process runs, else None. Stops, cancels and pauses use this: the
        ``engine`` property would start a new engine process just to stop something in it."""
        e = self._engine
        if e is None:
            return None
        running = getattr(e, "is_running", None)
        if running is None:            # a stand-in without the attribute (tests) counts as running
            return e
        return e if (running() if callable(running) else running) else None

    def _engine_event(self, e) -> None:
        kind = type(e).__name__
        if kind == "ProgressEvent":
            j = self.job
            if j is not None and not j.cancelled and not j.listening:
                j.stage = _kind_name(e.stage)
                j.fraction = e.fraction
                self.notify_listeners()
        elif kind == "PositionEvent":
            # only for the song the engine holds (a report of the song before may still arrive)
            if self._loaded == self.current_id and self.practice is not None:
                self.practice.engine_position(e.t, e.playing)
        elif kind == "CaptureEvent":
            j = self.job
            if j is not None and j.listening and not j.cancelled:
                j.seconds, j.level, j.silent = e.seconds, e.level, e.silent
                self.notify_listeners()
        elif kind == "CaptureStoppedEvent":
            if self.job is not None and self.job.listening:
                self.stop_listening()
        elif kind == "TunerEvent":
            if self.tuner_listening and not self.tuner_stopping:
                self.tuner_event = e
                if self.tuner_suppress_mic:
                    self._tuner_stabilizer.reset()
                else:
                    self._tuner_stabilizer.update(
                        hz=e.hz if e.voiced else None,
                        rms=e.rms,
                        clarity=e.clarity,
                        preset=self.tuner_preset,
                        a4_hz=float(self.tuner_a4_hz),
                        chromatic=self.tuner_chromatic,
                        locked_index=self.tuner_locked_string,
                    )
                self._notify_tuner()
        elif kind == "TunerStoppedEvent":
            self._tuner_mic_maybe_open = False      # the engine closed the microphone itself
            self._tuner_mic_confirmed_closed()
            if self.tuner_listening:
                self.tuner_listening = False
                self.tuner_event = None
                self._tuner_stabilizer.reset()
                self.tuner_error = tr("Microphone stopped responding.")
                self._notify_tuner()
        elif kind == "RhythmTickEvent":
            self._on_rhythm_tick(e)
        elif kind == "RhythmStoppedEvent":
            self._on_rhythm_stopped(e)
        elif kind == "PlaybackErrorEvent":
            # the sound output failed while playing (device unplugged, PipeWire restarted)
            text = tr("Playback stopped: the sound output failed or was disconnected.")
            p = self.practice
            if p is not None and self._loaded == self.current_id:
                p.error = text
                if p.playing:
                    p.playing = False
                p.notify_listeners()
            self.notice(text)
        elif kind == "EngineExitedEvent":
            # nothing to tell the engine: it is gone (a request would start a new one); sent only by
            # `EngineClient._on_exit` once the process was reaped, never synthesized here
            self._loaded = None
            self._tuner_mic_maybe_open = False
            self._tuner_mic_confirmed_closed()
            if self.practice is not None:
                self.practice.engine_position(self.practice.position.value, False)
            if self.tuner_listening or self.tuner_playing_string is not None:
                self.tuner_listening = False
                self.tuner_event = None
                self._tuner_stabilizer.reset()
                self.tuner_playing_string = None
                if self._tuner_tone_handle is not None:
                    self._tuner_tone_handle.cancel()
                    self._tuner_tone_handle = None
                self.notify_listeners()
            if self.rhythm_playing or self.rhythm_busy:
                self._rhythm_seq += 1
                self.rhythm_playing = False
                self.rhythm_busy = False
                self._set_rhythm_tick(None)
                self.notify_listeners()
            j = self.job
            if j is not None and j.listening and not j.cancelled:
                j.cancelled = True
                self._discard(j.entry_id)
                self._end_job()
                self.notice(tr("The audio engine stopped."))

    # --- imports -----------------------------------------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.job is not None

    def _start_job(self, j: ImportJob) -> bool:
        if self.job is not None:
            self.notice(tr("An import is running; wait for it or cancel it."))
            return False
        self.job = j
        self.notify_listeners()
        return True

    def _end_job(self) -> None:
        self.job = None
        self.refresh()

    def _discard(self, id: str | None) -> None:  # noqa: A002
        """An entry that was being imported, gone for good (not into the trash)."""
        if id is None:
            return
        try:
            self.library.delete(id)
            self.library.purge_from_trash(id)
        except Exception:  # noqa: BLE001 - nothing there
            pass

    @fire
    async def cancel_import(self):
        j = self.job
        if j is None or j.cancelled:
            return
        j.cancelled = True
        j.cancel_event.set()
        if j.stage == "ai":
            self.services.ai.cancel()
        else:
            eng = self._live_engine()       # an engine that is gone has nothing left to cancel
            try:
                if eng is not None:
                    await (eng.capture_cancel() if j.listening else eng.cancel())
            except Exception:  # noqa: BLE001 - the import ends anyway
                pass
        # Wait (bounded) for the import itself to unwind: the engine has then answered "cancelled",
        # its job slot is free for the next import, and an entry made meanwhile is known.
        for waiting in ((j.worker, j.task) if j.stage != "ai" else ()):
            if waiting is None or waiting is asyncio.current_task() or waiting.done():
                continue
            try:
                await asyncio.wait_for(asyncio.shield(waiting), CANCEL_WAIT_SECONDS)
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - failed or still running: over anyway
                pass
            if self._disposed:
                return
        if self.job is not j:
            return
        self._discard(j.entry_id)
        self._end_job()
        self.notice(tr("Import cancelled."))

    @fire
    async def import_file(self, path: str, keep_audio: bool | None = None):
        """A dropped or chosen file: audio is imported, a chord sheet opened as text."""
        if not isinstance(path, str) or not path or "\x00" in path:
            self.notice(tr("That file can’t be opened from here."))
            return
        base = os.path.basename(path)
        stem, ext = os.path.splitext(base)
        ext = ext.lower()
        if ext in sheet_extensions:
            try:
                data = core.read_regular_bytes(path, MAX_SHEET_FILE, follow=True)
                if data is None:
                    raise OSError("unreadable")
                text = data.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                self.notice(trf("{0} can’t be read.", [base]))
                return
            await self.import_text(text, title=stem)
            return
        if ext not in audio_extensions:
            self.notice(trf("{0} is no audio file or chord sheet.", [base]))
            return
        if not os.path.isfile(path):
            self.notice(trf("{0} can’t be read.", [base]))
            return
        j = ImportJob(base)
        if not self._start_job(j):
            return
        j.attach()
        try:
            await self._stop_melody()
            if j.cancelled:
                return
            keep = keep_audio if keep_audio is not None else self.settings.get("keep_audio") is not False
            # copying (and fsyncing) a big audio file must not stop the window: on a worker thread
            entry = await asyncio.to_thread(
                self.library.add, title=stem, source=core.SongSource(kind=_enum("SourceKind", "file"), original_path=path),
                audio_source_path=path if keep else None, keep_audio=keep, **self._add_limits(j))
            j.entry_id = entry.id
            if j.cancelled:
                return
            audio = self.library.audio_file_path(entry.id) or path
            loaded = await self.engine.load_file(audio, dest_dir=self.library.entry_dir(entry.id),
                                                 max_seconds=self.max_import_seconds)
            if j.cancelled:
                return
            self._loaded = entry.id
            if entry.has_audio:
                entry = self.library.attach_audio_file(entry.id, entry.audio_file, duration_seconds=loaded.duration)
            self._style_from_genre(entry, getattr(loaded, "genre", None))
            await self._analyse(j, entry)
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            if not self._failed(j, e):
                self.notice(error_text(e))

    def _adopt(self, entry, loaded):
        """Audio the engine wrote into the entry's folder, recorded in entry.json."""
        folder = self.library.entry_dir(entry.id)
        if not loaded.audio_path or os.path.dirname(loaded.audio_path) != folder or not os.path.exists(loaded.audio_path):
            return entry
        try:
            return self.library.attach_audio_file(entry.id, os.path.basename(loaded.audio_path),
                                                  duration_seconds=loaded.duration)
        except Exception:  # noqa: BLE001 - LibraryError
            return entry

    @fire
    async def import_url(self, url: str, fallback_title: str | None = None, fallback_artist: str | None = None):
        """A YouTube link: one already in the library opens; else it is downloaded and analysed."""
        normalized = core.normalize_youtube_url(url)
        if normalized is None:
            self.notice(tr("Could not import this YouTube link: it has no valid video ID. Copy the link of a single video."))
            return
        existing = self.library.find_by_youtube_url(normalized)
        if existing is not None:
            await self.open(existing.id)
            self.notice(tr("This video is already in your library."))
            self._open_page("sheet")
            return
        j = ImportJob(normalized, stage="download")
        if not self._start_job(j):
            return
        j.attach()
        try:
            await self._stop_melody()
            if j.cancelled:
                return
            clean_artist = (fallback_artist or "").strip()
            initial_title = fallback_title.strip() if (fallback_title or "").strip() else tr("YouTube song")
            entry = self.library.add(title=initial_title, artist=clean_artist,
                                     source=core.SongSource(kind=_enum("SourceKind", "youtube"), url=normalized))
            j.entry_id = entry.id
            loaded = await self.engine.load_url(normalized, dest_dir=self.library.entry_dir(entry.id),
                                                max_seconds=self.max_import_seconds)
            if j.cancelled:
                return
            self._loaded = entry.id
            title = loaded.title
            if title is not None and title.strip():
                entry = self.library.rename(entry.id, title=title.strip(), artist=clean_artist or None)
            entry = self._adopt(entry, loaded)
            await self._analyse(j, entry)
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            if self._failed(j, e):
                return
            if isinstance(e, EngineError) and e.code == "youtube_unavailable":
                # play it in the browser and record what the desktop plays
                text = error_text(e) if not e.message else f"{error_text(e)} {e.message}"
                self.notice(text, action=tr("Listen instead"), on_action=lambda: self.listen_instead(normalized))
            else:
                self.notice(error_text(e))

    async def _open_uri(self, url: str) -> bool:
        try:
            return bool(await call_maybe_async(self.services.open_uri, url))
        except Exception:  # noqa: BLE001
            return False

    @fire
    async def listen_instead(self, url: str):
        """The YouTube link opens in the browser (desktop portal) and Listen starts."""
        if self.busy:
            self.notice(tr("An import is running; wait for it or cancel it."))
            return
        if not await self._open_uri(url):
            self.notice(tr("The browser could not be opened. Start the song yourself."))
        await self.start_listening(url=url)

    @fire
    async def start_listening(self, url: str | None = None):
        """Listen: the desktop's sound is recorded until Stop (or silence after the song)."""
        # a video already in the library (downloaded or recorded) opens instead
        existing = None if url is None else self.library.find_by_youtube_url(url)
        if existing is not None:
            await self.open(existing.id)
            self.notice(tr("This video is already in your library."))
            self._open_page("sheet")
            return
        j = ImportJob(url or tr("Desktop sound"), stage="capture")
        j.url = url
        if not self._start_job(j):
            return
        j.attach()
        try:
            entry = self.library.add(title=tr("YouTube song") if url is not None else trf("Recorded {0}", [_stamp(datetime.now())]),
                                     source=core.SongSource(kind=_enum("SourceKind", "capture"), url=url))
            j.entry_id = entry.id
            p = self.practice
            was_playing = p.playing if p is not None else False
            if p is not None:
                await p.pause()
            # cancelled, or the engine gone, while the practice paused: nothing to start
            if j.cancelled:
                return
            if was_playing and p is not None and p.error is not None:
                # the pause failed (the engine died; that was already said): don't record on it
                j.cancelled = True
                self._discard(j.entry_id)
                self._end_job()
                return
            await self.engine.capture_start(dest_dir=self.library.entry_dir(entry.id),
                                            max_seconds=min(self.max_import_seconds, core.MAX_CAPTURE_SECONDS),
                                            stop_on_silence=True)
            if j.cancelled:
                # Cancel came while the recording was starting: make sure it stops
                eng = self._live_engine()       # an engine that ended has no recording to cancel
                try:
                    if eng is not None:
                        await eng.capture_cancel()
                except Exception:  # noqa: BLE001
                    pass
                return
            j.started = True
            self.notify_listeners()
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            self._discard(j.entry_id)
            self._end_job()
            self.notice(error_text(e))

    @fire
    async def stop_listening(self):
        """Stop: the recording is saved and analysed like any import."""
        j = self.job
        # Stop before the recording has started does nothing (the button waits for it too)
        if j is None or not j.listening or not j.started or self._stopping or j.entry_id is None:
            return
        self._stopping = True
        j.stage = "decode"
        j.fraction = None
        j.attach()
        self.notify_listeners()
        id_ = j.entry_id
        try:
            await self._stop_melody()
            if j.cancelled:
                return
            eng = self._live_engine()
            if eng is None:
                # the engine ended while recording: the recording is gone with it (never start a
                # new engine just to ask it for a recording it never had)
                raise EngineError("process_exited", "The audio engine stopped during the recording.")
            loaded = await eng.capture_stop()
            if j.cancelled:
                return
            self._loaded = id_
            now = self.library.get(id_)
            if now is None:
                raise core.LibraryError("gone", tr("The recording’s library entry is gone."))
            await self._analyse(j, self._adopt(now, loaded))
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            if not self._failed(j, e):
                self.notice(error_text(e))
        finally:
            self._stopping = False

    async def _analyse(self, j: ImportJob, entry) -> None:
        j.stage = "analyse"
        j.analysing = True
        j.fraction = None
        self.notify_listeners()
        a = await self.engine.analyse(capture=self.note_capture)
        if j.cancelled:
            return
        self.library.write_analysis(entry.id, a)
        now = self.library.get(entry.id) or entry
        self.library.write_song(entry.id, self._from_analysis(a, now))
        self._end_job()
        self._finished(now.title)
        await self.open(entry.id)
        self._open_page("sheet")

    def _add_limits(self, j: ImportJob) -> dict:
        """SongLibrary.add's copy limit (Settings › Maximum import length: a 60-minute WAV is bigger
        than the default cap) and Cancel (stops the copy on its worker thread)."""
        return {"max_import_minutes": self.max_import_minutes, "cancel": j.cancel_event}

    def _finished(self, title: str) -> None:
        """An import (or Find the chords again) is done: the window tells the desktop when it is hidden."""
        if self.on_import_finished is not None and not self._disposed:
            try:
                self.on_import_finished(title)
            except Exception as e:  # noqa: BLE001
                print(f"chords: import-finished hook failed: {e!r}", file=sys.stderr)

    def _can_find_again(self, id_: str | None) -> bool:
        """The entry has audio to analyse again (kept audio, its YouTube link or the original file)."""
        e = None if id_ is None else self.library.get(id_)
        if e is None:
            return False
        kind = _kind_name(e.source.kind)
        return self.library.audio_file_path(id_) is not None or (kind == "youtube" and bool(e.source.url)) or (
            kind == "file" and bool(e.source.original_path) and os.path.isfile(e.source.original_path))

    def _failed(self, j: ImportJob, e) -> bool:
        """An import failed. Once its audio is in the library (the analysis failed or timed out) the
        entry stays, without chords, with "Find the chords again"; before that it is removed. True
        when the entry was kept (the notice is out)."""
        id_ = j.entry_id
        keep = j.analysing and self._can_find_again(id_)
        if not keep:
            self._discard(id_)
            self._end_job()
            if getattr(e, "code", None) == "too_long":
                # a way out: the limit is a setting
                self.notice(error_text(e), action=tr("Open Settings"), on_action=lambda: self._open_page("settings"))
                return True
            return False
        self._end_job()
        text = f"{error_text(e)} {tr('The song stays in your library without chords.')}"
        self.notice(text, action=tr("Find the chords again"), on_action=lambda: self.reanalyse(id_))
        return True

    @staticmethod
    def _from_analysis(a, e):
        return core.Simplifier.from_timeline(a.chords, a.beats, downbeats=a.downbeats, title=e.title, artist=e.artist,
                                             key=a.key.key if a.key is not None else e.key,
                                             tempo=a.tempo_bpm if a.tempo_bpm > 0 else None)

    def sheet_edited(self, id: str) -> bool:  # noqa: A002
        """The song's sheet is not the one the detection made (edited by hand, AI corrections applied
        later, words added): Find the chords again would replace it, so the window asks first."""
        try:
            saved = self.library.read_song(id)
            a = self.library.read_analysis(id)
        except Exception:  # noqa: BLE001
            return False
        if saved is None or a is None or not a.chords:
            return False
        if song_has_lyrics(saved):
            return False          # a sheet with words is kept anyway
        return not self._untouched(saved, a)

    def _engine_seconds(self, entry=None) -> int:
        """The length limit for loading a song already in the library: the import limit, or the song's
        own length when it is longer (it was imported under a higher limit), at most 2 hours."""
        limit = self.max_import_seconds
        d = getattr(entry, "duration_seconds", None) if entry is not None else None
        if isinstance(d, (int, float)) and not isinstance(d, bool) and d == d and d > 0:
            limit = max(limit, int(-(-d // 1)) + 1)
        return min(limit, MAX_ENGINE_SECONDS)

    @fire
    async def reanalyse(self, id: str, keep_sheet: bool | None = None):  # noqa: A002
        """Again from the kept audio (or the YouTube link); a sheet with words keeps them, and
        `keep_sheet=True` keeps an edited one (only the timing, key and solo are found again)."""
        entry = self.library.get(id)
        if entry is None:
            # deleted from outside meanwhile: the row goes
            self._gone(id)
            return
        j = ImportJob(entry.title)
        if not self._start_job(j):
            return
        j.attach()
        try:
            await self._stop_melody()
            if j.cancelled:
                return
            self._melody_tried.discard(id)
            old = self.library.read_song(id)
            update = old is None or not song_has_lyrics(old)
            if keep_sheet is not None:
                update = update and not keep_sheet
            kwargs = dict(update_sheet=update, max_seconds=self._engine_seconds(entry), capture=self.note_capture)
            if inspect.iscoroutinefunction(self.library.reanalyse):
                await self.library.reanalyse(id, self.engine, **kwargs)
            else:
                sync = _CancellableEngine(core.SyncEngine(self.engine, asyncio.get_running_loop()), j)
                loop = asyncio.get_running_loop()
                j.worker = loop.run_in_executor(None, functools.partial(self.library.reanalyse, id, sync, **kwargs))
                await j.worker
            if j.cancelled:
                return
            self._loaded = id
            self._end_job()
            self.refresh()
            if self.current_id == id:
                await self.open(id)
            self.notice(tr("Song reanalysed."))
            self._finished(entry.title)
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            self._end_job()
            no_audio = getattr(e, "code", None) == "no_audio" and type(e).__name__ == "LibraryError"
            self.notice(tr("There is no audio kept for this song.") if no_audio else error_text(e))

    @fire
    async def import_text(self, text: str, title: str = "") -> bool:
        """Pasted text: a chord sheet becomes a library entry and opens in the editor. Chord names are
        read in Settings › Note names (German: B = B flat, H = B)."""
        if len(text) > 1024 * 1024:
            self.notice(tr("That text is too long for a chord sheet."))
            return False
        song = core.parse_sheet(text, naming=self.naming)
        if not song.distinct_chords:
            self.notice(tr("That text has no chords in it."))
            return False
        name = song.title if song.title else (title if title else tr("Pasted song"))
        entry = self.library.add(title=name, artist=song.artist, source=core.SongSource(kind=_enum("SourceKind", "paste")),
                                 song=song.copy_with(title=name))
        self.refresh()
        await self.open(entry.id)
        # through set_editing, so an open Sheet page starts its editor for this song
        self.set_editing(True)
        self._open_page("sheet")
        return True

    @staticmethod
    def split_request(request: str) -> tuple[str, str]:
        """"Title – Artist" (or "Title - Artist") in two."""
        m = _split_re().match(request.strip())
        return (request.strip(), "") if m is None else (m.group(1).strip(), m.group(2).strip())

    def _ai_off(self) -> bool:
        if self.ai_enabled:
            return False
        self.notice(tr("Ask AI is off. Turn it on in Settings › AI."))
        return True

    async def _ai_off_after_check(self) -> bool:
        """``_ai_off()``, but while Ask AI is automatic and the helpers are still being checked
        (right after the start), it waits for that check first (bounded, never cancelling it):
        a click then is no false "Ask AI is off"."""
        if not self.ai_enabled and self.ai_possible:
            try:
                fut = asyncio.ensure_future(self.refresh_ai_helpers())
                await asyncio.wait({fut}, timeout=AI_CHECK_WAIT_SECONDS)
            except Exception:  # noqa: BLE001 - the check failed: the helpers say "off" below
                pass
        if self._disposed:
            return True
        return self._ai_off()

    def ask_ai_for_song(self, request: str, *, shown_helper=_USE_MODEL_SHOWN):
        """Ask AI for a song: chords and structure only (no lyrics), as a library entry. Only the chosen
        AI helper gets the title and artist: YouTube is searched only when the user presses Search
        YouTube on the Sheet (the window names the helper as the only destination of the request).
        ``shown_helper`` is bound synchronously before dispatch so a discovery result arriving between
        click/dispatch and coroutine start can never switch helpers without fresh confirmation."""
        shown = self.ai_helper_shown if shown_helper is _USE_MODEL_SHOWN else shown_helper
        return spawn(self._ask_ai_for_song(request, shown))

    async def _ask_ai_for_song(self, request: str, shown: str | None):
        words = request.strip()
        if not words or await self._ai_off_after_check():
            return
        j = ImportJob(words, stage="ai")
        if not self._start_job(j):
            return
        title, artist = self.split_request(words)
        try:
            result = await call_maybe_async(self.services.ai.lookup_song, title=title, artist=artist,
                                            shown_helper=shown)
            if j.cancelled:
                return
            song = result.to_song(title=title, artist=artist)
            entry = self.library.add(title=title, artist=artist, source=core.SongSource(kind=_enum("SourceKind", "ai")),
                                     song=song, style=getattr(result, "style", None))
            self._end_job()
            await self.open(entry.id)
            self._open_page("sheet")
        except Exception as e:  # noqa: BLE001
            if j.cancelled:
                return
            self._end_job()
            self.notice(self.ai_error_text(e))

    def _open_page(self, page: str) -> None:
        if self.on_open_page is not None:
            self.on_open_page(page)

    # --- suggested videos / streams ---------------------------------------------------------------
    def _reset_video_search(self) -> None:
        self._video_search_seq += 1
        self.suggested_videos = []
        self.suggested_videos_query = None
        self.suggested_videos_for_id = None
        self.video_search_error = None
        self.searching_videos = False

    @fire
    async def search_videos_for_song(self, query: str, for_song_id: str | None = None, force: bool = False):
        """Searches YouTube through the engine for real videos/streams matching `query` (online: the
        query goes to YouTube). Only on the user's click (the videos card's Search YouTube / Retry)."""
        q = query.strip()
        if not q:
            return
        self._video_search_seq += 1
        seq = self._video_search_seq
        cache_key = q.lower()
        self.suggested_videos_query = q
        self.suggested_videos_for_id = for_song_id
        self.video_search_error = None
        if not force and cache_key in self._video_cache:
            self.suggested_videos = self._video_cache[cache_key]
            self.searching_videos = False
            self.notify_listeners()
            return
        self.suggested_videos = []
        self.searching_videos = True
        self.notify_listeners()
        try:
            videos = await self.engine.search_youtube(q, limit=6, max_seconds=self.max_import_seconds)
            if self._disposed or seq != self._video_search_seq:
                return
            self._video_cache[cache_key] = videos
            while len(self._video_cache) > VIDEO_CACHE_MAX:     # oldest first (dicts keep insert order)
                self._video_cache.pop(next(iter(self._video_cache)))
            self.suggested_videos = videos
        except Exception:  # noqa: BLE001
            if self._disposed or seq != self._video_search_seq:
                return
            self.suggested_videos = []
            self.video_search_error = tr("Couldn’t reach YouTube. Check your connection and try again.")
        finally:
            if not self._disposed and seq == self._video_search_seq:
                self.searching_videos = False
                self.notify_listeners()

    @fire
    async def import_suggested_video(self, video):
        """Imports (or opens if already in the library) a suggested YouTube video/stream."""
        existing = self.library.find_by_youtube_url(video.url)
        if existing is not None:
            await self.open(existing.id)
            self._open_page("sheet")
            return
        if self.busy:
            return
        self.importing_video_id = video.id
        self.notify_listeners()
        try:
            await self.import_url(video.url, fallback_title=video.title, fallback_artist=video.channel)
        finally:
            if not self._disposed:
                self.importing_video_id = None
                self.notify_listeners()

    # --- entries -----------------------------------------------------------------------------------
    def rename(self, id: str, title: str, artist: str) -> None:  # noqa: A002
        try:
            self.library.rename(id, title=title.strip(), artist=artist.strip())
            s = self.library.read_song(id)
            if s is not None:
                self.library.write_song(id, s.copy_with(title=title.strip(), artist=artist.strip()))
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        if self.current_id == id:
            self._reload_current()
        self.refresh()

    def set_tags(self, id: str, tags: list[str]) -> None:  # noqa: A002
        try:
            self.library.set_tags(id, [t.strip() for t in tags if t.strip()])
        except Exception as e:  # noqa: BLE001
            self.notice(error_text(e))
        self.refresh()

    def toggle_favourite(self, id: str) -> None:  # noqa: A002
        try:
            self.library.toggle_favourite(id)
        except Exception as x:  # noqa: BLE001
            # deleted from outside meanwhile: the row goes (else say why)
            if not self._missing(id):
                self.notice(error_text(x))
            return
        self.refresh()

    def delete(self, id: str) -> None:  # noqa: A002
        e = self.library.get(id)
        if e is None:
            # deleted from outside meanwhile: the row goes
            self._gone(id)
            return
        if self._melody_for == id:
            self._stop_melody_task()
        self._melody_tried.discard(id)
        if self.current_id == id:
            self.close_song()
        self.library.delete(id)
        self.refresh()

        def undo():
            try:
                self.library.undo_delete(id)
            except Exception as x:  # noqa: BLE001
                self.notice(error_text(x))
            self.refresh()
        self.notice(trf("“{0}” was deleted.", [e.title]), action=tr("Undo"), on_action=undo)

    def remove_audio(self, id: str) -> None:  # noqa: A002
        """Remove audio, keep sheet: the file goes to the library's trash first (emptied at the next
        start, like a deleted song), so the notice can offer Undo."""
        e = self.library.get(id)
        if e is None:
            # deleted from outside meanwhile: the row goes
            self._gone(id)
            return
        if self._melody_for == id:
            self._stop_melody_task()
        if self._loaded == id:
            self._loaded = None
        kept = self._trash_audio(id, e)
        try:
            self.library.remove_audio(id)
        except Exception as x:  # noqa: BLE001
            if kept is not None:
                self._restore_audio(id, kept, e)
            if not self._missing(id):
                self.notice(error_text(x))
            return
        if self.current_id == id:
            self._reload_current()
        self.refresh()

        def undo():
            if kept is None or not self._restore_audio(id, kept, e):
                self.notice(tr("The audio could not be brought back."))
            if self.current_id == id:
                self._reload_current()
            self.refresh()
        if kept is not None:
            self.notice(tr("The audio was removed; the sheet stays."), action=tr("Undo"), on_action=undo)
        else:
            self.notice(tr("The audio was removed; the sheet stays."))

    def _trash_audio(self, id_: str, e) -> str | None:
        """The audio file moved into a private folder in the library's trash; its path, or None."""
        src = self.library.audio_file_path(id_)
        if src is None:
            return None
        try:
            trash = self.library.trash_dir
            os.makedirs(trash, mode=0o700, exist_ok=True)
            import tempfile
            folder = tempfile.mkdtemp(prefix=f".audio-{id_}-", dir=trash)
            dst = os.path.join(folder, os.path.basename(src))
            os.rename(src, dst)
            return dst
        except (OSError, ValueError):
            return None

    def _restore_audio(self, id_: str, kept: str, e) -> bool:
        """Undo of Remove audio: the file back into the entry (never over another file)."""
        try:
            if self.library.get(id_) is None:
                return False
            name = os.path.basename(kept)
            dst = os.path.join(self.library.entry_dir(id_), name)
            if os.path.lexists(dst):
                return False
            os.rename(kept, dst)
            try:
                os.rmdir(os.path.dirname(kept))
            except OSError:
                pass
            self.library.attach_audio_file(id_, name, duration_seconds=e.duration_seconds)
            return True
        except Exception:  # noqa: BLE001 - LibraryError, OSError
            return False

    # --- the open song -------------------------------------------------------------------------------
    @property
    def has_song(self) -> bool:
        return self.base is not None

    @property
    def sheet(self) -> SheetResult | None:
        return None if self.base is None else compute_sheet(self.base, self.options)

    @property
    def beats(self) -> list[float]:
        return list(self.analysis.beats) if self.analysis is not None else []

    @fire
    async def open(self, id: str) -> bool:  # noqa: A002
        """Opens the song `id`; True when it opened. One deleted from outside meanwhile opens
        nothing (not the song open before): it is closed when it was the open one, its row goes
        and a notice says why."""
        try:
            there = self.library.get(id) is not None
        except Exception:  # noqa: BLE001 - an id the library refuses
            there = False
        if not there:
            self._gone(id)
            self.notice(tr("This song is no longer in the library. It may have been deleted elsewhere."))
            return False
        if self.practice is not None:
            self.practice.dispose()
        self.practice = None
        if self.current_id != id:
            self._drop_song_ai()
        self.current_id = id
        self.practice_state = self.library.read_practice(id)
        self._load(id)
        # a song added from outside the list doesn't know yet: the list is read again (an import
        # reads it when it ends)
        if self.current is not None and not self.busy and not any(e.id == id for e in self.all_entries):
            self.refresh(sizes=False)
        self.options = SheetOptions.of(self.practice_state)
        self.tips = None
        self.corrections = None
        self.editing = False
        self.preview_chord = None
        self.solo_instrument = "all"
        self.selected_instruments = set()
        self.notation_instrument = None
        self.muted_channels = set()
        self.mix_busy = False
        self._mix_synced = True
        if self.suggested_videos_for_id != id:
            self._reset_video_search()
        self.notify_listeners()
        # An AI-created sheet without audio shows the videos card on the Sheet; its Search YouTube
        # button sends the title and artist to YouTube, nothing here does it by itself.
        # Songs analysed before the latest melody/band classifier version get refreshed
        # automatically without touching the chords or sheet.
        needs_melody = self._needs_melody_refresh(self.analysis)
        needs_band = self.analysis is not None and (self.analysis.band is None or needs_melody)
        if not self.busy and (needs_melody or needs_band) and self.library.audio_file_path(id) is not None \
                and id not in self._melody_tried:
            self._melody_tried.add(id)
            self.find_melody(silent=True)
        return True

    def _load(self, id: str) -> None:  # noqa: A002
        e = self.library.get(id)
        self.current = e
        self.analysis = self.library.read_analysis(id)
        saved = self.library.read_song(id)
        song = saved if saved is not None else core.Song(title=e.title, artist=e.artist, key=e.key)
        a = self.analysis
        if a is not None:
            tempo = song.tempo if song.tempo is not None else (a.tempo_bpm if a.tempo_bpm > 0 else None)
            key = song.key if song.key is not None else (a.key.key if a.key is not None else None)
            timeline = a.chords
            if self.main_chords_only:
                timeline = core.Simplifier.clean_timeline(
                    timeline, bar_seconds=core.Simplifier.bar_seconds(a.beats, tempo=a.tempo_bpm),
                    key=a.key.key if a.key is not None else None)
                # a sheet made from the detection and not edited since is made again from the main chords
                if saved is None or self._untouched(saved, a):
                    made = core.Simplifier.from_timeline(timeline, a.beats, downbeats=a.downbeats,
                                                         title=song.title or e.title, artist=song.artist, key=key,
                                                         tempo=tempo)
                    song = made.copy_with(capo=song.capo)
            song = song.copy_with(timeline=timeline, key=key, tempo=tempo)
        self.base = song

    @staticmethod
    def _untouched(saved, a) -> bool:
        """`saved` is the sheet the detection made (no words, the same chords in the same order)."""
        if song_has_lyrics(saved):
            return False
        made = core.Simplifier.from_timeline(a.chords, a.beats, downbeats=a.downbeats,
                                             tempo=a.tempo_bpm if a.tempo_bpm > 0 else None)
        return list(saved.all_chords) == list(made.all_chords)

    @property
    def main_chords_only(self) -> bool:
        """Main chords only: stray detected chords folded into the song's main chords. Chosen per song;
        until then on for detected songs (audio file, YouTube, Listen)."""
        v = getattr(self.practice_state, "main_chords", None)
        if v is not None:
            return v
        kind = _kind_name(self.current.source.kind) if self.current is not None else None
        return kind in ("file", "youtube", "capture")

    @property
    def has_detection(self) -> bool:
        """Whether the toggle means anything: the song has a detection."""
        return self.analysis is not None and bool(self.analysis.chords)

    def set_main_chords_only(self, on: bool) -> None:
        self._save_practice(self.practice_state.copy_with(main_chords=on))
        self._reload_current()

    def _reload_current(self) -> None:
        id_ = self.current_id
        if id_ is None or self.library.get(id_) is None:
            return
        self._load(id_)
        if self.practice is not None:
            self.practice.retime(self)
        self.notify_listeners()

    def _drop_song_ai(self) -> None:
        """Another song (or none): a tips/check answer still on its way is for the old song."""
        if self.asking_ai:
            self._ai_seq += 1
            self.asking_ai = False
        self.tips = None
        self.corrections = None

    def close_song(self) -> None:
        if self.practice is not None:
            self.practice.dispose()
        self.practice = None
        self._drop_song_ai()
        self.current_id = None
        self.current = None
        self.base = None
        self.analysis = None
        self.editing = False
        self.preview_chord = None
        if self.suggested_videos_for_id is not None:
            self._reset_video_search()
        self.notify_listeners()

    def _save_practice(self, s) -> None:
        self.practice_state = s
        id_ = self.current_id
        if id_ is None:
            return
        try:
            self.library.write_practice(id_, s)
        except Exception:  # noqa: BLE001 - kept for this session
            pass

    def set_options(self, o: SheetOptions) -> None:
        self.options = o
        self._save_practice(o.into(self.practice_state))
        if self.practice is not None:
            self.practice.retime(self)
        self.notify_listeners()

    @property
    def tempo_factor(self) -> float:
        """Half time (0.5), as detected (1) or double time (2)."""
        return self.practice_state.tempo_factor

    @property
    def shown_tempo(self) -> float | None:
        """The song's tempo as shown (with the factor), None when unknown."""
        if self.base is None or self.base.tempo is None:
            return None
        return self.base.tempo * self.tempo_factor

    def set_tempo_factor(self, f: float) -> None:
        self._save_practice(self.practice_state.copy_with(tempo_factor=f))
        if self.practice is not None:
            self.practice.retime(self)
        self.notify_listeners()

    # --- meter (time signature) of the open song --------------------------------------------------------
    @property
    def detected_time_signature(self):
        """The detected (or sheet-declared) meter of the open song, defaulting to 4/4."""
        a = self.analysis
        if a is not None and hasattr(a, "effective_time_signature"):
            return a.effective_time_signature
        declared = getattr(self.base, "time_signature", None) if self.base is not None else None
        return declared if declared is not None else core.TimeSignature.COMMON

    @property
    def time_signature_override(self):
        """The per-song meter override saved in practice.json (None: Auto)."""
        st = self.practice_state
        return getattr(st, "parsed_time_signature", None) if st is not None else None

    @property
    def effective_time_signature(self):
        """The meter played and drawn: the per-song override, else the detected one."""
        o = self.time_signature_override
        return o if o is not None else self.detected_time_signature

    def set_time_signature(self, ts) -> None:
        """Sets a per-song meter override (`TimeSignature`, `"5/4"`; None reverts to Auto)."""
        parsed = None if ts is None else core.TimeSignature.try_parse(ts)
        if (ts is not None and parsed is None) or self.practice_state is None:
            return
        if parsed == self.time_signature_override:
            return
        self._save_practice(self.practice_state.copy_with(clear_time_signature=True) if parsed is None
                            else self.practice_state.copy_with(time_signature=parsed.label))
        if self.practice is not None:
            self.practice.retime(self)
        self.notify_listeners()

    def beat_phase_for(self, scaled_beats, chords=None) -> int:
        """Beat-index of Beat 1 in `scaled_beats` for the effective meter: from the detected downbeats
        when the meter is the detected one, else from the chord changes (`downbeat_phase_from_chords`)."""
        beats = list(scaled_beats or ())
        if not beats:
            return 0
        bpb = self.effective_time_signature.beats_per_bar
        a = self.analysis
        det = a.effective_time_signature if a is not None and hasattr(a, "effective_time_signature") \
            else core.TimeSignature.COMMON
        raw = list(a.downbeats) if a is not None else []
        if raw and bpb == det.beats_per_bar:
            return core.downbeat_phase(beats, raw, beats_per_bar=bpb)
        if chords is None:
            chords = (self.base.timeline if self.base is not None else None) or (a.chords if a is not None else ())
        key = None
        s = self.sheet
        if s is not None:
            key = getattr(s, "sounding_key", None)
        if key is None and a is not None and a.key is not None:
            key = getattr(a.key, "key", None)
        return core.downbeat_phase_from_chords(beats, list(chords or ()), bpb, key=key)

    def effective_downbeats(self, scaled_beats) -> list[float]:
        """Bar starts in `scaled_beats` honouring `effective_time_signature`."""
        beats = list(scaled_beats or ())
        if not beats:
            return []
        bpb = self.effective_time_signature.beats_per_bar
        return beats[self.beat_phase_for(beats)::bpb]

    @property
    def practice_view(self):
        """Practice's view of the open song (Timeline or Big chord), kept per song."""
        return self.practice_state.view

    def set_practice_view(self, v) -> None:
        if v == self.practice_state.view:
            return
        # the open player's speed goes with it (a first practice.json keeps the default speed); a saved
        # speed only clamped into the range for playback stays as it was
        self._save_practice(self.practice_state.copy_with(view=v, speed=self.practice.saved_speed if self.practice else None))
        self.notify_listeners()

    # --- Settings › Practice and export › Practice speed range ---------------------------------------
    @property
    def practice_speed_range(self) -> str:
        """"normal" (50–100 %) or "wide" (40–120 %)."""
        v = self.settings.get("practice_speed_range")
        return v if v in ("normal", "wide") else "normal"

    def on_practice_speed_range_changed(self, value: str):
        """Settings › Practice speed range changed: the open player's speed comes into the new range
        (back to "normal", 120 % plays at 100 %; practice.json keeps 120 % and widening again brings
        it back). Returns the player's task (None without a player)."""
        p = self.practice
        if p is None or self._disposed:
            return None
        return p.set_speed_range(value)

    def _needs_melody_refresh(self, a) -> bool:
        if a is None:
            return False
        m = a.melody
        if m is None:
            return True
        if len(m.notes) >= 20 and (not m.instruments or m.version < self.CURRENT_MELODY_VERSION):
            return True
        if m.notes and (m.capture or "max") != self.note_capture:
            return True
        return False

    def on_note_capture_changed(self, level: str) -> None:
        """Called when Settings › Note capture changes; clears cached retries and refreshes the open song."""
        if level not in core.NOTE_CAPTURE_LEVELS:
            return
        self._melody_tried.clear()
        id_ = self.current_id
        if not self._disposed and id_ is not None and not self.busy and self.analysis is not None \
                and self.library.audio_file_path(id_) is not None:
            self.find_melody(silent=True, force=True)

    @property
    def effective_timeline_seconds(self) -> float:
        return self.LIVE_WINDOW_SECONDS if self.timeline_seconds <= 0 else self.timeline_seconds

    def set_chord_diagram_mode(self, mode: str) -> None:
        nxt = mode if mode in ("piano", "bass") else "guitar"
        if self.chord_diagram_mode == nxt:
            return
        self.chord_diagram_mode = nxt
        try:
            self.services.settings.set("chord_mode", nxt)
        except Exception:  # noqa: BLE001 - kept for this session
            pass
        self.notify_listeners()

    def toggle_sheet_section(self, section: str) -> None:
        if section == "diagrams":
            self.show_sheet_diagrams = nxt = not self.show_sheet_diagrams
        elif section == "chords":
            self.show_sheet_chords = nxt = not self.show_sheet_chords
        elif section == "solo":
            self.show_sheet_solo = nxt = not self.show_sheet_solo
        else:
            return
        try:
            self.services.settings.set(f"sheet_{section}", nxt)
        except Exception:  # noqa: BLE001
            pass
        self.notify_listeners()

    def set_preview_chord(self, chord) -> None:
        if self.preview_chord == chord:
            return
        self.preview_chord = chord
        self.notify_listeners()

    _LANES = {"chords": "show_chords_lane", "solo": "show_solo_lane", "notation": "show_notation_lane",
              "griffe": "show_griffe_lane", "bass": "show_bass_lane", "drums": "show_drums_lane",
              "beat": "show_beat_lane"}

    def set_griffe_lane(self, value: bool, *, persist: bool = True) -> None:
        if self.show_griffe_lane == value:
            return
        self.show_griffe_lane = value
        if persist:
            self._save_setting("timeline_griffe", value)
        self.notify_listeners()

    def toggle_griffe_prefer_open(self) -> None:
        self.griffe_prefer_open = not self.griffe_prefer_open
        self.notify_listeners()

    def set_beat_lane(self, value: bool, *, persist: bool = True) -> None:
        if self.show_beat_lane == value:
            return
        self.show_beat_lane = value
        if persist:
            self._save_setting("timeline_beat", value)
        self.notify_listeners()

    def toggle_lane(self, lane: str) -> None:
        attr = self._LANES.get(lane)
        nxt = not getattr(self, attr) if attr else False
        if not self._set_lane(lane, nxt):
            return
        self.notify_listeners()

    def _set_lane(self, lane: str, value: bool) -> bool:
        attr = self._LANES.get(lane)
        if attr is None or getattr(self, attr) == value:
            return False
        setattr(self, attr, value)
        try:
            self.services.settings.set(f"timeline_{lane}", value)
        except Exception:  # noqa: BLE001
            pass
        return True

    def set_timeline_split(self, split: bool) -> None:
        if split == self.timeline_split:
            return
        self.timeline_split = split
        try:
            self.services.settings.set("timeline_split", split)
        except Exception:  # noqa: BLE001
            pass
        self.notify_listeners()

    def set_timeline_sidebar(self, show: bool) -> None:
        show = bool(show)
        if show == self.timeline_sidebar:
            return
        self.timeline_sidebar = show
        try:
            self.services.settings.set("timeline_sidebar", show)
        except Exception:  # noqa: BLE001
            pass
        self.notify_listeners()

    def toggle_timeline_sidebar(self) -> None:
        self.set_timeline_sidebar(not self.timeline_sidebar)

    def reorder_lanes(self, from_id: str, to_id: str, visible_ids: list[str]) -> None:
        """Moves `from_id` to `to_id`'s position among `visible_ids` and persists the lane order."""
        if from_id == to_id:
            return
        merged = list(visible_ids) + [i for i in self.lane_order if i not in visible_ids]
        if from_id not in merged or to_id not in merged:
            return
        fi, ti = merged.index(from_id), merged.index(to_id)
        if fi == ti:
            return
        merged.pop(fi)
        merged.insert(ti, from_id)
        self.lane_order = list(merged)
        try:
            self.services.settings.set("timeline_lane_order", self.lane_order)
        except Exception:  # noqa: BLE001
            pass
        self.notify_listeners()

    @property
    def effective_notation_instrument(self) -> str:
        """Effective instrument rendered by the Notation transcript lane."""
        n = self.notation_instrument
        if n is not None:
            return n
        if self.solo_instrument != "all":
            return "all" if self.solo_instrument == "drums" else self.solo_instrument
        pitched = [i for i in self.selected_instruments if i != "drums"]
        return pitched[0] if len(pitched) == 1 else "all"

    def is_instrument_selected(self, instrument: str) -> bool:
        return instrument in self.selected_instruments

    def visible_instruments(self, available: list[str]) -> list[str]:
        """Active instruments to display as dedicated timeline lanes given all detected `available`."""
        if not self.selected_instruments:
            return list(available)
        picked = [i for i in available if i in self.selected_instruments]
        return picked if picked else list(available)

    def set_solo_instrument(self, instrument: str) -> None:
        if instrument == "all":
            if self.solo_instrument == "all" and not self.selected_instruments:
                return
            self.solo_instrument = "all"
            self.selected_instruments = set()
            self.notify_listeners()
            return
        if self.solo_instrument == instrument and self.selected_instruments == {instrument}:
            return
        self.solo_instrument = instrument
        self.selected_instruments = {instrument}
        self._ensure_lane_open_for_instrument(instrument)
        self.notify_listeners()

    def toggle_selected_instrument(self, instrument: str, available: list[str] = ()) -> None:
        """Toggles `instrument` in the multi-select instrument timeline filter."""
        nxt = set(self.selected_instruments)
        added = instrument not in nxt
        if added:
            nxt.add(instrument)
            self._ensure_lane_open_for_instrument(instrument)
        else:
            nxt.discard(instrument)
        if len(available) > 1 and all(a in nxt for a in available):
            nxt.clear()
        self.selected_instruments = nxt
        self.solo_instrument = next(iter(nxt)) if len(nxt) == 1 else "all"
        self.notify_listeners()

    def _ensure_lane_open_for_instrument(self, instrument: str) -> None:
        if instrument == "bass":
            self._set_lane("bass", True)
        elif instrument == "drums":
            self._set_lane("drums", True)
        else:
            self._set_lane("solo", True)

    def set_notation_instrument(self, instrument: str | None) -> None:
        if instrument == self.notation_instrument:
            return
        self.notation_instrument = instrument
        self.notify_listeners()

    def is_channel_muted(self, channel: str) -> bool:
        return channel in self.muted_channels

    @fire
    async def toggle_channel_mute(self, channel: str):
        nxt = set(self.muted_channels)
        if channel in nxt:
            nxt.discard(channel)
        else:
            nxt.add(channel)
        await self._apply_muted_channels(nxt)

    @fire
    async def unmute_all_channels(self):
        if not self.muted_channels:
            return
        await self._apply_muted_channels(set())

    async def _apply_muted_channels(self, nxt: set) -> None:
        id_ = self.current_id
        if id_ is None:
            return
        prev = set(self.muted_channels)
        self.muted_channels = nxt
        self._mix_synced = False
        self._mix_seq += 1
        seq = self._mix_seq
        if self.library.audio_file_path(id_) is None:
            self._mix_synced = True
            self.notify_listeners()
            return
        self.mix_busy = True
        self.notify_listeners()
        try:
            await self._ensure_loaded(id_)
            if self._disposed or self.current_id != id_ or seq != self._mix_seq:
                return
            await self.engine.set_mix(sorted(nxt))
            if not self._disposed and self.current_id == id_ and seq == self._mix_seq:
                self._mix_synced = True
        except Exception:  # noqa: BLE001
            if not self._disposed and self.current_id == id_ and seq == self._mix_seq:
                self.muted_channels = prev
                self._mix_synced = False
                self.notice(tr("Could not update audio channels."))
        finally:
            if not self._disposed and seq == self._mix_seq:
                self.mix_busy = False
                self.notify_listeners()

    def set_timeline_seconds(self, s: float, persist: bool = True) -> None:
        s = float(s)
        if s not in self.TIMELINE_ZOOMS or s == self.timeline_seconds:
            return
        self.timeline_seconds = s
        if persist:
            try:
                self.services.settings.set("timeline_seconds", int(round(s)))
            except Exception:  # noqa: BLE001
                pass
        self.notify_listeners()

    # --- melody backfill --------------------------------------------------------------------------------
    @property
    def finding_melody(self) -> bool:
        """True while melody/solo detection is running in the background for the open song."""
        return self._melody_for is not None and self._melody_for == self.current_id

    @property
    def can_find_melody(self) -> bool:
        return (self.current_id is not None and self.library.audio_file_path(self.current_id) is not None
                and self.analysis is not None and self.analysis.melody is None)

    @fire
    async def find_melody(self, silent: bool = False, force: bool = False):
        """Runs melody-only detection on the open song and merges it into analysis.json, leaving chords,
        AI corrections, and the sheet untouched."""
        id_, a = self.current_id, self.analysis
        if id_ is None or a is None or self.busy or self._disposed:
            return
        if self.library.audio_file_path(id_) is None:
            return
        if self._melody_for == id_:
            if not force:
                return
            await self._stop_melody()
            if self._disposed or self.current_id != id_ or self.busy:
                return
        # another song's job (or one started by a call that raced this one): stopped first, and the
        # check repeated after every wait, so two calls never start two jobs
        while self._melody_task is not None:
            if self._melody_task.done():        # ended without its own clean-up (cancelled early)
                self._melody_task = None
                self._melody_for = None
                break
            if self._melody_for == id_ and not force:
                return
            await self._stop_melody()
            if self._disposed or self.current_id != id_ or self.busy:
                return
        self._melody_for = id_
        self._melody_cancelled = False
        self.notify_listeners()
        task = spawn(self._run_melody(id_, a, silent=silent, force=force))
        self._melody_task = task
        await task

    async def _run_melody(self, id_: str, initial, *, silent: bool, force: bool = False) -> None:
        try:
            await self._ensure_loaded(id_)
            if self._disposed or self._melody_cancelled or self.current_id != id_ or self.busy:
                return
            needs_melody = force or self._needs_melody_refresh(initial)
            m = await self.engine.melody(beats=initial.beats, key=initial.key.key if initial.key else None,
                                         capture=self.note_capture) if needs_melody else None
            if self._disposed or self._melody_cancelled:
                return
            b = None
            if initial.band is None or needs_melody:
                try:
                    src = m if m is not None else initial.melody
                    b = await self.engine.band(beats=initial.beats, chords=initial.chords,
                                               sections=src.sections if src is not None else None)
                except Exception:  # noqa: BLE001 - optional enhancement
                    pass
            if self._disposed or self._melody_cancelled:
                return
            if self.library.get(id_) is None:
                return
            # Re-read from disk so any AI chord corrections applied meanwhile are kept.
            latest = self.library.read_analysis(id_)
            if latest is None:
                return
            use = m if m is not None and (latest.melody is None or not latest.melody.notes or m.notes) else latest.melody
            updated = latest.copy_with(melody=use, band=b if b is not None else latest.band)
            self.library.write_analysis(id_, updated)
            if not self._disposed and self.current_id == id_:
                self.analysis = updated
                if self.practice is not None:
                    self.practice.retime(self)
                self.notify_listeners()
                if self.muted_channels:
                    spawn(self._apply_muted_channels(set(self.muted_channels)))
        except Exception as e:  # noqa: BLE001
            if not silent and not self._disposed and not self._melody_cancelled and self.current_id == id_:
                self.notice(error_text(e))
        finally:
            if self._melody_cancelled:
                # Cancelled by song switch, Play, or import — allow automatic retry later in this session.
                self._melody_tried.discard(id_)
            if self._melody_for == id_:
                self._melody_for = None
                self._melody_task = None
                if not self._disposed:
                    self.notify_listeners()

    def _stop_melody_task(self) -> None:
        spawn(self._stop_melody())

    async def _stop_melody(self) -> None:
        """Stops any background melody job so an import, capture, or another song's load never gets busy."""
        task = self._melody_task
        if task is None:
            return
        self._melody_cancelled = True
        eng = self._live_engine()
        if eng is not None:
            try:
                await eng.cancel()
            except Exception:  # noqa: BLE001 - already finished
                pass
        try:
            await task
        except Exception:  # noqa: BLE001 - handled inside _run_melody
            pass

    @property
    def _easy_tempo(self) -> float | None:
        """The tempo Easy simplifies the solo for (None: Easy off or no tempo)."""
        return self.shown_tempo if self.options.easy else None

    def solo_tabs_for(self, width: int = 72) -> list[SoloTab]:
        """The open song's solos as tab, as the sheet is played."""
        s = self.sheet
        if s is None:
            return []
        return solo_tabs(self.analysis.melody if self.analysis else None, capo=s.capo, transpose=self.options.transpose,
                         easy_tempo=self._easy_tempo, bar_starts=self.analysis.downbeats if self.analysis else (),
                         width=width)

    def set_editing(self, on: bool) -> None:
        self.editing = on
        if on:
            self.preview_chord = None
        self.notify_listeners()

    def save_text(self, text: str, id: str | None = None) -> bool:  # noqa: A002
        """The ChordPro editor's text saved as the sheet (chord names as ChordPro writes them)."""
        id_ = id if id is not None else self.current_id
        if id_ is None or self.library.get(id_) is None:
            return False
        song = core.ChordPro.parse(text)
        try:
            self.library.write_song(id_, song.copy_with(title=self.library.get(id_).title) if not song.title else song)
        except Exception as e:  # noqa: BLE001
            if not self._disposed:
                self.notice(error_text(e))
            return False
        # the window may be closing: the draft is on disk, nothing more to show
        if self._disposed:
            return True
        if id_ == self.current_id:
            self._reload_current()
        self.refresh()
        return True

    # --- AI on the sheet & interactive Guitar Coach ---------------------------------------------------
    # What a coach question carries from the open song (1.4.14, #16363 Medium): the Ask page lists these
    # fields in its send notice, and a send carries only the fields that notice showed.
    COACH_CONTEXT_FIELDS = ("title", "artist", "instruments", "key", "capo", "tempo", "chords")

    def _coach_context(self) -> dict:
        """The open song's details for a coach question (the ``guitar_coach`` keyword arguments)."""
        s, b = self.sheet, self.base
        return dict(detected_instruments=list(self.practice.solo_instruments) if self.practice else [],
                    song_title=b.title if b else None, artist=b.artist if b else None,
                    chords=list(s.played.distinct_chords) if s else [], key=s.sounding_key if s else None,
                    capo=s.capo if s else 0, tempo_bpm=self.shown_tempo)

    @staticmethod
    def _context_fields(ctx: dict) -> list:
        """The fields of ``ctx`` the coach prompt would include (same tests as build_guitar_coach_prompt)."""
        def text(v):
            return isinstance(v, str) and clip_line(v, 120) != ""
        tempo = ctx.get("tempo_bpm")
        present = {
            "title": text(ctx.get("song_title")),
            "artist": text(ctx.get("artist")),
            "instruments": bool(clean_instruments(ctx.get("detected_instruments") or ())),
            "key": ctx.get("key") is not None,
            "capo": isinstance(ctx.get("capo"), int) and ctx.get("capo") > 0,
            "tempo": isinstance(tempo, (int, float)) and math.isfinite(tempo) and tempo > 0,
            "chords": bool(ctx.get("chords")),
        }
        return [f for f in ChordsModel.COACH_CONTEXT_FIELDS if present[f]]

    @staticmethod
    def _limit_context(ctx: dict, allowed) -> dict:
        """``ctx`` without every field that is not in ``allowed`` (the fields the notice showed)."""
        allowed = set(allowed or ())
        out = dict(ctx)
        if "title" not in allowed:
            out["song_title"] = None
        if "artist" not in allowed:
            out["artist"] = None
        if "instruments" not in allowed:
            out["detected_instruments"] = []
        if "key" not in allowed:
            out["key"] = None
        if "capo" not in allowed:
            out["capo"] = 0
        if "tempo" not in allowed:
            out["tempo_bpm"] = None
        if "chords" not in allowed:
            out["chords"] = []
        return out

    def coach_context_fields(self) -> list:
        """The song details the next coach question would carry (for the Ask page's send notice)."""
        return self._context_fields(self._coach_context())

    def ask_guitar_coach(self, question: str, category: str = "chords", instrument: str | None = None,
                         language: str | None = None, *, shown_helper=_USE_MODEL_SHOWN,
                         shown_context=(), shown_song=None):
        """Ask the multi-instrument coach. ``shown_helper``, ``shown_context`` (the song fields the
        send notice listed) and ``shown_song`` (the id of the song that notice was drawn for) are bound
        synchronously before dispatch; the song's details are taken now, at the click, and only the
        fields in ``shown_context`` are sent, and none when another song is open by now (none unless
        a caller passes what its notice showed)."""
        shown = self.ai_helper_shown if shown_helper is _USE_MODEL_SHOWN else shown_helper
        if shown_song is None or shown_song != self.current_id:
            shown_context = ()
        ctx = self._limit_context(self._coach_context(), shown_context)
        return spawn(self._ask_guitar_coach(question, category, instrument, language, shown, ctx))

    async def _ask_guitar_coach(self, question: str, category: str, instrument: str | None,
                                language: str | None, shown: str | None, ctx: dict | None = None):
        q = question.strip()
        if not q or self.asking_coach or await self._ai_off_after_check() or self.asking_coach:
            return
        self._coach_seq += 1
        seq = self._coach_seq
        self.asking_coach = True
        self.coach_question = q
        self.coach_error = None
        self.notify_listeners()
        try:
            if ctx is None:     # no shown fields given: nothing from the song goes along
                ctx = self._limit_context(self._coach_context(), ())
            res = await call_maybe_async(
                self.services.ai.guitar_coach, question=q, category=category, instrument=instrument,
                **ctx, language=language, shown_helper=shown)
            if self._disposed or seq != self._coach_seq:
                return
            self.coach_answer = res
        except Exception as e:  # noqa: BLE001
            if self._disposed or seq != self._coach_seq:
                return          # cancelled, or another question asked since: not this one's card
            self.coach_error = self.ai_error_text(e)
        finally:
            if seq == self._coach_seq:
                self.asking_coach = False
                if not self._disposed:
                    self.notify_listeners()

    def cancel_coach(self) -> None:
        if not self.asking_coach:
            return
        self._coach_seq += 1        # the running question's answer or error is dropped
        self.services.ai.cancel()
        self.asking_coach = False
        self.notify_listeners()

    def clear_coach(self) -> None:
        self.coach_question = None
        self.coach_answer = None
        self.coach_error = None
        self.notify_listeners()

    @property
    def strum(self) -> str:
        return getattr(self.practice_state, "strum", None) or (self.tips.strumming if self.tips else None) \
            or self.DEFAULT_STRUM

    def ask_tips(self, *, shown_helper=_USE_MODEL_SHOWN):
        """Beginner tips and strumming; ``shown_helper`` is bound synchronously before dispatch."""
        shown = self.ai_helper_shown if shown_helper is _USE_MODEL_SHOWN else shown_helper
        return spawn(self._ask_tips(shown))

    async def _ask_tips(self, shown: str | None):
        s = self.sheet
        if s is None or self.asking_ai or await self._ai_off_after_check() or self.asking_ai:
            return
        s = self.sheet
        if s is None:
            return
        id_, seq = self.current_id, self._next_ai_seq()
        self.asking_ai = True
        self.notify_listeners()
        try:
            t = await call_maybe_async(self.services.ai.beginner_tips, chords=list(s.played.distinct_chords),
                                       key=s.sounding_key, tempo_bpm=self.base.tempo if self.base else None, capo=s.capo,
                                       shown_helper=shown)
            if self._ai_current(id_, seq):
                self.tips = t
                self._save_practice(self.practice_state.copy_with(strum=t.strumming))
        except Exception as e:  # noqa: BLE001
            if self._ai_current(id_, seq):
                self.notice(self.ai_error_text(e))
        finally:
            self._ai_done(seq)

    def ask_check(self, *, shown_helper=_USE_MODEL_SHOWN):
        """Check detected chords; ``shown_helper`` is bound synchronously before dispatch."""
        shown = self.ai_helper_shown if shown_helper is _USE_MODEL_SHOWN else shown_helper
        return spawn(self._ask_check(shown))

    async def _ask_check(self, shown: str | None):
        a = self.analysis
        if a is None or not a.chords or self.asking_ai or await self._ai_off_after_check() or self.asking_ai:
            return
        a = self.analysis
        if a is None or not a.chords:
            return
        id_, seq = self.current_id, self._next_ai_seq()
        self.asking_ai = True
        self.notify_listeners()
        try:
            r = await call_maybe_async(self.services.ai.check_detection, timeline=list(a.chords),
                                       key=a.key.key if a.key else None,
                                       tempo_bpm=a.tempo_bpm if a.tempo_bpm > 0 else None,
                                       shown_helper=shown)
            # corrections are chord indexes of *this* song's detection: never shown on another song
            if self._ai_current(id_, seq) and self.analysis is a:
                self.corrections = r
                if not r.corrections:
                    self.notice(tr("The AI found nothing to correct."))
        except Exception as e:  # noqa: BLE001
            if self._ai_current(id_, seq):
                self.notice(self.ai_error_text(e))
        finally:
            self._ai_done(seq)

    def _next_ai_seq(self) -> int:
        self._ai_seq += 1
        return self._ai_seq

    def _ai_current(self, id_, seq: int) -> bool:
        """The answer still belongs: same song open, no newer question, the window not closing."""
        return not self._disposed and self.current_id == id_ and seq == self._ai_seq

    def _ai_done(self, seq: int) -> None:
        if seq == self._ai_seq:
            self.asking_ai = False
            if not self._disposed:
                self.notify_listeners()

    def apply_corrections(self) -> None:
        """The AI's corrections put into the analysis (only by a click); a sheet without words is made
        again from it."""
        id_, r, a = self.current_id, self.corrections, self.analysis
        if id_ is None or r is None or a is None:
            return
        # only the chords change: the melody, beats and key stay
        fixed = a.copy_with(chords=r.apply_to(a.chords))
        self.library.write_analysis(id_, fixed)
        old = self.library.read_song(id_)
        if old is None or not song_has_lyrics(old):
            self.library.write_song(id_, self._from_analysis(fixed, self.library.get(id_)))
        self.corrections = None
        self._reload_current()
        self.notice(trf("{0} chords corrected.", [len(r.corrections)]))

    def dismiss_corrections(self) -> None:
        self.corrections = None
        self.notify_listeners()

    # --- practice ---------------------------------------------------------------------------------------
    def open_practice(self) -> "PracticeController | None":
        """The practice player for the open song: the engine with its audio, else a clock at the song's tempo."""
        if self.base is None or self.current_id is None:
            return None
        if self.practice is not None:
            return self.practice
        st = self.practice_state
        has_file = os.path.exists(os.path.join(self.library.entry_dir(self.current_id), "practice.json"))
        settings = self.settings
        speed = st.speed if has_file else (settings.get("default_speed") or 100) / 100
        # a saved speed outside Settings › Practice speed range (0.45 set under "wide") plays clamped
        # (0.5 under "normal"); practice.json keeps it
        c = PracticeController(model=self, speed=speed, strum=self.strum, speed_range=self.practice_speed_range)
        if st.loop_start is not None and st.loop_end is not None:
            c.loop_a = st.loop_start
            c.loop_b = st.loop_end
        self.practice = c
        c.retime(self)
        # a song with a saved loop starts at its A
        if c.loop_a is not None and c.loop_a < c.duration:
            c.position.value = c.loop_a
        try:
            self.current = self.library.mark_played(self.current_id)
        except Exception:  # noqa: BLE001 - not remembered
            pass
        return c

    async def _ensure_loaded(self, for_id: str | None = None) -> None:
        id_ = for_id if for_id is not None else self.current_id
        audio = None if id_ is None else self.library.audio_file_path(id_)
        if id_ is None or audio is None or self._loaded == id_:
            return
        # Wait for a concurrent load of the same song (e.g. Play pressed while melody backfill loads).
        if self._loading_task is not None and self._loading_id == id_:
            await self._loading_task
            return
        # A background melody job for a different song would occupy the engine's single job slot.
        if self._melody_task is not None and self._melody_for != id_:
            await self._stop_melody()
        if self._loading_task is not None:
            try:
                await self._loading_task
            except Exception:  # noqa: BLE001 - previous load failed; proceed to load this song
                pass
            if self._loaded == id_:
                return
        self._loading_id = id_

        max_seconds = self._engine_seconds(self.library.get(id_))

        async def load():
            await self.engine.load_file(audio, dest_dir=self.library.entry_dir(id_), max_seconds=max_seconds)
            self._loaded = id_
            if self.muted_channels:
                self._mix_synced = False
        task = spawn(load())
        self._loading_task = task
        try:
            await task
        finally:
            if self._loading_task is task:
                self._loading_task = None
                self._loading_id = None

    def _save_practice_timing(self, speed=None, loop_a=None, loop_b=None, clear_loop=False) -> None:
        self._save_practice(self.practice_state.copy_with(speed=speed, loop_start=loop_a, loop_end=loop_b,
                                                          clear_loop=clear_loop))

    # --- export -------------------------------------------------------------------------------------------
    def export(self, pdf: bytes) -> str:
        """`pdf` and the sheet as played (.cho) into the export folder; returns the PDF's path
        (written here and now: the window uses :meth:`export_writer` and writes off the loop)."""
        return self.export_writer(pdf)()

    def export_writer(self, pdf: bytes):
        """Reads what the export needs from the open song now (on the GTK loop) and returns the
        function that writes it (safe in a worker thread: it touches no model state): `pdf` and the
        sheet as played (.cho) into the export folder, returning the PDF's path. Uses
        O_DIRECTORY|O_NOFOLLOW on the folder (never silently chmods existing user dirs) and bounded
        O_EXCL creation with rollback of the PDF if writing the companion .cho fails."""
        folder = self.services.export_dir
        name = self._safe_name(self.current.title if self.current else "song")
        pdf_bytes = bytes(pdf)
        s = self.sheet
        cho_bytes: bytes | None = None
        if s is not None:
            # the solos as tab blocks after the chords, played as the sheet is (the core's export)
            melody = self.analysis.melody if self.analysis else None
            cho = core.ChordPro.write(s.played, melody=melody,
                                      melody_transpose=None if melody is None else self.options.transpose,
                                      capo=s.capo, simplify_tempo_bpm=self._easy_tempo,
                                      bar_starts=self.analysis.downbeats if self.analysis else [])
            cho_bytes = cho.encode("utf-8")
        return functools.partial(_write_sheet_export, folder, name, pdf_bytes, cho_bytes)

    def export_notes(self, pdf: bytes, instrument_name: str) -> str:
        """A Notes PDF (ui/notes_pdf) into the export folder now; returns its path (the window
        uses :meth:`export_notes_writer` and writes off the loop)."""
        return self.export_notes_writer(pdf, instrument_name)()

    def export_notes_writer(self, pdf: bytes, instrument_name: str):
        """The function that writes a Notes PDF into the export folder (safe in a worker thread):
        `<title> – <instrument>.pdf`, numbered " (2)" … like export(), never over a file, no .cho."""
        folder = self.services.export_dir
        title = self._safe_name(self.current.title if self.current else "song")
        name = f"{title} – {self._safe_name(instrument_name or 'notes')}"
        return functools.partial(_write_notes_export, folder, name, bytes(pdf))

    @staticmethod
    def _safe_name(s: str) -> str:
        """A file-name part: no slashes, control or bidi characters, at most 80 characters and
        SAFE_NAME_BYTES bytes in UTF-8 (a title in CJK or emoji must still fit the 255-byte
        name limit with the instrument and a " (999)" next to it)."""
        return core.safe_export_name(s or "", fallback="song", max_chars=80, max_bytes=SAFE_NAME_BYTES)

    # --- tuner (Stimmung / Tone Tuning) ------------------------------------------------------------------
    @property
    def tuner_suppress_mic(self) -> bool:
        return self.tuner_playing_string is not None or self._tuner_mic_tail

    @property
    def tuner_match(self):
        return self._tuner_stabilizer.current_match if (self.tuner_listening and not self.tuner_suppress_mic) else None

    @property
    def tuner_holding_dropout(self) -> bool:
        return self.tuner_listening and not self.tuner_suppress_mic and self._tuner_stabilizer.is_holding_dropout

    def _start_tuner_mic_tail(self) -> None:
        if self._tuner_tail_handle is not None:
            self._tuner_tail_handle.cancel()
        self._tuner_mic_tail = True
        self._tuner_stabilizer.reset()

        def _done():
            self._tuner_mic_tail = False
            self._tuner_tail_handle = None
            if not self._disposed:
                self.notify_listeners()

        try:
            self._tuner_tail_handle = _loop().call_later(0.35, _done)
        except RuntimeError:
            self._tuner_mic_tail = False
            self._tuner_tail_handle = None

    def _schedule_tuner_restart(self) -> None:
        """A tuner setting changed: restart the listening tuner with it. Never while a stop is pending
        (`tuner_stopping`: the user stopped it; the new value is only stored and used by the next
        start), and a restart scheduled before a stop of the user's never reopens the microphone."""
        if self.tuner_listening and not self.tuner_stopping and not self._tuner_mic_stuck and not self._disposed:
            spawn(self._restart_tuner(self._tuner_session_seq))

    async def _restart_tuner(self, seq: int | None = None) -> None:
        if seq is None:
            seq = self._tuner_session_seq
        # a stop, start or other restart since it was scheduled wins; never during a pending stop
        if self._disposed or self.tuner_stopping or seq != self._tuner_session_seq or not self.tuner_listening:
            return
        expected = seq + 1
        await self.stop_tuner()
        if self._disposed or self._tuner_session_seq != expected:
            return
        await self.start_tuner()

    def set_tuner_instrument(self, inst) -> None:
        parsed = core.TunerInstrument.parse(inst)
        if self.tuner_instrument == parsed:
            return
        self.tuner_instrument = parsed
        self.tuner_preset = core.default_preset_for(parsed)
        self.tuner_locked_string = None
        self.tuner_tuned_strings.clear()
        self._tuner_stabilizer.reset()
        spawn(self.stop_tuner_tone())
        self._save_setting("tuner_instrument", parsed.id)
        self._save_setting("tuner_preset", self.tuner_preset.id)
        self.notify_listeners()
        self._schedule_tuner_restart()

    def set_tuner_preset(self, preset) -> None:
        if self.tuner_preset.id == preset.id:
            return
        self.tuner_instrument = preset.instrument
        self.tuner_preset = preset
        if self.tuner_locked_string is not None and self.tuner_locked_string >= len(preset.strings):
            self.tuner_locked_string = None
        self.tuner_tuned_strings.clear()
        self._tuner_stabilizer.reset()
        spawn(self.stop_tuner_tone())
        self._save_setting("tuner_instrument", preset.instrument.id)
        self._save_setting("tuner_preset", preset.id)
        self.notify_listeners()
        self._schedule_tuner_restart()

    def add_tuner_listener(self, cb) -> None:
        if cb not in self._tuner_listeners:
            self._tuner_listeners.append(cb)

    def remove_tuner_listener(self, cb) -> None:
        try:
            self._tuner_listeners.remove(cb)
        except ValueError:
            pass

    def _notify_tuner(self) -> None:
        for cb in list(self._tuner_listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def set_tuner_a4_hz(self, hz: int) -> None:
        clamped = max(430, min(450, int(hz)))
        if self.tuner_a4_hz == clamped:
            return
        self.tuner_a4_hz = clamped
        self._tuner_stabilizer.reset()
        self._save_setting("tuner_a4_hz", clamped)
        self.notify_listeners()
        self._schedule_tuner_restart()

    def set_tuner_locked_string(self, index: int | None) -> None:
        nxt = index if (index is not None and 0 <= index < len(self.tuner_preset.strings)) else None
        was_chromatic = self.tuner_chromatic
        changed = self.tuner_locked_string != nxt
        self.tuner_locked_string = nxt
        if nxt is not None and self.tuner_chromatic:
            self.tuner_chromatic = False
            changed = True
        if changed:
            self._tuner_stabilizer.reset()
            self.notify_listeners()
            if was_chromatic and not self.tuner_chromatic:
                self._schedule_tuner_restart()

    def set_tuner_chromatic(self, enabled: bool) -> None:
        val = bool(enabled)
        changed = self.tuner_chromatic != val
        self.tuner_chromatic = val
        if val and self.tuner_locked_string is not None:
            self.tuner_locked_string = None
            changed = True
        if changed:
            self._tuner_stabilizer.reset()
            self.notify_listeners()
            self._schedule_tuner_restart()

    def set_tuner_repeat_tone(self, repeat: bool) -> None:
        if self.tuner_repeat_tone == repeat:
            return
        self.tuner_repeat_tone = repeat
        # Keep any active tone timer running so it still clears tuner_playing_string on completion.
        self.notify_listeners()

    def mark_tuner_string_tuned(self, index: int) -> None:
        if 0 <= index < len(self.tuner_preset.strings) and index not in self.tuner_tuned_strings:
            self.tuner_tuned_strings.add(index)
            self.notify_listeners()

    def reset_tuner_progress(self) -> None:
        if not self.tuner_tuned_strings:
            return
        self.tuner_tuned_strings.clear()
        self.notify_listeners()

    async def start_tuner(self) -> None:
        if self.tuner_listening or self.tuner_busy or self._tuner_mic_stuck or self._disposed:
            return
        self._tuner_session_seq += 1
        seq = self._tuner_session_seq
        self.tuner_busy = True
        self.tuner_error = None
        self.notify_listeners()
        try:
            if self._tuner_stop_task is not None and not self._tuner_stop_task.done():
                try:
                    await self._tuner_stop_task
                except Exception:  # noqa: BLE001
                    pass
            if self._disposed or seq != self._tuner_session_seq or self._tuner_mic_stuck:
                return
            if self.practice is not None:
                await self.practice.pause()
            if self._disposed or seq != self._tuner_session_seq or self._tuner_mic_stuck:
                return
            self._tuner_mic_maybe_open = True
            min_hz, max_hz = core.tuner_detection_range(
                self.tuner_preset,
                a4_hz=float(self.tuner_a4_hz),
                chromatic=self.tuner_chromatic,
            )
            await self.engine.tuner_start(a4_hz=float(self.tuner_a4_hz), min_hz=min_hz, max_hz=max_hz)
            if self._disposed or seq != self._tuner_session_seq:
                if not self.tuner_listening and not self.tuner_busy:
                    self._send_tuner_stop()
                return
            self.tuner_listening = True
            self.tuner_event = None
            self._tuner_stabilizer.reset()
        except EngineError as e:
            # a start that failed or timed out on our side may still open the microphone in the
            # engine a moment later: tell the engine to stop (idempotent there) and wait for its
            # confirmation while this start still counts as busy — but a stale start never stops a
            # newer session that is starting or listening
            await self._stop_after_failed_start(seq)
            if self._disposed or seq != self._tuner_session_seq or self._tuner_mic_stuck:
                return
            self.tuner_listening = False
            if e.code == "no_audio_device":
                self.tuner_error = tr("No microphone was found (PipeWire is needed). You can still tune by ear with the reference tones.")
            elif e.code == "busy":
                self.tuner_error = tr("Another audio recording is running right now.")
            else:
                self.tuner_error = e.message or tr("Could not start the microphone tuner.")
        except Exception:  # noqa: BLE001
            await self._stop_after_failed_start(seq)
            if self._disposed or seq != self._tuner_session_seq or self._tuner_mic_stuck:
                return
            self.tuner_listening = False
            self.tuner_error = tr("Could not start the microphone tuner.")
        finally:
            if seq == self._tuner_session_seq:
                self.tuner_busy = False
            if not self._disposed:
                self.notify_listeners()

    async def _stop_after_failed_start(self, seq: int) -> None:
        """The stop after a start that failed: awaited for the current session (its `tuner_busy`
        stays on until the engine confirmed or was ended); a stale start only sends one when no newer
        session is starting, listening or stopping (that one has its own stop on the way)."""
        if seq == self._tuner_session_seq:
            task = self._send_tuner_stop()
            if task is not None:
                try:
                    await asyncio.shield(task)
                except Exception:  # noqa: BLE001 - _confirm_tuner_stop reports nothing itself
                    pass
        elif not (self.tuner_listening or self.tuner_busy):
            self._send_tuner_stop()

    def _send_tuner_stop(self):
        """`tuner_stop` (when a start was sent since the last stop and the engine runs) through the one
        confirmed stop (`_begin_tuner_stop`); its task, or None when there was nothing to stop."""
        if not self._tuner_mic_maybe_open:
            return None
        self._tuner_mic_maybe_open = False
        return self._begin_tuner_stop(self._live_engine())

    def _begin_tuner_stop(self, eng):
        """The one `tuner_stop` in flight (`_tuner_stop_task`, `_confirm_tuner_stop`): a stop already on
        its way is joined, never a second request (an engine whose stop is pending would answer a
        second one before the microphone is closed). None when there is no engine to stop."""
        task = self._tuner_stop_task
        if task is not None and not task.done():
            return task
        if eng is None:
            return None
        task = spawn(self._confirm_tuner_stop(eng))
        self._tuner_stop_task = task

        def _forget(t):
            if self._tuner_stop_task is t:
                self._tuner_stop_task = None
        task.add_done_callback(_forget)
        return task

    async def _confirm_tuner_stop(self, eng) -> None:
        """`tuner_stop` until the engine confirms the microphone is closed (it answers only then).
        A stop that fails or is not answered in time (`EngineClient.TUNER_STOP_TIMEOUT`) never
        leaves the microphone open: the engine process is ended (the microphone closes with it)."""
        try:
            await eng.tuner_stop()
        except asyncio.CancelledError:
            self._end_engine_for_tuner(eng)
            raise
        except Exception:  # noqa: BLE001 - not confirmed: the engine goes, the microphone with it
            self._end_engine_for_tuner(eng)
        else:
            self._tuner_mic_confirmed_closed()      # the engine confirmed: the microphone is closed

    def _end_engine_for_tuner(self, eng) -> None:
        """Ends `eng`'s process at once (`EngineClient.kill_process`). Only a kill that returns True
        (the process was reaped) counts: then the microphone closed with it and the state may clear
        (`EngineClient._on_exit` sends the real `EngineExitedEvent`). Anything else (False, an error,
        a stand-in without `kill_process`) is not a confirmation: no exit is synthesized, the engine
        is kept, and the tuner stays on with `TUNER_STOP_UNCONFIRMED` (`_tuner_mic_stuck`), so the
        window never says "off" while the microphone may be open, and no new start goes out."""
        killed = False
        kill = getattr(eng, "kill_process", None)
        if callable(kill):
            try:
                killed = kill() is True
            except Exception as e:  # noqa: BLE001 - not confirmed
                print(f"chords: ending the engine for the tuner: {e!r}", file=sys.stderr)
        if self._disposed:
            return
        if killed:
            self._tuner_mic_confirmed_closed()
            self.notice(tr("The audio engine stopped."))
            return
        self._tuner_mic_stuck = True
        self.tuner_listening = True
        self.tuner_event = None
        self._tuner_stabilizer.reset()
        self.tuner_error = tr(self.TUNER_STOP_UNCONFIRMED)
        self.notify_listeners()
        # a toast on every page, a desktop notification while the window is hidden
        self.notice(tr(self.TUNER_STOP_UNCONFIRMED))

    @property
    def tuner_mic_stuck(self) -> bool:
        """A tuner stop was not confirmed and the engine not confirmed gone (`_end_engine_for_tuner`):
        closing the window then quits the app (ui/app.py `hide_window`), which ends the engine."""
        return self._tuner_mic_stuck

    @property
    def microphone_active(self) -> bool:
        """The tuner listens, or its microphone may still be open: the bar icon shows it in use."""
        return self.tuner_listening or self._tuner_mic_stuck

    def _tuner_mic_confirmed_closed(self) -> None:
        """A confirmed stop, the engine's own `TunerStoppedEvent`, or a reaped engine process: the
        microphone is closed, an unconfirmed stop (`_tuner_mic_stuck`) and its error are over."""
        if self._tuner_mic_stuck:
            self._tuner_mic_stuck = False
            if self.tuner_error == tr(self.TUNER_STOP_UNCONFIRMED):
                self.tuner_error = None

    async def stop_tuner(self) -> None:
        """Stops the microphone tuner. The tuner stays on (`tuner_listening`) and busy
        (`tuner_stopping`) until the engine confirmed the stop — or, when it does not, until the
        engine process was ended: the window never says "off" while the microphone may be open. Every
        stop joins the one `tuner_stop` in flight (also the one after a failed start)."""
        was_active = self.tuner_listening or self.tuner_busy or self._tuner_mic_maybe_open
        self._tuner_session_seq += 1
        if not was_active:
            return
        if not self.tuner_stopping:
            self._tuner_mic_maybe_open = False
            self.tuner_stopping = True
            self.tuner_busy = True
            self.tuner_event = None
            self._tuner_stabilizer.reset()
            if not self._disposed:
                self.notify_listeners()
        task = self._begin_tuner_stop(self._live_engine())
        if task is None:
            self._tuner_stop_done()
            return
        # the state clears when the confirmed stop ends, also when this caller is cancelled meanwhile
        task.add_done_callback(lambda _t: self._tuner_stop_done())
        try:
            await asyncio.shield(task)
        except Exception:  # noqa: BLE001 - _confirm_tuner_stop ended the engine when it failed
            pass

    def _tuner_stop_done(self) -> None:
        """The confirmed stop ended (or there was no engine): the tuner is off now. Once per stop."""
        if not self.tuner_stopping:
            return
        self.tuner_stopping = False
        self.tuner_busy = False
        self.tuner_event = None
        self._tuner_stabilizer.reset()
        if self._tuner_mic_stuck:
            # not confirmed (`_end_engine_for_tuner`): the microphone may be open, the tuner stays on
            self.tuner_listening = True
            self.tuner_error = tr(self.TUNER_STOP_UNCONFIRMED)
        else:
            self.tuner_listening = False
        if not self._disposed:
            self.notify_listeners()

    async def toggle_tuner(self) -> None:
        if self.tuner_listening:
            await self.stop_tuner()
        else:
            await self.start_tuner()

    async def play_tuner_string(self, index: int, *, duration: float = 2.2) -> None:
        # not while a tuner stop is unconfirmed: that engine does not answer, and its error stays
        if self._disposed or self._tuner_mic_stuck or not (0 <= index < len(self.tuner_preset.strings)):
            return
        s = self.tuner_preset.strings[index]
        hz = s.hz(a4_hz=float(self.tuner_a4_hz))
        self._tuner_tone_seq += 1
        seq = self._tuner_tone_seq
        if self._tuner_tone_handle is not None:
            self._tuner_tone_handle.cancel()
            self._tuner_tone_handle = None
        self.tuner_playing_string = index
        self._tuner_stabilizer.reset()
        self.tuner_error = None
        self.notify_listeners()
        try:
            if self.practice is not None:
                await self.practice.pause()
            if self._disposed or seq != self._tuner_tone_seq:
                return
            await self.engine.play_tone(hz=hz, instrument=self.tuner_instrument.id, duration=duration)
            if self._disposed or seq != self._tuner_tone_seq:
                return

            def _after():
                self._tuner_tone_handle = None
                if self._disposed or seq != self._tuner_tone_seq:
                    return
                if self.tuner_repeat_tone and self.tuner_playing_string == index:
                    spawn(self.play_tuner_string(index, duration=duration))
                else:
                    self.tuner_playing_string = None
                    self._start_tuner_mic_tail()
                    self.notify_listeners()

            try:
                self._tuner_tone_handle = _loop().call_later(duration + 0.12, _after)
            except RuntimeError:
                self.tuner_playing_string = None
                self.notify_listeners()
        except EngineError as e:
            if self._disposed or seq != self._tuner_tone_seq:
                return
            self.tuner_playing_string = None
            self.tuner_error = (
                tr("No audio output device is available.")
                if e.code == "no_audio_device"
                else (e.message or tr("Could not play the reference tone."))
            )
            self.notify_listeners()
        except Exception:  # noqa: BLE001
            if self._disposed or seq != self._tuner_tone_seq:
                return
            self.tuner_playing_string = None
            self.notify_listeners()

    async def stop_tuner_tone(self) -> None:
        self._tuner_tone_seq += 1
        if self._tuner_tone_handle is not None:
            self._tuner_tone_handle.cancel()
            self._tuner_tone_handle = None
        was_playing = self.tuner_playing_string is not None
        self.tuner_playing_string = None
        if was_playing:
            self._start_tuner_mic_tail()
        if was_playing and not self._disposed:
            self.notify_listeners()
        # only a tone that plays is stopped, and only in an engine that runs (a stop never starts one)
        eng = self._live_engine() if was_playing else None
        if eng is not None:
            try:
                await eng.stop_tone()
            except Exception:  # noqa: BLE001
                pass

    async def stop_tuner_session(self) -> None:
        """Leaving the Tuner page or hiding the window: the microphone stop goes out first (an
        in-flight start is stale from here on), the reference tone stops alongside, not before it."""
        self._tuner_session_seq += 1
        await asyncio.gather(self.stop_tuner(), self.stop_tuner_tone(), return_exceptions=True)

    # --- Rhythm Practice & rhythm presets (port of model.dart) ---------------------------------------
    RHYTHM_LANES = ("strum", "kick", "snare", "hat", "click")
    #: chords offered for the strum sound on the Rhythm page
    RHYTHM_CHORD_CHOICES = ("G", "Em", "Am", "C", "D", "A", "E", "Dm", "Ebm")
    _OPEN_STRING_MIDI = (40, 45, 50, 55, 59, 64)   # E2 A2 D3 G3 B3 E4
    _OPEN_EM_FREQS = (82.41, 123.47, 164.81, 196.0, 246.94, 329.63)

    def _init_rhythm(self, rhythm_library) -> None:
        self._rhythm_library = rhythm_library
        self._rhythms: list | None = None
        built_ins = list(getattr(core, "BUILT_IN_RHYTHM_PRESETS", ()) or ())
        #: the preset on the Rhythm page (may carry unsaved edits: `rhythm_dirty`)
        self.active_rhythm = built_ins[0] if built_ins else None
        self.rhythm_dirty = False
        self.rhythm_playing = False
        self.rhythm_busy = False
        self.rhythm_error: str | None = None
        #: the sequencer's last position (30-60 Hz); only `rhythm_listeners` hear about it
        self.rhythm_tick = None
        self.rhythm_count_in_bars = 0
        self.rhythm_volume = 0.9
        self.rhythm_volumes = {"strum": 0.85, "kick": 0.90, "snare": 0.85, "hat": 0.65, "click": 0.55}
        #: tempo ramp: +`rhythm_ramp_step_bpm` every `rhythm_ramp_bars` bars up to `rhythm_ramp_max_bpm`
        #: (`rhythm_ramp_bars == 0`: off)
        self.rhythm_ramp_bars = 0
        self.rhythm_ramp_step_bpm = 5
        self.rhythm_ramp_max_bpm = 140
        self.rhythm_chord = "G"
        self.rhythm_mutes = dict.fromkeys(self.RHYTHM_LANES, False)
        #: the name of the preset just deleted (the Undo banner), None when there is nothing to undo
        self.last_deleted_rhythm_name: str | None = None
        self._last_deleted_rhythm_id: str | None = None
        self._rhythm_seq = 0
        self._rhythm_listeners: list = []
        #: coalesced live updates (`_push_rhythm_update`): the parts still to send, and whether the
        #: one runner that sends them is at work
        self._rhythm_push_pending: set = set()
        self._rhythm_push_running = False

    # listeners of the sequencer position only (the Rhythm stage), so ticks never redraw the window
    @property
    def rhythm_listeners(self) -> tuple:
        return tuple(self._rhythm_listeners)

    def add_rhythm_listener(self, cb) -> None:
        if cb not in self._rhythm_listeners:
            self._rhythm_listeners.append(cb)

    def remove_rhythm_listener(self, cb) -> None:
        try:
            self._rhythm_listeners.remove(cb)
        except ValueError:
            pass

    def _notify_rhythm(self) -> None:
        for cb in list(self._rhythm_listeners):
            try:
                cb()
            except Exception as e:  # noqa: BLE001 - one listener must not stop the others
                print(f"chords: rhythm listener failed: {e!r}", file=sys.stderr)

    def _set_rhythm_tick(self, tick) -> None:
        if tick is None and self.rhythm_tick is None:
            return
        self.rhythm_tick = tick
        self._notify_rhythm()

    def _rhythm_changed(self) -> None:
        """A state change the whole window shows (play state, preset, settings)."""
        if self._disposed:
            return
        self.notify_listeners()
        self._notify_rhythm()

    @property
    def rhythm_library(self):
        """The presets folder (`~/.local/share/omarchy-chords/rhythms`), made on first use."""
        lib = self._rhythm_library
        if lib is None:
            env = getattr(self.services, "environment", None) or None
            folder = core.ChordsPaths.from_environment(env).rhythms_dir
            lib = self._rhythm_library = core.RhythmLibrary(folder)
        return lib

    @property
    def rhythms(self) -> list:
        """Every preset: the built-in examples, then the saved ones (read on first use)."""
        if self._rhythms is None:
            self._read_rhythms()
        return list(self._rhythms or ())

    @property
    def rhythm_bpm(self) -> float:
        return float(self.active_rhythm.bpm) if self.active_rhythm is not None else 0.0

    @property
    def rhythm_swing(self) -> float:
        return float(self.active_rhythm.swing) if self.active_rhythm is not None else 0.0

    @property
    def rhythm_ramp_enabled(self) -> bool:
        return self.rhythm_ramp_bars > 0 and self.rhythm_ramp_step_bpm > 0

    @property
    def rhythm_chord_freqs(self) -> list[float]:
        """`rhythm_chord` as played on a standard-tuned guitar (its usual shape), in Hz."""
        chord = core.Chord.try_parse(self.rhythm_chord) if hasattr(core, "Chord") else None
        shapes = getattr(core, "GuitarShapes", None)
        shape = shapes.shape_for(chord) if (chord is not None and shapes is not None) else None
        if shape is None:
            return list(self._OPEN_EM_FREQS)
        freqs = []
        for i, fret in enumerate(list(shape.frets)[:6]):
            if fret < 0:
                continue
            midi = self._OPEN_STRING_MIDI[i] + fret
            freqs.append(round(440.0 * 2.0 ** ((midi - 69) / 12.0), 3))
        return freqs or list(self._OPEN_EM_FREQS)

    def _rhythm_ramp_payload(self) -> dict | None:
        if not self.rhythm_ramp_enabled or self.active_rhythm is None:
            return None
        return {"bars": int(self.rhythm_ramp_bars), "step_bpm": float(self.rhythm_ramp_step_bpm),
                "max_bpm": float(self.rhythm_ramp_max_bpm)}

    def _read_rhythms(self) -> None:
        try:
            self._rhythms = list(self.rhythm_library.list())
        except Exception:  # noqa: BLE001 - an unreadable folder still has the examples
            self._rhythms = list(getattr(core, "BUILT_IN_RHYTHM_PRESETS", ()) or ())
        # an unchanged active preset follows the library (favourite star, last played)
        if not self.rhythm_dirty and self.active_rhythm is not None:
            match = next((p for p in self._rhythms if p.id == self.active_rhythm.id), None)
            if match is not None:
                self.active_rhythm = match

    def reload_rhythms(self) -> None:
        """Reads the presets again (built-ins + the rhythms folder)."""
        self._read_rhythms()
        self._rhythm_changed()

    def _find_rhythm(self, preset_id: str):
        return next((p for p in self.rhythms if p.id == preset_id), None)

    def select_rhythm(self, preset, *, open_page: bool = False) -> None:
        """Loads a preset (a `RhythmPreset` or its id) on the Rhythm page; a playing groove follows."""
        p = self._find_rhythm(preset) if isinstance(preset, str) else preset
        if p is None:
            return
        self.active_rhythm = p
        self.rhythm_dirty = False
        self.rhythm_error = None
        try:
            self.rhythm_library.touch_played(p.id)
        except Exception:  # noqa: BLE001 - an unsaved (Ask AI) preset has no file yet
            pass
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(full=True))
        self._rhythm_changed()
        if open_page and self.on_open_page is not None:
            self.on_open_page("rhythm")

    def _on_rhythm_tick(self, e) -> None:
        if not e.playing:
            if self.rhythm_playing and not self.rhythm_busy:
                self.rhythm_playing = False
                self._set_rhythm_tick(None)
                self._rhythm_changed()
            return
        if not self.rhythm_playing:
            return
        self._set_rhythm_tick(e)
        # a running tempo ramp changes the tempo on the engine: the slider follows it
        a = self.active_rhythm
        if (self.rhythm_ramp_enabled and a is not None and abs(e.bpm - a.bpm) >= 0.4
                and core.MIN_RHYTHM_BPM <= e.bpm <= core.MAX_RHYTHM_BPM):
            self.active_rhythm = a.copy_with(bpm=e.bpm)
            self._rhythm_changed()

    def _on_rhythm_stopped(self, e) -> None:
        if not self.rhythm_playing:
            return
        self._rhythm_seq += 1
        self.rhythm_playing = False
        self.rhythm_busy = False
        # "replaced" (a song or a tone took the output) / "stopped" are no failure
        if getattr(e, "reason", "audio_error") in ("audio_error", "error"):
            self.rhythm_error = tr("Audio output stopped responding.")
        self._set_rhythm_tick(None)
        self._rhythm_changed()

    async def start_rhythm(self) -> None:
        """Plays `active_rhythm` (pauses the song and the tuner first)."""
        if self.rhythm_playing or self.rhythm_busy or self._disposed or self.active_rhythm is None:
            return
        self._rhythm_seq += 1
        seq = self._rhythm_seq
        self.rhythm_busy = True
        self.rhythm_error = None
        self._rhythm_changed()
        try:
            if self.practice is not None and self.practice.playing:
                await self.practice.pause()
            if self.tuner_listening or self.tuner_playing_string is not None:
                await self.stop_tuner_session()
            if self._disposed or seq != self._rhythm_seq:
                return
            p = self.active_rhythm
            await self.engine.rhythm_start(
                bpm=p.bpm, beats_per_bar=p.beats_per_bar, beat_unit=p.beat_unit, subdivision=p.subdivision,
                swing=p.swing, count_in_bars=self.rhythm_count_in_bars, steps=p.to_engine_steps_json(),
                mutes=dict(self.rhythm_mutes), volumes=dict(self.rhythm_volumes),
                chord_freqs=self.rhythm_chord_freqs, ramp=self._rhythm_ramp_payload(),
                volume=self.rhythm_volume, kit=getattr(p, "kit", "acoustic"))
            if self._disposed or seq != self._rhythm_seq:
                # a stale start stops what it started, never a newer session starting or playing
                eng = self._live_engine()
                if (eng is not None and not self._disposed
                        and not self.rhythm_playing and not self.rhythm_busy):
                    spawn(self._quiet_rhythm_stop(eng))
                return
            self.rhythm_playing = True
            tick_cls = getattr(core, "RhythmTickEvent", None)
            if tick_cls is not None:
                counting = self.rhythm_count_in_bars > 0
                self._set_rhythm_tick(tick_cls(playing=True, counting_in=counting, bar=0 if counting else 1,
                                               beat=1, step=0, step_progress=0.0, bpm=p.bpm))
        except EngineError as e:
            if self._disposed or seq != self._rhythm_seq:
                return
            self.rhythm_playing = False
            if e.code == "no_audio_device":
                self.rhythm_error = tr("No audio output device is available.")
            elif e.code == "busy":
                self.rhythm_error = tr("Another audio recording is running right now.")
            else:
                self.rhythm_error = getattr(e, "message", "") or tr("Could not start rhythm playback.")
        except Exception:  # noqa: BLE001
            if self._disposed or seq != self._rhythm_seq:
                return
            self.rhythm_playing = False
            self.rhythm_error = tr("Could not start rhythm playback.")
        finally:
            if seq == self._rhythm_seq:
                self.rhythm_busy = False
            self._rhythm_changed()

    @staticmethod
    async def _quiet_rhythm_stop(engine) -> None:
        try:
            await engine.rhythm_stop()
        except Exception:  # noqa: BLE001 - the engine may be gone or not started
            pass

    async def stop_rhythm(self) -> None:
        was_active = self.rhythm_playing or self.rhythm_busy
        self._rhythm_seq += 1
        self.rhythm_playing = False
        self.rhythm_busy = False
        self._set_rhythm_tick(None)
        if was_active:
            self._rhythm_changed()
            eng = self._live_engine()
            if eng is not None and not self._disposed:
                await self._quiet_rhythm_stop(eng)

    async def toggle_rhythm(self) -> None:
        if self.rhythm_playing:
            await self.stop_rhythm()
        else:
            await self.start_rhythm()

    async def stop_rhythm_session(self) -> None:
        """Leaving the Rhythm page or hiding the window: the groove stops."""
        await self.stop_rhythm()

    async def _push_rhythm_update(self, *, full: bool = False, bpm: bool = False, swing: bool = False,
                                  steps: bool = False, mutes: bool = False, chord: bool = False,
                                  ramp: bool = False, volume: bool = False, kit: bool = False) -> None:
        """Coalesced `rhythm_update`: the asked parts join one pending set, and a single runner sends
        them one request at a time, each built from the state at send time (latest values win). A
        slider dragged while the engine is slow leaves at most one request in flight and one pending
        set — never a pile of requests. A call while the runner is busy returns at once (the runner
        sends its parts next)."""
        for name, on in (("full", full), ("bpm", bpm), ("swing", swing), ("steps", steps),
                         ("mutes", mutes), ("chord", chord), ("ramp", ramp), ("volume", volume),
                         ("kit", kit)):
            if on:
                self._rhythm_push_pending.add(name)
        if self._rhythm_push_running:
            return
        self._rhythm_push_running = True
        try:
            while self._rhythm_push_pending and not self._disposed:
                parts, self._rhythm_push_pending = self._rhythm_push_pending, set()
                await self._send_rhythm_update(**{name: True for name in parts})
        finally:
            self._rhythm_push_running = False

    async def _send_rhythm_update(self, *, full: bool = False, bpm: bool = False, swing: bool = False,
                                  steps: bool = False, mutes: bool = False, chord: bool = False,
                                  ramp: bool = False, volume: bool = False, kit: bool = False) -> None:
        if not self.rhythm_playing or self._disposed or self.active_rhythm is None:
            return
        p = self.active_rhythm
        seq = self._rhythm_seq
        try:
            payload = self._rhythm_ramp_payload()
            ok = await self.engine.rhythm_update(
                bpm=p.bpm if (full or bpm) else None,
                beats_per_bar=p.beats_per_bar if full else None,
                beat_unit=p.beat_unit if full else None,
                subdivision=p.subdivision if full else None,
                swing=p.swing if (full or swing) else None,
                steps=p.to_engine_steps_json() if (full or steps) else None,
                mutes=dict(self.rhythm_mutes) if (full or mutes) else None,
                volumes=dict(self.rhythm_volumes) if full else None,
                chord_freqs=self.rhythm_chord_freqs if (full or chord) else None,
                ramp=payload if (full or ramp) else None,
                clear_ramp=(full or ramp) and payload is None,
                volume=self.rhythm_volume if (full or volume) else None,
                kit=getattr(p, "kit", "acoustic") if (full or kit) else None)
            # nothing was running on the engine (it stopped by itself): say so instead of a frozen stage
            if ok is False and self.rhythm_playing and not self.rhythm_busy and not self._disposed \
                    and seq == self._rhythm_seq:
                self.rhythm_playing = False
                self._set_rhythm_tick(None)
                self._rhythm_changed()
        except Exception:  # noqa: BLE001 - a transient failure keeps the groove as it was
            pass

    def _edit_rhythm(self, preset, **push) -> None:
        self.active_rhythm = preset
        self.rhythm_dirty = True
        self._rhythm_changed()
        if self.rhythm_playing and push:
            spawn(self._push_rhythm_update(**push))

    def set_rhythm_bpm(self, bpm: float) -> None:
        a = self.active_rhythm
        if a is None or not isinstance(bpm, (int, float)) or isinstance(bpm, bool) or not math.isfinite(bpm):
            return
        v = float(_clamp(bpm, core.MIN_RHYTHM_BPM, core.MAX_RHYTHM_BPM))
        if abs(a.bpm - v) < 0.05:
            return
        self._edit_rhythm(a.copy_with(bpm=v), bpm=True)

    def set_rhythm_swing(self, swing: float) -> None:
        a = self.active_rhythm
        if a is None or not isinstance(swing, (int, float)) or isinstance(swing, bool) or not math.isfinite(swing):
            return
        v = float(_clamp(swing, core.MIN_RHYTHM_SWING, core.MAX_RHYTHM_SWING))
        if abs(a.swing - v) < 0.005:
            return
        self._edit_rhythm(a.copy_with(swing=v), swing=True)

    def set_rhythm_count_in_bars(self, bars: int) -> None:
        v = int(_clamp(int(bars), 0, 2))
        if v == self.rhythm_count_in_bars:
            return
        self.rhythm_count_in_bars = v     # used by the next start
        self._rhythm_changed()

    def set_rhythm_volume(self, vol: float) -> None:
        if not isinstance(vol, (int, float)) or isinstance(vol, bool) or not math.isfinite(vol):
            return
        v = float(_clamp(vol, 0.0, 1.0))
        if abs(v - self.rhythm_volume) < 0.005:
            return
        self.rhythm_volume = v
        self._rhythm_changed()
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(volume=True))

    def set_rhythm_ramp(self, bars: int, step_bpm: int, max_bpm: int) -> None:
        """Speed trainer: +`step_bpm` every `bars` bars up to `max_bpm` (`bars` 0 or `step_bpm` 0: off)."""
        b = int(_clamp(int(bars), 0, 16))
        st = int(_clamp(int(step_bpm), 0, 20))
        top = int(_clamp(int(max_bpm), int(core.MIN_RHYTHM_BPM), int(core.MAX_RHYTHM_BPM)))
        if (b, st, top) == (self.rhythm_ramp_bars, self.rhythm_ramp_step_bpm, self.rhythm_ramp_max_bpm):
            return
        self.rhythm_ramp_bars, self.rhythm_ramp_step_bpm, self.rhythm_ramp_max_bpm = b, st, top
        self._rhythm_changed()
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(ramp=True))

    def set_rhythm_chord(self, chord: str) -> None:
        if not isinstance(chord, str) or not chord.strip() or chord.strip() == self.rhythm_chord:
            return
        if hasattr(core, "Chord") and core.Chord.try_parse(chord.strip()) is None:
            return
        self.rhythm_chord = chord.strip()
        self._rhythm_changed()
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(chord=True))

    @property
    def rhythm_kit(self) -> str:
        a = self.active_rhythm
        return getattr(a, "kit", "acoustic") if a is not None else "acoustic"

    def set_rhythm_kit(self, kit: str) -> None:
        a = self.active_rhythm
        if a is None or not isinstance(kit, str):
            return
        rk = getattr(core, "RhythmKit", None)
        nxt = rk.parse(kit).value if rk is not None else kit.strip().lower()
        if nxt == getattr(a, "kit", "acoustic"):
            return
        self._edit_rhythm(a.copy_with(kit=nxt), kit=True)
        if not self.rhythm_playing:
            spawn(self.preview_rhythm_hit("snare", kit=nxt))

    def toggle_rhythm_mute(self, lane: str) -> None:
        if lane not in self.rhythm_mutes:
            return
        self.rhythm_mutes[lane] = not self.rhythm_mutes[lane]
        self._rhythm_changed()
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(mutes=True))

    def set_rhythm_time_signature(self, ts) -> None:
        """Changes the groove's meter. Each bar keeps its own steps (bar by bar, never shifted into the
        next bar); new beats get a down strum / kick / click on 1, hat and click on the beats and an
        accent on the meter's secondary beat (e.g. 4 in 5/4). x/8 meters count in eighths (sub 1)."""
        a = self.active_rhythm
        t = core.TimeSignature.try_parse(ts)
        if a is None or t is None or (a.beats_per_bar, a.beat_unit) == (t.beats_per_bar, t.beat_unit):
            return
        sub = 1 if t.beat_unit == 8 else (2 if a.beat_unit == 8 else a.subdivision)
        old_per_bar = a.steps_per_bar
        new_per_bar = t.beats_per_bar * sub
        old = a.steps
        second = t.secondary_accent_beat
        nxt = []
        for bar in range(a.bars):
            for in_bar in range(new_per_bar):
                src = bar * old_per_bar + in_bar
                if in_bar < old_per_bar and src < len(old):
                    nxt.append(old[src])
                    continue
                down = in_bar == 0
                on_beat = in_bar % sub == 0
                secondary = on_beat and (in_bar // sub) + 1 == second
                nxt.append(core.RhythmStep(
                    strum=core.StrumStroke.DOWN if down else core.StrumStroke.REST,
                    kick=0.9 if down else 0.0, hat=0.6 if on_beat else 0.0,
                    click=1.0 if down else ((0.8 if secondary else 0.65) if on_beat else 0.0),
                    accent=down or secondary))
        self._edit_rhythm(a.copy_with(beats_per_bar=t.beats_per_bar, beat_unit=t.beat_unit, subdivision=sub,
                                      steps=nxt), full=True)

    def set_rhythm_subdivision(self, sub: int) -> None:
        """Steps per beat (1-4). Steps that keep their place in the beat stay (the `&` of 2 stays the
        `&` going 2 -> 4 or 4 -> 2); the new in-between steps start empty."""
        a = self.active_rhythm
        if a is None:
            return
        c = int(_clamp(int(sub), core.MIN_SUBDIVISION, core.MAX_SUBDIVISION))
        if c == a.subdivision:
            return
        old_sub, old_per_bar, old = a.subdivision, a.steps_per_bar, a.steps
        nxt = []
        for bar in range(a.bars):
            for in_bar in range(a.beats_per_bar * c):
                beat_idx, sub_idx = divmod(in_bar, c)
                if (sub_idx * old_sub) % c == 0:
                    src = bar * old_per_bar + beat_idx * old_sub + (sub_idx * old_sub) // c
                    if src < len(old):
                        nxt.append(old[src])
                        continue
                nxt.append(core.RhythmStep())
        self._edit_rhythm(a.copy_with(subdivision=c, steps=nxt), full=True)

    def set_rhythm_bars(self, bars: int) -> None:
        """Pattern length in bars (1-4); new bars repeat the pattern, fewer bars drop the last ones."""
        a = self.active_rhythm
        if a is None:
            return
        b = int(_clamp(int(bars), core.MIN_RHYTHM_BARS, core.MAX_RHYTHM_BARS))
        if b == a.bars:
            return
        self._edit_rhythm(a.copy_with(bars=b), steps=True)

    def update_rhythm_step(self, index: int, step, *, preview_kind: str | None = None) -> None:
        """Edits one grid step; while stopped, `preview_kind` (e.g. `"kick"`, `"strum_d"`) is played once."""
        a = self.active_rhythm
        if a is None or not (0 <= index < len(a.steps)):
            return
        steps = list(a.steps)
        steps[index] = step
        self._edit_rhythm(a.copy_with(steps=steps), steps=True)
        if not self.rhythm_playing and preview_kind is not None:
            spawn(self.preview_rhythm_hit(preview_kind))

    async def preview_rhythm_hit(self, kind: str, *, velocity: float = 0.85, kit: str | None = None,
                                 chord_freqs: list[float] | None = None) -> None:
        kinds = getattr(core, "RHYTHM_PREVIEW_KINDS", None)
        if self._disposed or (kinds is not None and kind not in kinds):
            return
        # the preview is heard at the master volume the pattern plays at (silent when it is off)
        volume = float(getattr(self, "rhythm_volume", 1.0))
        if volume <= 0.001:
            return
        velocity = max(0.0, min(1.0, float(velocity) * volume))
        use_kit = kit if kit is not None else self.rhythm_kit
        freqs = self.rhythm_chord_freqs if chord_freqs is None else list(chord_freqs)
        try:
            await self.engine.rhythm_preview_hit(
                kind=kind, velocity=velocity, chord_freqs=freqs, kit=use_kit)
        except Exception:  # noqa: BLE001 - no sound output: the grid still edits
            pass

    async def preview_chord_freqs(self, chord_freqs: list[float], *, velocity: float = 0.85) -> None:
        """Strums a chord once on the engine for Sheet chord preview ("Hear this chord")."""
        if self._disposed:
            return
        freqs = [round(float(f), 3) for f in chord_freqs if isinstance(f, (int, float)) and 25.0 <= float(f) <= 2000.0][:6]
        if not freqs:
            return
        try:
            await self.engine.rhythm_preview_hit(kind="strum_d", velocity=max(0.0, min(1.0, float(velocity))),
                                                 chord_freqs=freqs)
        except Exception:  # noqa: BLE001 - no sound output
            pass

    async def preview_count_in_click(self, beat: int) -> None:
        """Plays one woodblock click for Practice count-in (accent on beat 1, regular click on 2..N)."""
        if self._disposed:
            return
        kind = "click_accent" if beat == 1 else "click"
        vel = 0.9 if beat == 1 else 0.72
        try:
            await self.engine.rhythm_preview_hit(kind=kind, velocity=vel, kit="woodblock")
        except Exception:  # noqa: BLE001 - no sound output
            pass

    def save_active_rhythm(self, *, name: str | None = None, as_new: bool = False):
        """Saves `active_rhythm` (a built-in or `as_new` becomes a new user preset); the saved
        `RhythmPreset`, or None when it could not be written (a notice says so)."""
        a = self.active_rhythm
        if a is None:
            return None
        make_new = as_new or a.is_built_in
        clean = name.strip() if isinstance(name, str) and name.strip() else a.name
        try:
            nxt = a.copy_with(
                id=self.rhythm_library.generate_id() if make_new else a.id, name=clean,
                source=core.RhythmSource.CUSTOM if (make_new and a.is_built_in) else a.source,
                clear_added_at=make_new)
            saved = self.rhythm_library.save(nxt)
        except Exception:  # noqa: BLE001
            self.notice(tr("Could not save the rhythm preset."))
            return None
        self.active_rhythm = saved
        self.rhythm_dirty = False
        self.reload_rhythms()
        self.notice(trf("Saved rhythm preset “{0}”.", [saved.name]))
        return saved

    def delete_rhythm(self, preset_id: str) -> bool:
        """Moves a saved preset to the trash (built-ins stay); an Undo notice brings it back."""
        target = self._find_rhythm(preset_id)
        if target is None or target.is_built_in:
            return False
        try:
            self.rhythm_library.delete(preset_id)
        except Exception:  # noqa: BLE001
            self.notice(tr("Could not delete the rhythm preset."))
            return False
        self.last_deleted_rhythm_name = target.name
        self._last_deleted_rhythm_id = preset_id
        if self.active_rhythm is not None and self.active_rhythm.id == preset_id:
            built_ins = list(getattr(core, "BUILT_IN_RHYTHM_PRESETS", ()) or ())
            if built_ins:
                self.active_rhythm = built_ins[0]
                self.rhythm_dirty = False
                if self.rhythm_playing:
                    spawn(self._push_rhythm_update(full=True))
        self.reload_rhythms()
        self.notice(trf("Removed “{0}”.", [target.name]), action=tr("Undo"),
                    on_action=lambda: self.undo_delete_rhythm())
        return True

    def undo_delete_rhythm(self):
        """Brings the last deleted preset back; the restored `RhythmPreset`, or None."""
        pid = self._last_deleted_rhythm_id
        if pid is None:
            return None
        self._last_deleted_rhythm_id = None
        self.last_deleted_rhythm_name = None
        try:
            restored = self.rhythm_library.restore(pid)
        except Exception:  # noqa: BLE001 - emptied meanwhile
            restored = None
        self.reload_rhythms()
        return restored

    def toggle_rhythm_favourite(self, preset_id: str) -> None:
        try:
            updated = self.rhythm_library.toggle_favourite(preset_id)
        except Exception:  # noqa: BLE001 - an unsaved preset has no star to keep
            return
        a = self.active_rhythm
        if a is not None and a.id == preset_id and self.rhythm_dirty:
            self.active_rhythm = a.copy_with(favourite=updated.favourite)
        self.reload_rhythms()

    def import_rhythm_presets(self, presets) -> list:
        """Saves imported presets (fresh ids where needed); the first becomes the active one."""
        items = list(presets or ())
        if not items:
            return []
        try:
            saved = list(self.rhythm_library.import_presets(items))
        except Exception:  # noqa: BLE001
            self.notice(tr("Could not import the rhythm presets."))
            return []
        return self._rhythm_import_done(saved)

    async def import_rhythm_presets_async(self, presets) -> list:
        """Like :meth:`import_rhythm_presets`, with the library writes (its lock and one fsync per
        preset, up to 100) on a worker thread so the window never waits for the disk."""
        items = list(presets or ())
        if not items:
            return []
        lib = self.rhythm_library
        try:
            saved = list(await asyncio.to_thread(lib.import_presets, items))
        except Exception:  # noqa: BLE001
            if not self._disposed:
                self.notice(tr("Could not import the rhythm presets."))
            return []
        if self._disposed:
            return []                       # nothing may act on a closed window
        return self._rhythm_import_done(saved)

    def _rhythm_import_done(self, saved: list) -> list:
        if saved:
            self.active_rhythm = saved[0]
            self.rhythm_dirty = False
            if self.rhythm_playing:
                spawn(self._push_rhythm_update(full=True))
            self.reload_rhythms()
            self.notice(trf("Imported {0} rhythm preset(s).", [len(saved)]))
        return saved

    def extract_rhythm_from_song(self, song_id: str, *, open_page: bool = True):
        """Makes a preset of a song's groove (meter, tempo, swing, drums, strum) from its analysis,
        honouring the song's meter override and half/double time; saved and made active."""
        entry = self.library.get(song_id) if song_id else None
        a = self.library.read_analysis(song_id) if entry is not None else None
        if entry is None or a is None:
            self.notice(tr("No beat analysis is available for this song yet."))
            return None
        try:
            ps = self.library.read_practice(song_id)
        except Exception:  # noqa: BLE001
            ps = core.PracticeState()
        ts = getattr(ps, "parsed_time_signature", None) or a.time_signature
        try:
            extracted = core.extract_rhythm_preset(
                title=entry.title, analysis=a, song_id=entry.id, style=getattr(entry, "style", None),
                existing_strum=ps.strum, tempo_factor=ps.tempo_factor,
                override_beats_per_bar=ts.beats_per_bar if ts is not None else None,
                override_beat_unit=ts.beat_unit if ts is not None else None)
            saved = self.rhythm_library.save(extracted.copy_with(id=self.rhythm_library.generate_id()))
        except Exception:  # noqa: BLE001
            self.notice(tr("Could not extract a rhythm from this song."))
            return None
        self.active_rhythm = saved
        self.rhythm_dirty = False
        if self.rhythm_playing:
            spawn(self._push_rhythm_update(full=True))
        self.reload_rhythms()
        self.notice(trf("Extracted rhythm “{0}” ({1}, {2} BPM).",
                        [saved.name, saved.time_signature_label, round(saved.bpm)]))
        if open_page and self.on_open_page is not None:
            self.on_open_page("rhythm")
        return saved

    def extract_rhythm_from_current_song(self, *, open_page: bool = True):
        if self.current_id is None:
            return None
        return self.extract_rhythm_from_song(self.current_id, open_page=open_page)

    async def audition_rhythm_preset(self, preset) -> None:
        """Plays a preset (Ask AI, Library) without saving it; again on the same one stops it."""
        if preset is None:
            return
        if self.rhythm_playing and self.active_rhythm is not None and self.active_rhythm.id == preset.id:
            await self.stop_rhythm()
            return
        self.active_rhythm = preset
        self.rhythm_dirty = True
        self._rhythm_changed()
        if self.rhythm_playing:
            await self._push_rhythm_update(full=True)
        else:
            await self.start_rhythm()

    def dispose(self) -> None:
        if self.rhythm_playing or self.rhythm_busy:
            # the engine goes with the window (its process ends, the sound with it)
            self._rhythm_seq += 1
            self.rhythm_playing = False
            self.rhythm_busy = False
        self.rhythm_tick = None
        self._rhythm_listeners.clear()
        self._disposed = True
        if self._outside_handle is not None:
            self._outside_handle.cancel()
            self._outside_handle = None
        if self._tuner_tone_handle is not None:
            self._tuner_tone_handle.cancel()
            self._tuner_tone_handle = None
        if self._tuner_tail_handle is not None:
            self._tuner_tail_handle.cancel()
            self._tuner_tail_handle = None
        if self.practice is not None:
            self.practice.dispose()
        if self._engine_events is not None:
            self._engine_events()
        if self._engine is not None:
            dispose = getattr(self._engine, "dispose_sync", None)
            if dispose is not None:
                left = dispose()
                self.engine_left_running = left if isinstance(left, tuple) else None
            else:
                try:
                    spawn(self._engine.dispose())
                except Exception:  # noqa: BLE001
                    pass
        super().dispose()


# --- the practice player -------------------------------------------------------------------------------

class PracticeController(ChangeNotifier):
    """The practice player: position, play/pause, speed, A–B loop, the chord timeline as played. With
    audio the engine plays and reports the position; without, a clock runs at the tempo."""

    # Beats per bar before the first retime (4/4); each instance follows the song's meter after it.
    BEATS_PER_BAR = 4
    beats_per_bar = BEATS_PER_BAR
    beat_unit = 4

    def __init__(self, *, model: ChordsModel, speed: float, strum: str, speed_range: str = "normal"):
        super().__init__()
        self.model = model
        #: the active meter of the open song (override, else detected, else 4/4), set by retime
        self._meter = core.TimeSignature.COMMON
        self.BEATS_PER_BAR = self.beats_per_bar = self._meter.beats_per_bar
        self.beat_unit = self._meter.beat_unit
        self.position = ValueNotifier(0.0)
        self.playing = False
        #: Settings › Practice speed range ("normal" 50–100 %, "wide" 40–120 %).
        self.speed_range = speed_range if speed_range in ("normal", "wide") else "normal"
        #: The speed played, always within the range.
        self.speed = clamp_practice_speed(speed, self.speed_range)
        # the song's saved speed while it lies outside the range: played clamped, the file keeps it
        # (until the speed is changed here)
        finite = isinstance(speed, (int, float)) and not isinstance(speed, bool) and math.isfinite(speed)
        self._kept: float | None = float(speed) if finite and abs(self.speed - speed) > 1e-9 else None
        self.loop_a: float | None = None
        self.loop_b: float | None = None
        self.strum = strum
        self.loading = False
        self.error: str | None = None
        self.timeline: list = []
        self.tab: list = []
        self.in_talk: list[bool] = []
        self.solos: list = []
        self.talks: list = []
        self.spans: list[TimelineSpan] = []
        self.beats: list[float] = []
        self.beat_phase: int = 0
        self.duration = 0.0
        self.has_audio = False
        self.sounding_key = None
        self.is_band = False
        self.bass_tab: list = []
        self.drums: list = []
        self.solo_instruments: list[str] = []
        self.instrument_counts: dict = {}
        self.tab_by_instrument: dict = {}
        self.in_talk_by_instrument: dict = {}
        self.melody_by_instrument: dict = {}
        self.violin_notes: list = []
        self.violin_in_talk: list[bool] = []
        self._activity_spans_cache: dict = {}
        self._clock = None
        self._disposed = False
        self._play_cancelled = False

    def retime(self, m: ChordsModel) -> None:
        """Timeline and beats from the sheet options (and the analysis when there is audio)."""
        s = m.sheet
        id_ = m.current_id
        if s is None or id_ is None:
            return
        self._apply_meter(m.effective_time_signature)
        # the detection as shown (main chords only when chosen)
        recorded = [] if m.analysis is None else list(m.base.timeline or [])
        self.has_audio = m.library.audio_file_path(id_) is not None and bool(recorded)
        self.strum = m.strum
        self.sounding_key = s.sounding_key
        if self.has_audio:
            self.timeline = [core.TimedChord(start=t.start, end=t.end, chord=None if t.chord is None else s.map(t.chord))
                             for t in recorded]
            self.beats = m.beats
            d = (m.current.duration_seconds if m.current is not None else None) or 0
            self.duration = d if d > 0 else (self.timeline[-1].end if self.timeline else 0.0)
        else:
            # the clock plays at the tempo shown (half or double time included)
            bpm = float(_clamp((m.base.tempo or 90) * m.tempo_factor, 20, 440))
            beat = 60 / bpm
            chords = list(s.played.all_chords)
            self.timeline = [core.TimedChord(start=i * self.BEATS_PER_BAR * beat, end=(i + 1) * self.BEATS_PER_BAR * beat,
                                             chord=c) for i, c in enumerate(chords)]
            self.duration = self.timeline[-1].end if self.timeline else 0.0
            self.beats = []
            t = 0.0
            while t < self.duration - 1e-6:
                self.beats.append(t)
                t += beat
        # the recording's beats read at half or double time (the clock's are already)
        if self.has_audio:
            self.beats = scale_beats(self.beats, m.tempo_factor)
        self.beat_phase = m.beat_phase_for(self.beats, recorded) if self.has_audio else 0
        self._retime_solo(m, s)
        if self.position.value > self.duration:
            self.position.value = 0.0
        # a loop saved for a longer version of the song is dropped
        a, b = self.loop_a, self.loop_b
        if a is not None and (a < 0 or a >= self.duration or (b is not None and (b <= a or b > self.duration + .01))):
            self.loop_a = None
            self.loop_b = None
            m._save_practice_timing(clear_loop=True)
        self.notify_listeners()

    # --- meter (time signature) ------------------------------------------------------------------
    def _apply_meter(self, ts) -> None:
        ts = ts if ts is not None else core.TimeSignature.COMMON
        self._meter = ts
        self.BEATS_PER_BAR = self.beats_per_bar = ts.beats_per_bar
        self.beat_unit = ts.beat_unit

    @property
    def time_signature(self):
        """The song's saved meter override (practice.json), None when Auto (detected)."""
        st = self.model.practice_state
        return getattr(st, "parsed_time_signature", None) if st is not None else None

    @property
    def effective_time_signature(self):
        """The meter played: the override, else the detected/sheet meter, else 4/4."""
        return self.model.effective_time_signature

    @property
    def secondary_accent_beat(self) -> int | None:
        return self._meter.secondary_accent_beat

    def set_time_signature(self, ts) -> None:
        """Overrides the open song's meter (None: back to Auto); saved in practice.json, bars and
        Beat 1 are recomputed (from the chord changes when the meter differs from the detection)."""
        self.model.set_time_signature(ts)

    def beat_in_bar(self, index: int) -> int:
        return ((index - self.beat_phase) % self.BEATS_PER_BAR + self.BEATS_PER_BAR) % self.BEATS_PER_BAR + 1

    def bar_number(self, index: int) -> int:
        shifted = index - self.beat_phase
        return (0 if shifted < 0 else shifted // self.BEATS_PER_BAR) + 1

    def is_downbeat(self, index: int) -> bool:
        return self.beat_in_bar(index) == 1

    def _retime_solo(self, m: ChordsModel, s: SheetResult) -> None:
        melody = m.analysis.melody if (self.has_audio and m.analysis is not None) else None
        speech_kind = _enum("MelodySectionKind", "speech")
        speech = [x for x in (melody.sections if melody is not None else []) if x.kind == speech_kind]
        band = m.analysis.band if (self.has_audio and m.analysis is not None) else None
        if band is None:
            self.is_band = False
            self.bass_tab = []
            self.drums = []
        else:
            self.is_band = band.is_band
            self.bass_tab = list(core.map_bass_tab(band.bass, transpose=_clamp(m.options.transpose, -24, 24)))
            self.drums = list(band.drums)

        counts: dict = {}
        tabs_map: dict = {}
        talks_map: dict = {}
        mel_map: dict = {}
        inst_order: list = []

        def talking(t):
            return any(x.contains_time(t) for x in speech)

        if melody is None or not melody.notes:
            self.tab = []
            self.in_talk = []
            self.solos = []
            self.talks = speech
            self.violin_notes = []
            self.violin_in_talk = []
        else:
            notes = list(melody.notes)
            easy = m._easy_tempo
            if easy is not None and easy > 0:
                notes = list(core.TabMapper.simplify(notes, tempo_bpm=easy))
            capo = _clamp(s.capo, 0, 12)
            tr_shift = _clamp(m.options.transpose, -24, 24)
            self.tab = list(core.TabMapper.map(notes, capo=capo, transpose=tr_shift, drop_out_of_range=True))
            # notes while someone talks stay, shown dimmed and never lit
            self.in_talk = [talking(n.start) for n in self.tab]
            self.solos = list(melody.solo_sections)
            self.talks = speech

            # Determine available solo instruments from melody metadata or note tags.
            found: list = []
            for inst in melody.instruments:
                if inst not in found:
                    found.append(inst)
            for n in notes:
                inst = getattr(n, "instrument", None)
                if inst is not None and inst not in found:
                    found.append(inst)
            if not found and self.tab:
                found.append("guitar")

            for inst in found:
                filtered = [n for n in notes if getattr(n, "instrument", None) == inst
                            or (getattr(n, "instrument", None) is None and inst == "guitar")]
                if not filtered:
                    continue
                mel_map[inst] = [n.transpose(tr_shift) for n in filtered if 0 <= n.midi + tr_shift <= 127]
                counts[inst] = len(filtered)
                inst_order.append(inst)
                if inst == "violin":
                    self.violin_notes = list(core.map_violin_notes(filtered, transpose=tr_shift))
                    self.violin_in_talk = [talking(n.start) for n in self.violin_notes]
                elif is_guitar_instrument(inst):
                    t_inst = list(core.TabMapper.map(filtered, capo=capo, transpose=tr_shift, drop_out_of_range=True))
                    tabs_map[inst] = t_inst
                    talks_map[inst] = [talking(n.start) for n in t_inst]
            if "violin" not in found:
                self.violin_notes = []
                self.violin_in_talk = []
        if self.bass_tab:
            counts["bass"] = len(self.bass_tab)
            if "bass" not in inst_order:
                inst_order.append("bass")
        if self.drums:
            counts["drums"] = len(self.drums)

        self.solo_instruments = inst_order
        self.instrument_counts = counts
        self.tab_by_instrument = tabs_map
        self.in_talk_by_instrument = talks_map
        self.melody_by_instrument = mel_map
        self._activity_spans_cache.clear()

        # Reset filter if the previously selected instrument is no longer available.
        valid = set(self.audio_channels)
        if m.selected_instruments:
            m.selected_instruments = {i for i in m.selected_instruments if i in valid}
            m.solo_instrument = next(iter(m.selected_instruments)) if len(m.selected_instruments) == 1 else "all"
        elif m.solo_instrument != "all" and m.solo_instrument not in valid:
            m.solo_instrument = "all"
        if m.notation_instrument is not None and m.notation_instrument != "all" \
                and m.notation_instrument not in self.solo_instruments:
            m.notation_instrument = None

        if self.has_audio:
            multi_solo = len({x.instrument for x in self.solos if getattr(x, "instrument", None) is not None}) > 1
            self.spans = [TimelineSpan(x.start, x.end, "", solo=True, number=i + 1, solos=len(self.solos),
                                       instrument=x.instrument if multi_solo else None)
                          for i, x in enumerate(self.solos)]
        else:
            # the clock plays the sheet's chords one bar each: a section spans its chords
            bar = self.timeline[0].duration if self.timeline else 0.0
            out = []
            at = 0
            solo_kind = _enum("SectionKind", "solo")
            for x in s.played.sections:
                n = sum(len(l.chords) for l in x.lines)
                if n > 0 and x.name.strip():
                    out.append(TimelineSpan(at * bar, (at + n) * bar, x.name.strip(), solo=x.kind == solo_kind))
                at += n
            self.spans = out

    @property
    def audio_channels(self) -> list[str]:
        """All detected audio channels for this song (solo instruments + Bass + Drums) that can be muted."""
        out = list(self.solo_instruments)
        if self.drums and "drums" not in out:
            out.append("drums")
        return out

    def tab_for(self, instrument: str) -> list:
        return self.tab if instrument == "all" else self.tab_by_instrument.get(instrument, [])

    def in_talk_for(self, instrument: str) -> list[bool]:
        return self.in_talk if instrument == "all" else self.in_talk_by_instrument.get(instrument, [])

    def melody_for(self, instrument: str) -> list:
        return self.melody_by_instrument.get(instrument, [])

    def activity_spans_for(self, instrument: str) -> list[tuple[float, float]]:
        """Merged contiguous active time spans `(start, end)` where `instrument` plays (gap <= 2.2 s)."""
        cached = self._activity_spans_cache.get(instrument)
        if cached is not None:
            return cached
        if instrument == "all":
            raw = [(n.start, n.end) for n in self.tab]
        elif instrument == "violin":
            raw = [(n.start, n.end) for n in self.violin_notes]
        elif instrument == "bass":
            raw = [(n.start, n.end) for n in self.bass_tab]
        elif instrument == "drums":
            raw = [(h.time, h.time + 0.2) for h in self.drums]
        elif is_guitar_instrument(instrument):
            raw = [(n.start, n.end) for n in self.tab_for(instrument)]
        else:
            raw = [(n.start, n.end) for n in self.melody_for(instrument)]
        if not raw:
            self._activity_spans_cache[instrument] = []
            return []
        raw.sort(key=lambda x: x[0])
        out = [raw[0]]
        for s, e in raw[1:]:
            ls, le = out[-1]
            if s <= le + 2.2:
                out[-1] = (ls, e if e > le else le)
            else:
                out.append((s, e))
        self._activity_spans_cache[instrument] = out
        return out

    def has_notes_in_window(self, instrument: str, frm: float, to: float) -> bool:
        for s, e in self.activity_spans_for(instrument):
            if s > to:
                break
            if e >= frm:
                return True
        return False

    def adjacent_spans(self, instrument: str, t: float) -> tuple[float | None, float | None]:
        """`(prev_start, next_start)` of active spans for `instrument` around playhead `t`."""
        prev = nxt = None
        for s, _e in self.activity_spans_for(instrument):
            if s < t - 1.2:
                prev = s
            elif s > t + 0.6:
                nxt = s
                break
        return prev, nxt

    @staticmethod
    def _last_start(items, t: float, start=lambda x: x.start) -> int:
        lo, hi, found = 0, len(items) - 1, -1
        while lo <= hi:
            mid = (lo + hi) >> 1
            if start(items[mid]) <= t + 1e-6:
                found = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return found

    def tab_note_at(self, lst: list, talking_flags: list[bool], t: float) -> int:
        """Active note index in `lst` at time `t` (ignoring talking notes)."""
        found = self._last_start(lst, t)
        i = found
        while i >= 0 and i > found - 4:
            if t < lst[i].end and not (i < len(talking_flags) and talking_flags[i]):
                return i
            i -= 1
        return -1

    def violin_note_at(self, t: float) -> int:
        return self.tab_note_at(self.violin_notes, self.violin_in_talk, t)

    def melody_note_at(self, lst: list, t: float) -> int:
        return self.tab_note_at(lst, [], t)

    def note_at(self, t: float) -> int:
        """The tab note sounding at `t` (index into `tab`), -1 when none; notes while someone talks
        are never the one."""
        return self.tab_note_at(self.tab, self.in_talk, t)

    def bass_note_at(self, t: float) -> int:
        found = self._last_start(self.bass_tab, t)
        return found if found >= 0 and t < self.bass_tab[found].end else -1

    def drum_hit_at(self, t: float, window: float = 0.085) -> int:
        """Nearest drum hit within `window` seconds of `t` (index into `drums`), -1 when none."""
        if not self.drums:
            return -1
        lo, hi = 0, len(self.drums)
        while lo < hi:
            mid = (lo + hi) >> 1
            if self.drums[mid].time < t:
                lo = mid + 1
            else:
                hi = mid
        best, best_dist = -1, window + 1e-6
        for idx in (lo - 1, lo):
            if 0 <= idx < len(self.drums):
                d = abs(self.drums[idx].time - t)
                if d < best_dist:
                    best_dist, best = d, idx
        return best

    def index_at(self, t: float) -> int:
        """The chord at `t` (index into the timeline), -1 before the first. A binary search (the lanes
        ask several times per frame): the first chord ending after `t`, or the one before it in a gap."""
        tl = self.timeline
        lo, hi = 0, len(tl)
        while lo < hi:
            mid = (lo + hi) // 2
            if tl[mid].end <= t:
                lo = mid + 1
            else:
                hi = mid
        if lo >= len(tl):
            return len(tl) - 1
        return lo if t >= tl[lo].start else lo - 1

    def beat_at(self, t: float) -> int:
        """The beat at `t` (index into beats), -1 before the first."""
        return self._last_start(self.beats, t, start=lambda b: b)

    @property
    def beat_length(self) -> float:
        b = self.beats
        return (b[-1] - b[0]) / (len(b) - 1) if len(b) >= 2 else .5

    def engine_position(self, t: float, on: bool) -> None:
        if not self.has_audio or self._disposed:
            return
        self.position.value = t
        if on != self.playing:
            self.playing = on
            self.notify_listeners()

    async def _guard(self, f) -> None:
        try:
            self.error = None
            await f()
        except Exception as e:  # noqa: BLE001
            self.error = error_text(e)
            self.playing = False
            self.model.notice(self.error)
        if not self._disposed:
            self.notify_listeners()

    @property
    def _engine_holds(self) -> bool:
        return self.model._loaded == self.model.current_id

    @fire
    async def play(self):
        # a player of a song no longer open does nothing
        if self._disposed or self.playing or self.loading or self.duration <= 0:
            return
        if self.position.value >= self.duration - .05:
            self.position.value = self.loop_a if self.loop_a is not None else 0.0
        if not self.has_audio:
            self.playing = True
            self._start_clock()
            self.notify_listeners()
            return
        self.loading = True
        self._play_cancelled = False
        self.notify_listeners()
        m = self.model

        def stop():
            return self._disposed or self._play_cancelled

        async def run():
            await m._ensure_loaded()
            if stop():
                return
            if m.muted_channels and not m._mix_synced:
                try:
                    await m.engine.set_mix(sorted(m.muted_channels))
                    m._mix_synced = True
                except Exception:  # noqa: BLE001 - ignore on older engines
                    pass
                if stop():
                    return
            await m.engine.set_speed(self.speed)
            await m.engine.set_loop(self.loop_a if self.loop_b is not None else None, self.loop_b)
            await m.engine.seek(self.position.value)
            if stop():
                return
            await m.engine.play()
            if stop():
                # too late to keep it from starting: stop it again
                self.playing = False
                eng = m._live_engine()
                if eng is not None:
                    await eng.pause()
                # a "playing" report that was on its way meanwhile doesn't count
                self.playing = False
                return
            self.playing = True
        await self._guard(run)
        self.loading = False
        if not self._disposed:
            self.notify_listeners()

    @fire
    async def pause(self):
        if self._disposed:
            return
        if self.loading:
            self._play_cancelled = True
            return
        if not self.playing:
            return
        self.playing = False
        if not self.has_audio:
            self._stop_clock()
            self.notify_listeners()
            return
        eng = self.model._live_engine()        # an engine that ended plays nothing: no new one to pause
        if eng is None:
            if not self._disposed:
                self.notify_listeners()
            return
        await self._guard(lambda: eng.pause())

    def toggle(self):
        return self.pause() if (self.playing or self.loading) else self.play()

    @fire
    async def seek(self, t: float):
        if self._disposed:
            return
        to = float(_clamp(t, 0, self.duration))
        self.position.value = to
        if not self.has_audio:
            if self.playing:
                self._start_clock()
            return
        if self._engine_holds:
            await self._guard(lambda: self.model.engine.seek(to))

    @fire
    async def step(self, by: int):
        """← / →: one chord back or on (to its start)."""
        if self._disposed or not self.timeline:
            return
        i = self.index_at(self.position.value)
        target = _clamp(i + by, 0, len(self.timeline) - 1)
        # ← inside a chord goes to its start first
        if by < 0 and i >= 0 and self.position.value - self.timeline[i].start > .6:
            target = i
        await self.seek(self.timeline[target].start)

    def restart(self):
        return self.seek(self.loop_a if self.loop_a is not None else 0.0)

    @property
    def saved_speed(self) -> float:
        """The speed practice.json keeps for this song (a clamped one stays as saved)."""
        return self._kept if self._kept is not None else self.speed

    @property
    def speed_limits(self) -> tuple[float, float]:
        return practice_speed_limits(self.speed_range)

    def speed_on_grid(self, f) -> float:
        """``f`` on the 5 % grid within the range."""
        lo, hi = self.speed_limits
        f = f if isinstance(f, (int, float)) and not isinstance(f, bool) and math.isfinite(f) else 1.0
        return min(max(round(f * 20) * 5, round(lo * 100)), round(hi * 100)) / 100

    @fire
    async def set_speed_range(self, r: str):
        """Settings › Practice speed range changed: a speed outside the new range is clamped into it
        (played, not saved); a song's saved speed that fits again comes back."""
        if self._disposed:
            return
        self.speed_range = r if r in ("normal", "wide") else "normal"
        want = self._kept if self._kept is not None else self.speed
        nxt = clamp_practice_speed(want, self.speed_range)
        self._kept = None if abs(nxt - want) < 1e-9 else want
        if abs(nxt - self.speed) > 1e-9:
            self.speed = nxt
            if not self.has_audio:
                if self.playing:
                    self._start_clock()
            elif self._engine_holds:
                await self._guard(lambda: self.model.engine.set_speed(nxt))
        if not self._disposed:
            self.notify_listeners()

    @fire
    async def set_speed(self, f: float):
        if self._disposed:
            return
        # on the 5 % grid, never past Settings › Practice speed range (50–100 % or 40–120 %)
        f = self.speed_on_grid(f)
        self.speed = f
        self._kept = None
        self.model._save_practice_timing(speed=f)
        if not self.has_audio:
            if self.playing:
                self._start_clock()
        elif self._engine_holds:
            await self._guard(lambda: self.model.engine.set_speed(f))
        if not self._disposed:
            self.notify_listeners()

    @fire
    async def mark_loop(self):
        """A at the current chord's start, then B at the end of the chord being played; again: a new A."""
        if self._disposed or not self.timeline:
            return
        i = _clamp(self.index_at(self.position.value), 0, len(self.timeline) - 1)
        if self.loop_a is None or self.loop_b is not None:
            self.loop_a = self.timeline[i].start
            self.loop_b = None
        else:
            end = self.timeline[i].end
            if end <= self.loop_a + .1:
                return
            self.loop_b = end
        await self._save_loop()

    @fire
    async def clear_loop(self):
        if self._disposed:
            return
        self.loop_a = None
        self.loop_b = None
        await self._save_loop()

    async def _save_loop(self) -> None:
        if self.loop_a is not None and self.loop_b is not None:
            self.model._save_practice_timing(loop_a=self.loop_a, loop_b=self.loop_b)
        else:
            self.model._save_practice_timing(clear_loop=True)
        if self.has_audio and self._engine_holds:
            await self._guard(lambda: self.model.engine.set_loop(self.loop_a if self.loop_b is not None else None,
                                                                 self.loop_b))
        if not self._disposed:
            self.notify_listeners()

    def _start_clock(self) -> None:
        self._stop_clock()
        loop = _loop()

        def tick():
            if self._clock is None:
                return
            self._tick_clock(0.03)
            if self._clock is not None:
                self._clock = loop.call_later(0.03, tick)
        self._clock = loop.call_later(0.03, tick)

    def _tick_clock(self, d: float) -> None:
        t = self.position.value + d * self.speed
        if self.loop_a is not None and self.loop_b is not None and t >= self.loop_b:
            t = self.loop_a
        if t >= self.duration:
            t = self.duration
            self.playing = False
            self._stop_clock()
            self.notify_listeners()
        self.position.value = t

    def _stop_clock(self) -> None:
        if self._clock is not None:
            self._clock.cancel()
        self._clock = None

    def hold(self):
        """The window hides: playing stops."""
        return self.pause()

    def dispose(self) -> None:
        self._disposed = True
        self._play_cancelled = True
        self._stop_clock()
        if self.playing and self.has_audio:
            async def quiet():
                eng = self.model._live_engine()
                try:
                    if eng is not None:
                        await eng.pause()
                except Exception:  # noqa: BLE001
                    pass
            try:
                spawn(quiet())
            except RuntimeError:
                pass
        self.position.dispose()
        super().dispose()
