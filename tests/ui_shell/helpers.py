"""Shared test helpers for ui-shell: a temporary HOME/XDG, services with an async fake engine and a
fake AI, and a broadway display for widget tests."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TempHome:
    """HOME and XDG_* in a temporary folder (never the real ~/.config or ~/.local)."""

    KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="chords-ui-test-")
        self.saved = {k: os.environ.get(k) for k in self.KEYS}
        os.environ["HOME"] = self.dir
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.dir, ".config")
        os.environ["XDG_DATA_HOME"] = os.path.join(self.dir, ".local", "share")
        os.environ["XDG_STATE_HOME"] = os.path.join(self.dir, ".local", "state")
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.dir, ".cache")
        run = os.path.join(self.dir, "run")
        os.makedirs(run, mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = run
        return self

    def __exit__(self, *exc):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)


class FakeEngine:
    """An in-memory async engine (as EngineClient's API)."""

    def __init__(self):
        from ui.core_bridge import EventStream
        self.events = EventStream()
        self.calls: list = []
        self.fail: dict = {}
        self.duration = 12.0
        self.videos = []
        self.analysis = None
        #: the genre tag a loaded file reports (the engine's optional ``genre``)
        self.genre = None

    def _check(self, cmd, **params):
        self.calls.append((cmd, params))
        err = self.fail.get(cmd)
        if err is not None:
            raise err

    async def load_file(self, path, *, dest_dir, max_seconds=None):
        from ui.core_bridge import EngineLoadResult
        self._check("load", path=path, dest_dir=dest_dir)
        await asyncio.sleep(0)
        return EngineLoadResult(duration=self.duration, sample_rate=22050, audio_path=path, genre=self.genre)

    async def load_url(self, url, *, dest_dir, max_seconds=None):
        from ui.core_bridge import EngineLoadResult
        self._check("load", url=url, dest_dir=dest_dir)
        out = os.path.join(dest_dir, "audio.m4a")
        Path(out).write_bytes(b"\0" * 64)
        return EngineLoadResult(duration=self.duration, sample_rate=44100, audio_path=out, title="A Video Title")

    async def analyse(self, *, capture=None):
        self._check("analyse", capture=capture)
        await asyncio.sleep(0)
        return self.analysis or make_analysis()

    async def melody(self, *, beats=None, key=None, capture=None):
        self._check("melody")
        from chords.melody import Melody
        return Melody(notes=(), sections=(), instruments=(), version=11, capture=capture)

    async def band(self, *, beats=None, chords=None, sections=None):
        self._check("band")
        from chords.band import BandAnalysis
        return BandAnalysis(is_band=False, instruments=(), bass=(), drums=())

    async def play(self):
        self._check("play")

    async def pause(self):
        self._check("pause")

    async def seek(self, t):
        self._check("seek", t=t)

    async def set_speed(self, f):
        self._check("speed", f=f)

    async def set_loop(self, a, b):
        self._check("loop", a=a, b=b)

    async def set_mix(self, muted):
        self._check("set_mix", muted=list(muted))

    async def search_youtube(self, query, *, limit=6, max_seconds=None):
        self._check("youtube_search", query=query)
        return list(self.videos)

    async def cancel(self):
        self._check("cancel")

    async def capture_start(self, *, dest_dir, max_seconds=7200, stop_on_silence=True):
        self._check("capture_start", dest_dir=dest_dir)
        self.capture_dir = dest_dir

    async def capture_stop(self):
        from ui.core_bridge import EngineLoadResult
        self._check("capture_stop")
        out = os.path.join(self.capture_dir, "audio.wav")
        Path(out).write_bytes(b"\0" * 64)
        return EngineLoadResult(duration=self.duration, sample_rate=48000, audio_path=out)

    async def capture_cancel(self):
        self._check("capture_cancel")

    async def tuner_start(self, *, a4_hz: float = 440.0, min_hz: float | None = None, max_hz: float | None = None):
        self._check("tuner_start", a4_hz=a4_hz, min_hz=min_hz, max_hz=max_hz)
        self.tuning = True
        self.tuner_a4_hz = a4_hz
        self.tuner_min_hz = min_hz
        self.tuner_max_hz = max_hz

    async def tuner_stop(self):
        self._check("tuner_stop")
        self.tuning = False

    async def play_tone(self, *, hz: float, instrument: str = "guitar", duration: float = 2.2):
        self._check("play_tone", hz=hz, instrument=instrument, duration=duration)
        self.playing_tone_hz = hz
        self.playing_tone_instrument = instrument

    async def stop_tone(self):
        self._check("stop_tone")
        self.playing_tone_hz = None
        self.playing_tone_instrument = None

    def emit_tuner(self, *, hz=None, midi=None, cents=None, clarity=0.94, rms=0.14):
        from ui.core_bridge import TunerEvent
        self.events.add(TunerEvent(hz=hz, midi=midi, cents=cents, clarity=clarity, rms=rms))

    def emit_tuner_stopped(self, reason="source_ended"):
        from ui.core_bridge import TunerStoppedEvent
        self.tuning = False
        self.events.add(TunerStoppedEvent(reason=reason))

    def dispose_sync(self):
        self.calls.append(("dispose", {}))

    # SongLibrary.reanalyse calls these through SyncEngine


def make_analysis():
    from chords.song import AnalysisResult, DetectedKey, TimedChord
    from chords.theory import Chord, MusicalKey
    names = ["G", "D", "Em", "C"] * 3
    chords = [TimedChord(start=i * 1.0, end=(i + 1) * 1.0, chord=Chord.parse(n)) for i, n in enumerate(names)]
    beats = [i * 0.25 for i in range(48)]
    return AnalysisResult(tempo_bpm=120.0, key=DetectedKey(key=MusicalKey.parse("G"), confidence=0.9), beats=beats,
                          downbeats=beats[::4], chords=chords)


class FakeAi:
    def __init__(self):
        self.cancelled = False
        self.calls = []
        #: the style the look-up answers (SongLookupResult.style)
        self.style = None

    def cancel(self):
        self.cancelled = True

    def lookup_song(self, title, artist="", **_kw):
        self.calls.append(("lookup", title, artist))
        from chords.formats import parse_sheet

        class R:
            style = self.style

            def to_song(self, title, artist):
                return parse_sheet("{title: %s}\n[G]One [D]two [Em]three [C]four" % title).copy_with(artist=artist)
        return R()


def make_services(engine=None, ai=None):
    from chords.library import SongLibrary
    from ui.services import ChordsServices
    from ui.settings_store import SettingsStore
    env = dict(os.environ)
    engine = engine or FakeEngine()
    opened = []

    def open_uri(u):
        opened.append(u)
        return True
    s = ChordsServices(settings=SettingsStore(env=env),
                       library=SongLibrary(os.path.join(env["XDG_DATA_HOME"], "omarchy-chords", "library")),
                       engine_factory=lambda: engine, ai=ai or FakeAi(),
                       read_look=lambda: {"colors": {}, "rounding": 8},
                       export_dir=os.path.join(env["HOME"], "Documents", "Chords"), open_uri=open_uri,
                       environment=env, ai_helper_states=lambda: [])
    s.opened = opened
    s.fake_engine = engine
    return s


def run(coro):
    return asyncio.run(coro)


async def settle(n: int = 20):
    for _ in range(n):
        await asyncio.sleep(0)


# --- broadway ----------------------------------------------------------------------------------------
_BROADWAY = None


def use_glib_policy(test_class) -> None:
    """GLib's asyncio policy for one test class (the window's tasks run on GTK's main context). A
    class cleanup puts the default policy back, so a module after it that uses ``asyncio.run`` works
    whatever order the modules run in (else: "Thread 'MainThread' already has a main context")."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from gi.events import GLibEventLoopPolicy
        asyncio.set_event_loop_policy(GLibEventLoopPolicy())
    test_class.addClassCleanup(restore_default_policy)


def restore_default_policy() -> None:
    """asyncio's default policy again (after a class or module that installed GLib's)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        asyncio.set_event_loop_policy(None)


