"""Chords' window: one normal GTK 4 window (class org.omarchy.chords, tiled by Hyprland) in the
Omarchy theme's colours and corners (followed live), with the family's Esc, F12, Language, Corners,
Appearance and remembered size. Port of app.dart + window.dart + main.dart.

One long-lived process: closing the window hides it (an import goes on), `chords-toggle` sends
SIGUSR1 (toggle) after leaving the words of a second start (`--page …`, a file, a link) in the
private runtime directory. The window tells the bar icon whether it plays (chords-status.json).
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gtk  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parent.parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import pidfile  # noqa: E402
import screenshots  # noqa: E402
import ui_util  # noqa: E402
from chords.files import atomic_private_write  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui import theme  # noqa: E402
from ui.app_look import AppSpace, button, guard_text_field, label  # noqa: E402
from ui.core_bridge import tr, trf  # noqa: E402

APP_ID = "org.omarchy.chords"
DEFAULT_SIZE = (1100, 760)
MIN_SIZE = (360, 420)
SCRIPT = PLUGIN_DIR / "chords_app.py"
SHOW_GRACE_SECONDS = 1.0       # a toggle this soon after showing the window does not hide it
LOOK_COOLDOWN_SECONDS = 2.0    # focus changes re-read the desktop's look at most this often


def parse_window_size(v):
    if isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) and not isinstance(x, bool) and 0 < x <= 20000
                                                    for x in v):
        return v[0], v[1]
    return None


def configure_language(setting) -> None:
    core.configure_language(setting if setting and setting != "auto" else None)


class ChordsApp(Gtk.Application):
    def __init__(self, words: list[str] | None = None, services=None):
        app_id = os.environ.get("CHORDS_APP_ID") or APP_ID
        super().__init__(application_id=app_id, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.words = list(words or [])
        self._launcher_lock = threading.Lock()
        self._launcher_want: tuple[bool, bool] | None = None
        self._launcher_running = False
        self._launcher_thread: threading.Thread | None = None
        self.services = services
        self.model = None
        self.home = None
        self.window = None
        self.look: dict = {}
        self.provider = None
        self._theme_timer = 0
        self._shooting = False
        self._status = None
        self._status_timer = 0
        self._size_timer = 0
        self._signal_sources: list[int] = []
        self._shown_at = 0.0
        self._look_at = time.monotonic()      # do_activate has just read it
        self._look_busy = False
        self._look_again = False
        # the window lost the focus or hid since it last had it: an outside change to the library
        # (chords-core, Maprisma Chords) may be waiting (model.refresh_from_outside on return)
        self._away = False
        self.theme_monitor = None
        self.offscreen = os.environ.get("CHORDS_OFFSCREEN") == "1"

    # --- life cycle --------------------------------------------------------------------------------
    def do_activate(self):
        if self.window is not None:
            self.show_window()
            return
        from ui.model import ChordsModel
        from ui.services import ChordsServices
        if self.services is None:
            self.services = ChordsServices.start()
        settings = self.services.settings.read()
        configure_language(settings.get("language"))
        try:
            self.look = self.services.read_look()
        except Exception:  # noqa: BLE001 - the theme's defaults
            self.look = {}
        theme.update(self.look, settings)
        # before the pages: an entry an earlier version made counts as agreed (no question then)
        self.start_launcher_entry(settings)
        self.model = ChordsModel(self.services)
        self.build_window(settings)
        self.hold()
        if not self.offscreen or os.environ.get("CHORDS_SIGNALS") == "1":
            self.install_signals()
            # only now the PID is published (chords-toggle wrote it already; this is the same record,
            # written atomically): a SIGUSR1 from here on reaches on_signal
            try:
                pidfile.write()
            except OSError:
                pass
        if not self.offscreen:
            self.watch_theme()
        self.model.add_listener(self._model_changed)
        # an import that ends while the window is hidden (closed to the bar icon) tells the desktop
        self.model.on_import_finished = self._import_finished
        self.model.notices.listen(self._notice_while_hidden)
        self.model.refresh_ai_helpers()       # Ask AI turns on by itself when an agent or model server is ready
        page = os.environ.pop("CHORDS_PAGE", "")
        # words a toggle left while this window was still starting (its SIGUSR1 was ignored then)
        queued = pidfile.take_request() if self._signal_sources else []
        words = start_words(self.words, page, queued)
        if words:
            self.home.open_words(words)
        self.show_window()

    def install_signals(self) -> None:
        """SIGUSR1 (chords-toggle) and TERM/INT/HUP through GLib's signal source on the main loop: no
        Python signal handler, no polling timer; until here SIGUSR1 is ignored (chords_app.py)."""
        try:
            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix
            add = GLibUnix.signal_add
        except (ImportError, ValueError, AttributeError):
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                add = GLib.unix_signal_add
        for sig, cb in ((signal.SIGUSR1, self.on_signal), (signal.SIGTERM, self.quit_app),
                        (signal.SIGINT, self.quit_app), (signal.SIGHUP, self.quit_app)):
            self._signal_sources.append(add(GLib.PRIORITY_DEFAULT, int(sig), lambda cb=cb: (cb(), True)[1]))

    def do_shutdown(self):
        # first, before anything blocks or the signals go back to their default: the engine that runs
        # now is in the status (`left_engine`), so a kill at any later point leaves the bar icon green
        # while it lives; the final write below drops it only once `dispose_sync` reaped it
        if self.model is not None:
            try:
                self.write_status(engine_left=self.model.engine_process())
            except Exception:  # noqa: BLE001
                pass
        try:
            self.save_size()
        except Exception:  # noqa: BLE001
            pass
        for attr in ("_theme_timer", "_size_timer", "_status_timer", "_look_timer"):
            source = getattr(self, attr, 0)
            if source:
                GLib.source_remove(source)
                setattr(self, attr, 0)
        for source in self._signal_sources:
            GLib.source_remove(source)
        self._signal_sources = []
        # removing GLib's sources put these back to their default (end the process): a bar click or a
        # second TERM must not end the shutdown halfway, before the final status
        for sig in (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, signal.SIG_IGN)
            except (OSError, ValueError):
                pass
        if self.theme_monitor is not None:
            self.theme_monitor.cancel()
            self.theme_monitor = None
        if self.home is not None:
            self.home.dispose_pages()
        left = None
        if self.model is not None:
            self.model.dispose()       # quits the engine
            # an engine that did not end in time may still hold the microphone: the bar icon keeps
            # showing it in use while that process lives, never an idle status
            left = self.model.engine_left_running
        self.write_status(force_stop=True, engine_left=left)
        if not self.offscreen:
            try:
                pidfile.remove_if_own()
            except OSError:
                pass
        Gtk.Application.do_shutdown(self)

    def quit_app(self):
        self.quit()
        return GLib.SOURCE_REMOVE

    def build_window(self, settings: dict) -> None:
        gs = Gtk.Settings.get_default()
        if gs is not None:
            gs.set_property("gtk-enable-primary-paste", False)
        window = Gtk.ApplicationWindow(application=self)
        window.set_title(tr("Chords"))
        window.set_decorated(False)        # Hyprland tiles it; no GTK title bar
        add_icon_search_path()
        window.set_icon_name("com.maprisma.Chords")
        window.add_css_class("chords-window")
        size = parse_window_size(settings.get("window_size")) or DEFAULT_SIZE
        window.set_default_size(*size)
        window.set_size_request(*MIN_SIZE)
        window.connect("close-request", self._close_request)
        window.connect("notify::is-active", self._activated)
        # a text field made anywhere (now or later) gets the bounded paste before it can paste: every
        # field is guarded where it is made, this catches any that is not
        window.connect("notify::focus-widget", lambda w, _p: (
            guard_text_field(w.get_focus()) if isinstance(w.get_focus(), (Gtk.Text, Gtk.TextView)) else None))
        window.connect("notify::default-width", self._resized)
        window.connect("notify::default-height", self._resized)
        self.window = window
        from ui.home import ChordsHome
        self.home = ChordsHome(self, self.model)
        window.set_child(self.home.widget)
        keys = Gtk.EventControllerKey()
        # BUBBLE: the focused control gets its keys first (Space presses a focused button, ←/→ move
        # a slider, Esc closes an open drop-down or clears a search field); the page shortcuts get
        # what nothing else used
        keys.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        keys.connect("key-pressed", self._key)
        window.add_controller(keys)
        self.apply_css()

    def _close_request(self, *_a):
        # closing hides; an import or a recording goes on (the bar icon brings it back)
        self.hide_window()
        return True

    def show_window(self):
        was_hidden = not self.window.get_visible()
        if was_hidden:
            self._shown_at = time.monotonic()
        self.came_back()
        if self.offscreen:
            self.window.set_visible(True)
        else:
            self.reload_look()
            self.window.present()
        if was_hidden:
            # hide_window put the pages to sleep (reset_for_close); the visible one wakes again
            self.home.on_window_shown()

    def hide_window(self):
        if self.model is not None and self.model.tuner_mic_stuck:
            # a tuner stop was not confirmed and the engine did not exit: closing quits for real,
            # do_shutdown -> model.dispose() -> dispose_sync ends the engine (TERM, then KILL)
            self.quit_app()
            return
        self._away = True
        self.save_size()
        self.home.reset_for_close()
        self.window.set_visible(False)
        self.write_status()

    def on_signal(self):
        """SIGUSR1 from chords-toggle: open the words it left, else show/raise or hide. A second click
        right after the window came up (a double click on the bar icon) does not hide it again."""
        words = pidfile.take_request()
        if words:
            # a second start: the library as it is now (a song chords-core or Maprisma Chords just
            # added, e.g. for `--song`), then what its words say; not while an import holds it (it
            # reads the library when it ends)
            self._away = False
            if self.model is not None and not self.model.busy:
                self.model.refresh()
            self.show_window()
            self.home.open_words(words)
        elif self.window.is_visible() and self.window.is_active() \
                and time.monotonic() - self._shown_at > SHOW_GRACE_SECONDS:
            self.hide_window()
        else:
            self.show_window()
        return GLib.SOURCE_REMOVE

    # --- desktop notifications while hidden ------------------------------------------------------------
    @property
    def hidden(self) -> bool:
        return self.window is None or not self.window.get_visible()

    def _import_finished(self, title: str) -> None:
        if self.hidden:
            self.desktop_notice(trf("“{0}” is ready", [title or tr("Untitled")]),
                                tr("The chords are found. Click the bar icon to open Chords."))

    def _notice_while_hidden(self, n) -> None:
        """A notice nobody can see (an import failed, Listen stopped): a desktop notification."""
        if self.hidden and getattr(n, "text", ""):
            self.desktop_notice(tr("Chords"), n.text)

    def desktop_notice(self, title: str, body: str) -> None:
        if self.offscreen:
            log = os.environ.get("CHORDS_NOTIFY_LOG")
            if log:         # tests: written to a file instead of the desktop
                fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(json.dumps([title, body]) + "\n")
            return
        ui_util.notify(title, body)

    def page_changed(self):
        self._watch_practice()
        self.write_status()

    # --- keys -----------------------------------------------------------------------------------------
    def _key(self, _controller, keyval, _keycode, state):
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK
                        | Gdk.ModifierType.SUPER_MASK)
        if keyval == Gdk.KEY_F12 and not mods:
            if self.services.settings.read().get("screenshot_key") is False:
                return False
            self.take_screenshot()
            return True
        return self.home.on_key(keyval, state, self.window)

    # --- settings ---------------------------------------------------------------------------------------
    def set_setting(self, key: str, value) -> bool:
        """Settings › Language, Corners, F12 and the rest: saved, then shown at once. False when the
        setting could not be saved: the model's listeners still hear about it, so every selector
        (Settings, the Ask AI page's Helper, Practice) shows the stored value again."""
        # the launcher entry: "this is not Chords' own file" only when it was or becomes on (not for
        # the Library's "Not now", which has nothing to remove)
        was_on = key == "launcher_entry" and self.model.settings.get(key) is True
        try:
            self.services.settings.set(key, value)
        except Exception:  # noqa: BLE001
            self.model.notice(tr("Could not save the setting."))
            self.model.notify_listeners()
            return False
        if self.model is not None:
            self.model._settings_key = None
            self.model._settings_cache = None
        settings = self.services.settings.read()
        if key == "language":
            configure_language(settings.get("language"))
            self.window.set_title(tr("Chords"))
            # not inside the drop-down's own signal: the page it sits on is made again
            GLib.idle_add(lambda: (self.home.rebuild_pages(), GLib.SOURCE_REMOVE)[1])
        if key == "timeline_seconds" and isinstance(value, (int, float)):
            self.model.set_timeline_seconds(float(value), persist=False)
        if key == "timeline_beat" and isinstance(value, bool):
            self.model.set_beat_lane(value, persist=False)
        if key == "note_capture" and isinstance(value, str):
            self.model.on_note_capture_changed(value)
        if key == "practice_speed_range" and isinstance(value, str):
            self.model.on_practice_speed_range_changed(value)
        if key == "sidebar_collapsed":
            self.home.sidebar.rebuild()
        if key == "launcher_entry":
            self.sync_launcher_entry(value is True, force=value is True or was_on)
        if key in ("appearance", "skin", "corners"):
            if theme.update(None, settings):
                self.apply_css()
        self.home.sidebar.refresh()
        self.model.notify_listeners()
        return True

    # --- the app-launcher entry -------------------------------------------------------------------------
    def start_launcher_entry(self, settings: dict) -> None:
        """At start. The entry is opt-in (the Library asks once): True keeps it in sync, False and
        None (not asked yet) write nothing. An entry an earlier version made without asking (Chords'
        own marked file, setting still None) counts as agreed: the setting becomes True and the files
        stay as they are (neither rewritten nor removed), so its users are not asked again."""
        value = settings.get("launcher_entry")
        if value is True:
            self.sync_launcher_entry(True)
            return
        if value is not None or (self.offscreen and os.environ.get("CHORDS_LAUNCHER") != "1"):
            return
        from ui import launcher_entry
        try:
            if launcher_entry.managed_present():
                self.services.settings.set("launcher_entry", True)
        except Exception as e:  # noqa: BLE001 - then the Library simply asks
            print(f"chords: launcher entry: {e!r}", file=sys.stderr)

    def sync_launcher_entry(self, enabled: bool, force: bool = False) -> None:
        """Settings › Window › Show in the app launcher: the managed .desktop file and icon written,
        updated or removed on a worker thread (never on the GTK loop). One worker at a time: a
        wish made while it runs is queued, and only the newest one is carried out, so quick
        toggles always end at the last setting (never a put and a drop racing). Offscreen (tests)
        only with CHORDS_LAUNCHER=1, and then in the test's own HOME."""
        if self.offscreen and os.environ.get("CHORDS_LAUNCHER") != "1":
            return
        with self._launcher_lock:
            old = self._launcher_want
            self._launcher_want = (bool(enabled), bool(force) or bool(old and old[1]))
            if self._launcher_running:
                return
            self._launcher_running = True
            self._launcher_thread = threading.Thread(target=self._launcher_worker, name="chords-launcher",
                                                     daemon=True)
            self._launcher_thread.start()

    def _launcher_worker(self) -> None:
        from ui import launcher_entry
        while True:
            with self._launcher_lock:
                want = self._launcher_want
                self._launcher_want = None
                if want is None:
                    self._launcher_running = False
                    return
            enabled, force = want
            try:
                result = launcher_entry.sync(enabled, PLUGIN_DIR)
            except Exception as e:  # noqa: BLE001 - no entry is no reason to stop
                print(f"chords: launcher entry: {e!r}", file=sys.stderr)
                result = None
            if force and result is not None and result.get("desktop") == "skipped":
                GLib.idle_add(lambda: (self.model is not None and self.model.notice(tr(
                    "~/.local/share/applications/org.omarchy.chords.desktop is not Chords’ own file, so it was "
                    "left as it is.")), GLib.SOURCE_REMOVE)[1])

    def wait_launcher_entry(self, timeout: float = 5.0) -> bool:
        """Waits (tests) until the launcher worker has nothing left to do; True when idle."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._launcher_lock:
                thread, running = self._launcher_thread, self._launcher_running
            if not running:
                return True
            if thread is not None:
                thread.join(max(0.0, deadline - time.monotonic()))
        with self._launcher_lock:
            return not self._launcher_running

    # --- theme ----------------------------------------------------------------------------------------
    def apply_css(self) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_string(theme.css())
        if self.provider is not None:
            Gtk.StyleContext.remove_provider_for_display(display, self.provider)
        Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.provider = provider
        gs = Gtk.Settings.get_default()
        scheme = getattr(Gtk, "InterfaceColorScheme", None)
        if gs is not None and scheme is not None:
            gs.set_property("gtk-interface-color-scheme", scheme.DARK if theme.is_dark() else scheme.LIGHT)
        elif gs is not None:
            gs.set_property("gtk-application-prefer-dark-theme", theme.is_dark())
        if self.model is not None:
            self.model.notify_listeners()   # pages that draw redraw in the new colours

    def reload_look(self, force: bool = False) -> None:
        """The desktop's colours and corners again, read on a worker thread (theme files and `hyprctl`
        must not stop the window); on focus at most every LOOK_COOLDOWN seconds, a theme change always."""
        now = time.monotonic()
        if not force and now - self._look_at < LOOK_COOLDOWN_SECONDS:
            return
        if self._look_busy:
            self._look_again = True
            return
        self._look_at = now
        self._look_busy = True
        read = self.services.read_look

        def work():
            try:
                fresh = read()
            except Exception:  # noqa: BLE001 - the old look stays
                fresh = None
            GLib.idle_add(self._look_read, fresh)
        threading.Thread(target=work, name="chords-look", daemon=True).start()

    def _look_read(self, fresh):
        self._look_busy = False
        if fresh is not None and self.window is not None and self.model is not None and not self.model._disposed:
            self.apply_look(fresh)
        if self._look_again:
            self._look_again = False
            self.reload_look(force=True)
        return GLib.SOURCE_REMOVE

    def apply_look(self, fresh: dict) -> None:
        self.look = fresh
        if theme.update(fresh, self.services.settings.read()):
            self.apply_css()
            self.home.sidebar.refresh()

    def watch_theme(self) -> None:
        folder = Path.home() / ".local/state/omarchy/current"
        try:
            self.theme_monitor = Gio.File.new_for_path(str(folder)).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
        except GLib.Error:
            self.theme_monitor = None
            return
        self.theme_monitor.connect("changed", self._theme_changed)

    def _theme_changed(self, *_a):
        if self._theme_timer:
            GLib.source_remove(self._theme_timer)
        self._theme_timer = GLib.timeout_add(300, self._follow_theme)

    def _follow_theme(self):
        self._theme_timer = 0
        self.reload_look(force=True)
        return GLib.SOURCE_REMOVE

    def _activated(self, *_a):
        active = self.window.is_active()
        self.focus_changed(active)
        if active and not self.offscreen:
            self.reload_look()

    def focus_changed(self, active: bool) -> None:
        """notify::is-active: losing the focus marks the window away (a terminal with chords-core,
        Maprisma Chords may change the library meanwhile); getting it back reads the library again
        (throttled in the model)."""
        if not active:
            self._away = True
            return
        self.came_back()

    def came_back(self) -> None:
        """The window has the focus again or is shown again after it was away (hidden, unfocused):
        the model reads outside changes (at most once a second, never during an import)."""
        if not self._away:
            return
        self._away = False
        if self.model is not None:
            self.model.refresh_from_outside()

    # --- window size (rule 5a) ------------------------------------------------------------------------
    def _resized(self, *_a):
        if self._size_timer:
            GLib.source_remove(self._size_timer)
        self._size_timer = GLib.timeout_add(800, self._save_size_later)

    def _save_size_later(self):
        self._size_timer = 0
        self.save_size()
        return GLib.SOURCE_REMOVE

    def _free(self) -> bool:
        """Shown and neither maximized, fullscreen nor tiled."""
        w = self.window
        if w is None or not w.get_visible() or w.is_maximized() or w.is_fullscreen():
            return False
        surface = w.get_surface()
        if isinstance(surface, Gdk.Toplevel):
            st = surface.get_state()
            tiled = Gdk.ToplevelState.TILED | Gdk.ToplevelState.LEFT_TILED | Gdk.ToplevelState.RIGHT_TILED | \
                Gdk.ToplevelState.TOP_TILED | Gdk.ToplevelState.BOTTOM_TILED
            if st & tiled:
                return False
        return True

    def save_size(self) -> None:
        if self.offscreen or not self._free():
            return
        w, h = self.window.get_width(), self.window.get_height()
        if w <= 0 or h <= 0:
            return
        size = [int(w), int(h)]
        if self.services.settings.read().get("window_size") == size:
            return
        try:
            self.services.settings.set("window_size", size)
        except Exception:  # noqa: BLE001
            pass

    # --- the bar icon's status ---------------------------------------------------------------------------
    def _watch_practice(self) -> None:
        """Listen to the practice player the model has now (open_practice() makes one without telling
        the model's listeners): its play/pause turns the bar icon green."""
        p = self.model.practice if self.model is not None else None
        watched = getattr(self, "_watched_practice", None)
        if p is not watched:
            if watched is not None:
                watched.remove_listener(self._model_changed)
            if p is not None:
                p.add_listener(self._model_changed)
            self._watched_practice = p

    def _model_changed(self):
        self._watch_practice()
        if not self._status_timer:
            self._status_timer = GLib.timeout_add(250, self._status_later)

    def _status_later(self):
        self._status_timer = 0
        self.write_status()
        return GLib.SOURCE_REMOVE

    def write_status(self, force_stop: bool = False, engine_left: tuple[int, str] | None = None) -> None:
        """The bar icon's status. `force_stop` (the window ends) is the last write: nothing replaces it.
        `left_engine` names an engine process not confirmed gone, which may still hold the microphone:
        this window's (`engine_left`, at the end), else one a previous window left, carried over while
        it runs with its start time; the bar icon stays green while that process lives."""
        if getattr(self, "_status_final", False):
            return
        if force_stop:
            self._status_final = True
        if self.offscreen and not os.environ.get("CHORDS_STATUS_FILE"):
            return
        path = os.environ.get("CHORDS_STATUS_FILE") or pidfile.status_file()
        if not getattr(self, "_left_checked", False):
            # before the first write replaces it: what the last window left
            self._left_checked = True
            self._left_engine = pidfile.carried_left_engine(path) if path else None
        if engine_left:
            left = pidfile.left_engine_entry(*engine_left)
        else:
            left = self._left_engine = pidfile.alive_left_engine(getattr(self, "_left_engine", None))
        if not force_stop:
            self._watch_practice()
        m = self.model
        p = m.practice if m is not None else None
        status = {
            "running": not force_stop,
            "visible": bool(self.window and self.window.get_visible()) and not force_stop,
            "playing": bool((p and p.playing) or (m and getattr(m, "rhythm_playing", False))) and not force_stop,
            "busy": bool(m and m.busy) and not force_stop,
            "listening": bool(m and m.job and m.job.listening) and not force_stop,
            # the tuner's microphone is open, or may still be (a stop the engine did not confirm)
            "microphone": bool(m and m.microphone_active) and not force_stop,
            # shown in the bar icon's tooltip, a shell text item whose format the plugin cannot set:
            # no markup (a title from a file name, tag or YouTube could carry `<img src=…>`), no control
            # characters, capped
            "title": ui_util.plain_text(" ".join(((m.current.title if m and m.current else "") or "").split()), 160),
            # the bar icon checks /proc/<pid>/stat: a window that crashed never stays green
            "pid": os.getpid(),
            "starttime": pidfile.process_starttime(os.getpid()),
            "left_engine": left,
        }
        if status == self._status:
            return
        self._status = status
        if not path:
            return
        try:
            atomic_private_write(str(path), json.dumps(status) + "\n")
        except OSError:
            pass

    # --- F12 ------------------------------------------------------------------------------------------------
    def render_png(self) -> bytes:
        """The whole window as GTK draws it (dialogs included), as PNG."""
        w = self.window
        child = w.get_child()
        width, height = child.get_width(), child.get_height()
        if width <= 0 or height <= 0:
            raise ValueError(tr("The window drew nothing."))
        snap = Gtk.Snapshot()
        rect = Graphene.Rect()
        rect.init(0, 0, width, height)
        bg = Gdk.RGBA()
        bg.parse(theme.colors()["background"])
        snap.append_color(bg, rect)
        w.snapshot_child(child, snap)
        node = snap.to_node()
        if node is None:
            raise ValueError(tr("The window drew nothing."))
        # drawn with cairo (works with every GSK renderer, broadway included)
        import io
        import cairo
        scale = max(1, w.get_scale_factor())
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width * scale, height * scale)
        cr = cairo.Context(surface)
        cr.scale(scale, scale)
        node.draw(cr)
        surface.flush()
        out = io.BytesIO()
        surface.write_to_png(out)
        return out.getvalue()

    def take_screenshot(self) -> None:
        """F12: the window as it is, an open dialog included; blocked only while the "Screenshot saved"
        note of the last one is open (as app.dart)."""
        if self._shooting or not self.window.get_visible():
            return
        self._shooting = True
        try:
            png = self.render_png()
            path = screenshots.save_to_settings(png, self.services.settings.read())
        except Exception as e:  # noqa: BLE001
            self._shooting = False
            self.model.notice(trf("The screenshot could not be saved: {0}", [getattr(e, "strerror", None) or e]))
            return
        try:
            self.screenshot_note(path)
        except Exception:  # noqa: BLE001
            self._shooting = False
            raise

    def screenshot_note(self, path: Path) -> None:
        """"Screenshot saved": where, and a field for what is wrong (Done, Enter, Esc keep the text)."""
        from ui.home import Dialog
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        body.append(label(trf("Saved as {0}", [_home_short(str(path))]), wrap=True, selectable=True))
        entry = Gtk.Entry(placeholder_text=tr("What is wrong? (optional)"))
        entry.set_max_length(1000)
        guard_text_field(entry)
        body.append(entry)
        dialog = None

        def done():
            self._shooting = False
            if dialog in self.home._dialogs:
                dialog.close()
            try:
                screenshots.save_note(path, entry.get_text())
            except (OSError, ValueError) as e:
                self.model.notice(trf("The note could not be saved: {0}", [e]))

        def cancelled():
            self._shooting = False
            if entry.get_text().strip():
                try:
                    screenshots.save_note(path, entry.get_text())
                except (OSError, ValueError) as e:
                    self.model.notice(trf("The note could not be saved: {0}", [e]))
        folder = button(tr("Open folder"), kind="text", on_click=lambda: ui_util.open_folder(path.parent)
                        if hasattr(ui_util, "open_folder") else None)
        ok = button(tr("Done"), kind="filled", on_click=done)
        entry.connect("activate", lambda *_a: done())
        dialog = Dialog(self.home, tr("Screenshot saved"), body, [folder, ok], width=460, on_cancel=cancelled,
                        focus=entry)
        dialog.show()


