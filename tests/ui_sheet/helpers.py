"""Shared helpers for the ui-sheet tests: an offscreen display (a private gtk4-broadwayd, never
the user's desktop), a temporary HOME, a real model with fakes, a fake practice player for the
painters, and pixel checks on cairo surfaces.

Import this module before anything from ``ui`` (GTK is initialised on the display chosen here)."""
from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_DISPLAY = {"ok": None, "proc": None}


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET6 if socket.has_ipv6 else socket.AF_INET) as s:
        try:
            s.bind(("::" if socket.has_ipv6 else "0.0.0.0", port))
            return True
        except OSError:
            return False


def start_display() -> bool:
    """A private broadway display (offscreen); True when GTK can open windows on it."""
    if _DISPLAY["ok"] is not None:
        return _DISPLAY["ok"]
    if os.environ.get("GDK_BACKEND") == "broadway" and os.environ.get("BROADWAY_DISPLAY"):
        _DISPLAY["ok"] = True  # another suite already set one up in this process
        return True
    exe = shutil.which("gtk4-broadwayd")
    if exe is None:
        _DISPLAY["ok"] = False
        return False
    runtime = tempfile.mkdtemp(prefix="chords-sheet-broadway-")
    for n in range(37, 60):
        if not _port_free(8080 + n):
            continue
        proc = subprocess.Popen([exe, f":{n}"], env=dict(os.environ, XDG_RUNTIME_DIR=runtime),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.4)
        if proc.poll() is not None:
            continue
        _DISPLAY["proc"] = proc

        def stop(proc=proc):
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        atexit.register(stop)
        os.environ["GDK_BACKEND"] = "broadway"
        os.environ["BROADWAY_DISPLAY"] = f":{n}"
        os.environ.pop("WAYLAND_DISPLAY", None)
        os.environ.pop("DISPLAY", None)
        saved = os.environ.get("XDG_RUNTIME_DIR")
        os.environ["XDG_RUNTIME_DIR"] = runtime
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
            _DISPLAY["ok"] = bool(Gtk.init_check())
        finally:
            if saved is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = saved
        return _DISPLAY["ok"]
    _DISPLAY["ok"] = False
    return False


HAS_DISPLAY = start_display()


class TempHome:
    """HOME and XDG_* in a temporary folder (never the real ~/.config, ~/.local or ~/Documents)."""

    KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="chords-sheet-test-")
        self.saved = {k: os.environ.get(k) for k in self.KEYS}
        os.environ["HOME"] = self.dir
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.dir, ".config")
        os.environ["XDG_DATA_HOME"] = os.path.join(self.dir, ".local", "share")
        os.environ["XDG_STATE_HOME"] = os.path.join(self.dir, ".local", "state")
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.dir, ".cache")
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)