def broadway_display() -> str | None:
    """A private gtk4-broadwayd on :9 (offscreen; never the user's desktop), or None."""
    global _BROADWAY
    if os.environ.get("GDK_BACKEND") == "broadway" and _BROADWAY is not None:
        return os.environ.get("BROADWAY_DISPLAY")
    exe = shutil.which("gtk4-broadwayd")
    if exe is None:
        return None
    runtime = tempfile.mkdtemp(prefix="chords-broadway-")
    env = dict(os.environ, XDG_RUNTIME_DIR=runtime)
    import socket
    number = None
    for n in range(9, 60):      # :9 when free (its web port 8080+n must be free too)
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("::", 8080 + n))
            except OSError:
                continue
        number = n
        break
    if number is None:
        return None
    try:
        _BROADWAY = subprocess.Popen([exe, f":{number}"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    time.sleep(0.4)
    if _BROADWAY.poll() is not None:
        return None
    os.environ["GDK_BACKEND"] = "broadway"
    os.environ["BROADWAY_DISPLAY"] = f":{number}"
    os.environ.pop("WAYLAND_DISPLAY", None)
    os.environ.pop("DISPLAY", None)
    os.environ["CHORDS_BROADWAY_RUNTIME"] = runtime
    saved = os.environ.get("XDG_RUNTIME_DIR")
    os.environ["XDG_RUNTIME_DIR"] = runtime
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk, Gtk  # noqa: F401 - importing Gtk opens the display
        if Gdk.Display.get_default() is None:
            return None
    finally:
        if saved is None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
        else:
            os.environ["XDG_RUNTIME_DIR"] = saved
    import atexit
    atexit.register(_BROADWAY.terminate)
    return f":{number}"