def add_icon_search_path() -> None:
    """The plugin's icons folder in the icon theme's search path, so the window's icon name resolves
    without anything installed (the launcher's own copy is org.omarchy.chords)."""
    display = Gdk.Display.get_default()
    if display is None:
        return
    try:
        it = Gtk.IconTheme.get_for_display(display)
        folder = str(PLUGIN_DIR / "icons")
        if folder not in (it.get_search_path() or []):
            it.add_search_path(folder)
    except Exception as e:  # noqa: BLE001
        print(f"chords: icon search path: {e!r}", file=sys.stderr)


def _home_short(path: str) -> str:
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if home and path.startswith(home + os.sep) else path


def start_words(words, page: str = "", queued=()) -> list[str]:
    """The words the window opens with: its own argv, CHORDS_PAGE when no --page is given, then
    the words of toggles that came while it started, appended as they are. open_words reads left
    to right, so a later --page or --song wins (a de-duplicating merge once dropped the repeated
    "--page" and left its value as a stray word: the wrong page opened)."""
    out = list(words or [])
    if page and "--page" not in out:
        out += ["--page", page]
    return out + list(queued or [])


def main(argv: list[str]) -> int:
    """`chords_app.py [--page library|sheet|practice|tuner|rhythm|askAi|settings|help] [--song <id>] [--last] [file or link]`."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from gi.events import GLibEventLoopPolicy
    # as a context: on the way out the policy closes the loops it made and the old policy returns
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        policy = GLibEventLoopPolicy()
        policy.__enter__()
    try:
        app = ChordsApp(words=argv)
        return app.run([sys.argv[0]])
    finally:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            policy.__exit__(None, None, None)