class GLibLoop:
    """asyncio on GLib's main loop for one test class (the previous policy comes back after)."""

    def __enter__(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            import gi.events
            self.saved = asyncio.get_event_loop_policy()
            asyncio.set_event_loop_policy(gi.events.GLibEventLoopPolicy())
            self.loop = asyncio.get_event_loop()
        return self

    def pump(self, seconds: float = 0.05) -> None:
        self.loop.run_until_complete(asyncio.sleep(seconds))
        # broadway without a browser runs no frame clock: the layout pass a frame would do
        for _ in range(3):
            if not layout_windows():
                break
            self.loop.run_until_complete(asyncio.sleep(0.01))

    def run(self, coro_or_task):
        return self.loop.run_until_complete(coro_or_task)

    def __exit__(self, *exc):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(self.saved)


def make_model():
    """A real ChordsModel on fakes (ui-shell's test services), in the current (temporary) HOME."""
    from tests.ui_shell.helpers import make_services
    from ui.model import ChordsModel
    services = make_services()
    return ChordsModel(services), services


def add_sheet(library, text: str, title: str = "Song"):
    from chords.formats import ChordPro
    from chords.library import SongSource, SourceKind
    song = ChordPro.parse(text)
    return library.add(title=song.title or title, source=SongSource(kind=SourceKind.paste), song=song)


def add_audio_song(library, analysis=None, title: str = "Audio Song", duration: float = 12.0):
    from chords.library import SongSource, SourceKind
    from tests.ui_shell.helpers import make_analysis
    tmp = os.path.join(os.environ["HOME"], "in.wav")
    Path(tmp).write_bytes(b"RIFF" + b"\0" * 60)
    return library.add(title=title, source=SongSource(kind=SourceKind.file), analysis=analysis or make_analysis(),
                       audio_source_path=tmp, duration_seconds=duration)


SHEET_TEXT = ("{title: Easy Song}\n{key: G}\n{tempo: 120}\n{start_of_verse: Verse}\n[G]Hello [Em]world, "
              "[C]sing a[D]long\n{end_of_verse}\n")


# --- a fake practice player for the painters ------------------------------------------------------

class _Pos:
    def __init__(self, v=0.0):
        self.value = v
        self._l = []

    def add_listener(self, fn):
        self._l.append(fn)

    def remove_listener(self, fn):
        if fn in self._l:
            self._l.remove(fn)


class FakePlayer:
    """What the lanes read from a PracticeController (model.dart's player), with plain data."""

    BEATS_PER_BAR = 4

    def __init__(self, timeline=(), beats=(), duration=None, t=0.0):
        self.timeline = list(timeline)
        self.beats = list(beats)
        self.duration = duration if duration is not None else (self.timeline[-1].end if self.timeline else 0.0)
        self.position = _Pos(t)
        self.playing = False
        self.speed = 1.0
        self.loop_a = self.loop_b = None
        self.tab = []
        self.in_talk = []
        self.solos = []
        self.talks = []
        self.spans = []
        self.bass_tab = []
        self.drums = []
        self.violin_notes = []
        self.violin_in_talk = []
        self.melody = {}
        self.sounding_key = None
        self.is_band = False
        self.has_audio = True
        self.solo_instruments = []
        self.instrument_counts = {}
        self.audio_channels = []
        self.strum = "D DU UDU"
        self._l = []

    def add_listener(self, fn):
        self._l.append(fn)

    def remove_listener(self, fn):
        if fn in self._l:
            self._l.remove(fn)

    @property
    def beat_length(self):
        b = self.beats
        return (b[-1] - b[0]) / (len(b) - 1) if len(b) >= 2 else .5

    def index_at(self, t):
        for i, c in enumerate(self.timeline):
            if t < c.end:
                return i if t >= c.start else i - 1
        return len(self.timeline) - 1

    def beat_at(self, t):
        found = -1
        for i, b in enumerate(self.beats):
            if b <= t + 1e-6:
                found = i
        return found

    @staticmethod
    def _at(items, t, flags=()):
        found = -1
        for i, n in enumerate(items):
            if n.start <= t + 1e-6:
                found = i
        for i in range(found, max(-1, found - 4), -1):
            if t < items[i].end and not (i < len(flags) and flags[i]):
                return i
        return -1

    def tab_for(self, inst):
        return self.tab if inst == "all" else []

    def in_talk_for(self, inst):
        return self.in_talk if inst == "all" else []

    def melody_for(self, inst):
        return self.melody.get(inst, [])

    def note_at(self, t):
        return self._at(self.tab, t, self.in_talk)

    def tab_note_at(self, items, flags, t):
        return self._at(items, t, flags)

    def melody_note_at(self, items, t):
        return self._at(items, t)

    def violin_note_at(self, t):
        return self._at(self.violin_notes, t, self.violin_in_talk)

    def bass_note_at(self, t):
        return self._at(self.bass_tab, t)

    def drum_hit_at(self, t, window=0.085):
        best, dist = -1, window + 1e-6
        for i, h in enumerate(self.drums):
            if abs(h.time - t) < dist:
                best, dist = i, abs(h.time - t)
        return best

    def activity_spans_for(self, inst):
        return [(n.start, n.end) for n in self.tab]

    def has_notes_in_window(self, inst, a, b):
        return any(s <= b and e >= a for s, e in self.activity_spans_for(inst))

    def adjacent_spans(self, inst, t):
        return None, None


class FakeClock:
    """A TimelineClock stand-in: ``t`` / ``highlight`` set by the test."""

    def __init__(self, p, t=0.0, reduced=False):
        self.p = p
        self.t = t
        self.reduced = reduced

    @property
    def highlight(self):
        return self.t

    @property
    def now(self):
        return self.t


def timeline_of(names, seconds=2.0):
    from chords.song import TimedChord
    from chords.theory import Chord
    return [TimedChord(start=i * seconds, end=(i + 1) * seconds, chord=Chord.parse(n) if n else None)
            for i, n in enumerate(names)]


# --- pixels ---------------------------------------------------------------------------------------

def surface(width: int, height: int):
    import cairo
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    return s, cairo.Context(s)


def pixel(s, x: int, y: int) -> tuple[int, int, int, int]:
    """(r, g, b, a) 0..255 at (x, y), un-premultiplied."""
    s.flush()
    data = s.get_data()
    off = y * s.get_stride() + x * 4
    b, g, r, a = data[off], data[off + 1], data[off + 2], data[off + 3]
    if a and a < 255:
        r, g, b = (min(255, round(c * 255 / a)) for c in (r, g, b))
    return r, g, b, a


def close_to(c1, hex_color: str, tol: int = 40) -> bool:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return abs(c1[0] - r) <= tol and abs(c1[1] - g) <= tol and abs(c1[2] - b) <= tol


def count_color(s, hex_color: str, tol: int = 30, region=None) -> int:
    x0, y0, x1, y1 = region or (0, 0, s.get_width(), s.get_height())
    n = 0
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            p = pixel(s, x, y)
            if p[3] > 200 and close_to(p, hex_color, tol):
                n += 1
    return n


#: A fixed palette so pixel checks don't depend on the desktop theme.
SCHEME = {
    "brightness": "dark", "primary": "#ff8800", "on_primary": "#101010", "secondary": "#8899aa",
    "on_secondary": "#101010", "secondary_container": "#334455", "on_secondary_container": "#eeeeee",
    "tertiary": "#22cc66", "surface": "#101418", "on_surface": "#e0e0e0", "on_surface_variant": "#9098a0",
    "surface_container_low": "#181c20", "surface_container": "#1c2024", "surface_container_high": "#24282c",
    "surface_container_highest": "#2c3034", "outline": "#606870", "outline_variant": "#383c40", "error": "#ee4444",
    "error_container": "#442222", "on_error_container": "#ffdddd", "fresh": "#ccaa00",
}


# --- widget trees ---------------------------------------------------------------------------------

def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def find(widget, name: str):
    """The first widget named ``name`` (Flutter's find.byKey) under ``widget``, or None."""
    for w in walk(widget):
        if w.get_name() == name:
            return w
    return None


def find_all(widget, name: str) -> list:
    return [w for w in walk(widget) if w.get_name() == name]


def texts(widget) -> list[str]:
    from gi.repository import Gtk
    out = []
    for w in walk(widget):
        if isinstance(w, Gtk.Label):
            out.append(w.get_text())
        elif isinstance(w, Gtk.Button) and w.get_label():
            out.append(w.get_label())
    return out


def click(widget) -> None:
    from gi.repository import Gtk
    if isinstance(widget, Gtk.ToggleButton):
        widget.set_active(not widget.get_active())
    else:
        widget.emit("clicked")


class FakeTipsAi:
    """The AI answers of sheet_test.dart (tips and a correction), without any agent."""

    def __init__(self):
        self.calls = []

    def cancel(self):
        pass

    async def beginner_tips(self, **kw):
        from chords.ai.prompts import BeginnerTipsResult, TransitionTip
        from chords.theory import Chord
        self.calls.append("tips")
        return BeginnerTipsResult(strumming="D D U U D", transitions=[
            TransitionTip(from_=Chord.parse("G"), to=Chord.parse("Em"), tip="lift two fingers")], note="Slow and steady.")

    async def check_detection(self, **kw):
        from chords.ai.prompts import CheckDetectionResult, DetectionCorrection
        from chords.theory import Chord
        self.calls.append("check")
        return CheckDetectionResult(corrections=[DetectionCorrection(start=1.0, chord=Chord.parse("Am"),
                                                                     reason="fits the key")])


_WINDOWS: list = []


def layout_windows() -> bool:
    """Allocates every open test window's content at the window's size (what GTK's frame clock
    does on a real display after a widget changed); True when something was laid out."""
    done = False
    for win in list(_WINDOWS):
        child = win.get_child() if win.get_visible() else None
        if child is None or win.get_width() <= 0:
            if not win.get_visible():
                _WINDOWS.remove(win)
            continue
        child.allocate(win.get_width(), win.get_height(), -1, None)
        done = True
    return done


def window_with(widget, width: int = 1180, height: int = 860):
    from gi.repository import Gtk
    win = Gtk.Window()
    win.set_default_size(width, height)
    win.set_child(widget)
    win.present()
    _WINDOWS.append(win)
    return win


def band_analysis(duration: float = 24.0):
    """The demo song (G D Em C, a second each, 120 BPM) with a melody on three instruments
    (guitar1, violin, keys), a solo 8–12 s, talking 20–24 s, a bass line and drums."""
    from chords.band import BandAnalysis, BassNote, DrumHit, DrumKind
    from chords.melody import Melody, MelodyNote, MelodySection, MelodySectionKind
    from chords.song import AnalysisResult, DetectedKey, TimedChord
    from chords.theory import Chord, MusicalKey
    names = ["G", "D", "Em", "C"]
    n = int(duration)
    chords = tuple(TimedChord(start=float(i), end=float(i + 1), chord=Chord.parse(names[i % 4])) for i in range(n))
    beats = tuple(i * .5 for i in range(n * 2))
    notes = []
    for i in range(16):
        notes.append(MelodyNote(start=8 + i * .25, end=8 + i * .25 + .2, midi=64 + (i % 5) * 2, instrument="guitar1"))
    for i in range(6):
        notes.append(MelodyNote(start=2 + i * .5, end=2.4 + i * .5, midi=69 + i, instrument="violin"))
    for i in range(6):
        notes.append(MelodyNote(start=14 + i * .5, end=14.45 + i * .5, midi=60 + i * 2, instrument="keys"))
    notes.sort(key=lambda x: x.start)
    melody = Melody(notes=tuple(notes), sections=(
        MelodySection(start=0, end=8, kind=MelodySectionKind.rhythm),
        MelodySection(start=8, end=12, kind=MelodySectionKind.solo, instrument="guitar1"),
        MelodySection(start=20, end=24, kind=MelodySectionKind.speech)),
        instruments=("guitar1", "violin", "keys"), version=11, capture="max")
    bass = tuple(BassNote(start=float(i), end=i + .9, midi=(43, 38, 40, 36)[i % 4], velocity=.8) for i in range(n))
    drums = []
    for i in range(n * 2):
        drums.append(DrumHit(time=i * .5, kind=DrumKind.hat, velocity=.4))
        if i % 2 == 0:
            drums.append(DrumHit(time=i * .5, kind=DrumKind.kick if i % 4 == 0 else DrumKind.snare, velocity=.8))
    drums.sort(key=lambda h: h.time)
    return AnalysisResult(tempo_bpm=120.0, key=DetectedKey(key=MusicalKey.parse("G"), confidence=.9), beats=beats,
                          downbeats=beats[::4], chords=chords, melody=melody,
                          band=BandAnalysis(is_band=True, instruments=("bass", "drums"), bass=bass, drums=tuple(drums)))
