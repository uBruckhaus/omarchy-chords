"""A sidebar (like Maprisma Settings') and the page. The whole window takes dropped files and links;
Ctrl+V outside a text field pastes a YouTube link (import) or a chord sheet (editor). Port of
home.dart: ChordsHome (pages, Esc/back chain, start words, paste, drop), the in-window dialogs
(TextDialog, askText) and the notices (snack bars)."""
from __future__ import annotations

import os
import re
import sys
from urllib.parse import unquote, urlsplit

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui import theme  # noqa: E402
from ui.app_look import (AppSpace, button, clear, guard_text_field, icon, label, offer_deadline,  # noqa: E402
                         read_stream_bounded)
from ui.appearance import toggled_appearance  # noqa: E402
from ui.core_bridge import tr, trf  # noqa: E402
from ui.labels import GEAR, SPARKLE  # noqa: E402

# The window's pages, in the sidebar's order (Section in home.dart).
SECTIONS = ("library", "sheet", "practice", "tuner", "rhythm", "askAi", "help", "settings")
# Ctrl+1 … Ctrl+8 open the pages in that order (the sidebar's tooltips say so).
PAGE_KEYS = {getattr(Gdk, f"KEY_{i + 1}"): s for i, s in enumerate(SECTIONS)}
PAGE_KEYS.update({getattr(Gdk, f"KEY_KP_{i + 1}"): s for i, s in enumerate(SECTIONS)})


def page_shortcut(s: str) -> str:
    return f"Ctrl+{SECTIONS.index(s) + 1}"


def open_audio_filter_patterns() -> list[str]:
    return sorted(f"*{e}" for e in core.SUPPORTED_AUDIO_EXTENSIONS)
MAX_SHEET_CHARS = 1024 * 1024
MAX_DROP_FILES = 64
MAX_FOREIGN_BYTES = MAX_SHEET_CHARS * 4 + 1      # one clipboard or drop offer (UTF-8: up to 4 bytes a character)
DROP_MIMES = ("text/uri-list", "text/plain;charset=utf-8", "UTF8_STRING", "text/plain")


def section_icon(s: str) -> str:
    return {
        "library": "folder-music-symbolic",
        "sheet": "x-office-document-symbolic",
        "practice": "media-playback-start-symbolic",
        "tuner": "audio-input-microphone-symbolic",
        "rhythm": "audio-x-generic-symbolic",
        "askAi": SPARKLE,
        "help": "help-about-symbolic",
        "settings": GEAR,
    }[s]


def section_name(s: str) -> str:
    return {
        "library": tr("Library"), "sheet": tr("Sheet"), "practice": tr("Practice"), "tuner": tr("Tuner"),
        "rhythm": tr("Rhythm"), "askAi": tr("Ask AI"), "help": tr("Help"), "settings": tr("Settings"),
    }[s]


def file_path(text: str) -> str | None:
    """A local path from a `file://` URI (also `file://localhost/…`); None when it is none."""
    try:
        u = urlsplit(text.strip())
    except ValueError:
        return None
    if u.scheme != "file" or (u.netloc and u.netloc != "localhost"):
        return None
    path = unquote(u.path)
    # a NUL (`%00`) can't be in a real path: refused here, not an exception further down
    return path if path.startswith("/") and "\x00" not in path else None


def parse_drop(text: str, mime: str) -> tuple[list[str], str | None]:
    """(files, text) of a drop read as `mime`: a text/uri-list gives local paths (file:// URIs) and web
    links (at most MAX_DROP_FILES, comment lines skipped); plain text stays text (capped)."""
    if mime != "text/uri-list":
        return [], text[:MAX_SHEET_CHARS + 1]
    files = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        path = file_path(line)
        if path:
            files.append(path)
        elif re.match(r"^https?://", line, re.I):
            files.append(line)
        if len(files) >= MAX_DROP_FILES:
            break
    return files, None


def is_typing(window: Gtk.Window | None) -> bool:
    """A text field has the keyboard."""
    if window is None:
        return False
    w = window.get_focus()
    while w is not None:
        if isinstance(w, (Gtk.Text, Gtk.TextView, Gtk.Entry, Gtk.SearchEntry, Gtk.SpinButton)):
            return True
        if isinstance(w, Gtk.Editable):
            return True
        w = w.get_parent()
    return False


class _Placeholder:
    """Stands in for a page whose module is not there (another part of the port)."""

    def __init__(self, title: str, on_back):
        from ui.app_look import window_header
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(window_header(title, on_back=on_back))
        msg = label(tr("This page is not available in this build."), "chords-dim", xalign=0.5)
        msg.set_vexpand(True)
        box.append(msg)
        self.widget = box


def _call(page, *names, args=()):
    for n in names:
        fn = getattr(page, n, None)
        if callable(fn):
            return fn(*args)
    return None


def _page_widget(page) -> Gtk.Widget:
    """Pages may either inherit directly from Gtk.Widget (e.g. RhythmPage) or wrap one as `.widget`."""
    return page if isinstance(page, Gtk.Widget) else page.widget


class Dialog:
    """An in-window dialog (AlertDialog): a backdrop over the window, a card with a title, a body and
    buttons. Esc cancels; `on_done(value)` gets None for Cancel."""

    def __init__(self, home: "ChordsHome", title: str, body: Gtk.Widget, actions: list, *, width: int = 420,
                 on_cancel=None, focus: Gtk.Widget | None = None):
        self.home = home
        self.on_cancel = on_cancel
        backdrop = Gtk.Box(halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, hexpand=True, vexpand=True)
        backdrop.add_css_class("chords-dialog-backdrop")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, halign=Gtk.Align.CENTER,
                       valign=Gtk.Align.CENTER, hexpand=True, vexpand=True,
                       accessible_role=Gtk.AccessibleRole.DIALOG)
        card.add_css_class("chords-dialog")
        card.set_size_request(min(width, 640), -1)
        card.append(label(title, "chords-dialog-title", wrap=True))
        card.append(body)
        row = Gtk.Box(spacing=AppSpace.sm, halign=Gtk.Align.END)
        for a in actions:
            row.append(a)
        card.append(row)
        backdrop.append(card)
        click = Gtk.GestureClick()
        click.connect("released", self._backdrop_click)
        backdrop.add_controller(click)
        self.card = card
        self.widget = backdrop
        self.focus = focus

    def _backdrop_click(self, gesture, _n, x, y):
        picked = self.widget.pick(x, y, Gtk.PickFlags.DEFAULT)
        while picked is not None and picked is not self.widget:
            if picked is self.card:
                return
            picked = picked.get_parent()
        self.cancel()

    def show(self):
        self.home.push_dialog(self)
        if self.focus is not None:
            GLib.idle_add(lambda: (self.focus.grab_focus(), GLib.SOURCE_REMOVE)[1])

    def close(self):
        self.home.pop_dialog(self)

    def cancel(self):
        self.close()
        if self.on_cancel is not None:
            self.on_cancel()


def ask_text(home: "ChordsHome", *, title: str, label_text: str, initial: str = "", hint: str | None = None,
             on_done) -> Dialog:
    """A small dialog asking for one line of text (tags); `on_done(text)` (not called on Cancel)."""
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
    body.append(label(label_text, "chords-dim chords-small"))
    entry = Gtk.Entry(text=initial)
    entry.set_max_length(2000)
    guard_text_field(entry)
    body.append(entry)
    if hint:
        body.append(label(hint, "chords-dim chords-tiny", wrap=True))
    dialog = None

    def save():
        dialog.close()
        on_done(entry.get_text())
    cancel = button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel())
    ok = button(tr("Save"), kind="filled", on_click=save)
    entry.connect("activate", lambda *_a: save())
    dialog = Dialog(home, title, body, [cancel, ok], focus=entry)
    dialog.entry = entry
    dialog.show()
    return dialog


AUTO_RAIL_WIDTH = 900      # below this window width the sidebar is an icon rail by itself


class _WidthBox(Gtk.Box):
    """A box that reports its width after layout (for the sidebar's automatic rail)."""

    def __init__(self, on_width, **kw):
        super().__init__(**kw)
        self._on_width = on_width
        self._last = -1

    def do_size_allocate(self, width, height, baseline):
        Gtk.Box.do_size_allocate(self, width, height, baseline)
        if width != self._last:
            self._last = width
            # not during the layout itself: the sidebar is rebuilt on the next main loop turn
            GLib.idle_add(lambda w=width: (self._on_width(w), GLib.SOURCE_REMOVE)[1])


class ChordsHome:
    def __init__(self, app, model):
        self.app = app
        self.model = model
        self.section = "library"
        self.pending_page: str | None = None
        self._launches = 0
        self._dialogs: list[Dialog] = []
        self._toast_timer = 0
        self._ask_prompt = None
        self._ask_category = None
        self.pages: dict = {}

        overlay = Gtk.Overlay()
        overlay.add_css_class("chords-root")
        row = _WidthBox(self._width_changed)
        overlay.set_child(row)
        self.sidebar = ChordsSidebar(self)
        row.append(self.sidebar.widget)
        stack = Gtk.Stack(hexpand=True, vexpand=True)
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_transition_duration(0 if os.environ.get("CHORDS_NO_ANIMATION") else 120)
        row.append(stack)
        self.stack = stack

        # the drop overlay
        drop = Gtk.Box(halign=Gtk.Align.FILL, valign=Gtk.Align.FILL, hexpand=True, vexpand=True)
        drop.add_css_class("chords-drop")
        drop_label = label(tr("Drop to import"), xalign=0.5)
        drop_label.set_hexpand(True)
        drop_label.set_valign(Gtk.Align.CENTER)
        drop.append(drop_label)
        drop.set_visible(False)
        drop.set_can_target(False)
        overlay.add_overlay(drop)
        self.drop_overlay = drop

        # the notices (snack bar)
        self.toast = self._build_toast()
        overlay.add_overlay(self.toast)
        self.overlay = overlay
        self.widget = overlay

        self._install_drop(overlay)
        right = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        right.connect("pressed", self._right_click)
        overlay.add_controller(right)

        model.add_listener(self._changed)
        model.on_open_page = self._on_open_page
        model.on_back = self.back
        model.on_ask_ai = self.open_ask_ai
        model.on_setting = app.set_setting
        model.notices.listen(self._show_notice)
        self._build_page("library")
        self.stack.set_visible_child_name("library")
        self.sidebar.refresh()

    def _width_changed(self, width: int) -> None:
        if width > 0:
            self.sidebar.set_narrow(width < AUTO_RAIL_WIDTH)

    # --- pages ---------------------------------------------------------------------------------
    def _build_page(self, s: str):
        page = self.pages.get(s)
        if page is not None:
            return page
        m = self.model
        try:
            if s == "library":
                from ui.library_page import LibraryPage
                page = LibraryPage(m, self)
            elif s == "sheet":
                from ui.sheet_page import SheetPage
                page = SheetPage(m, on_back=self.back, on_practice=lambda: self.open("practice"),
                                 on_ask_ai=self.open_ask_ai)
            elif s == "practice":
                from ui.practice_page import PracticePage
                page = PracticePage(m, on_back=self.back, on_setting=self.app.set_setting)
            elif s == "tuner":
                from ui.tuner_page import TunerPage
                page = TunerPage(m, self)
            elif s == "rhythm":
                from ui.rhythm_page import RhythmPage
                page = RhythmPage(m, on_back=self.back,
                                  on_ask_ai_rhythm=lambda: self.open_ask_ai(category="rhythm"))
            elif s == "askAi":
                from ui.ask_ai_page import AskAiPage
                page = AskAiPage(m, self)
            elif s == "help":
                from ui.help_page import HelpPage
                page = HelpPage(self)
            else:
                from ui.settings_page import ChordsSettingsPage
                page = ChordsSettingsPage(self)
        except ImportError as e:
            print(f"chords: page {s} is missing: {e}", file=sys.stderr)
            page = _Placeholder(section_name(s), self.back)
        self.pages[s] = page
        self.stack.add_named(_page_widget(page), s)
        return page

    def rebuild_pages(self) -> None:
        """Language changed: every page is made again in the new words."""
        for s, page in list(self.pages.items()):
            _call(page, "dispose")
            self.stack.remove(_page_widget(page))
        self.pages = {}
        self._build_page(self.section)
        self.stack.set_visible_child_name(self.section)
        self.sidebar.rebuild()

    def dispose_pages(self) -> None:
        """The window ends: every page lets go of the model and the theme (their listeners)."""
        for page in list(self.pages.values()):
            try:
                _call(page, "dispose")
            except Exception as e:  # noqa: BLE001
                print(f"chords: page dispose: {e!r}", file=sys.stderr)
        self.pages = {}

    @property
    def has_side_page(self) -> bool:
        """Esc's side page: anything but the library."""
        return self.section != "library"

    def page(self, s: str | None = None):
        return self.pages.get(s or self.section)

    def back(self) -> None:
        """Esc / Back: the editor closes first, then a chord preview, then back to the library."""
        m = self.model
        if self.section == "sheet" and m.editing:
            m.set_editing(False)
            return
        if self.section == "sheet" and m.preview_chord is not None:
            m.set_preview_chord(None)
            return
        if self.section == "practice" and m.practice is not None:
            m.practice.pause()
        self._show("sheet" if self.section == "practice" and m.has_song else "library")

    def _stop_rhythm(self) -> None:
        stop = getattr(self.model, "stop_rhythm_session", None)
        if not callable(stop):
            return
        import inspect
        res = stop()
        if inspect.isawaitable(res):
            from ui.model import spawn
            spawn(res)

    def reset_for_close(self) -> None:
        """The window hides (Esc on the library, the close button): the practice, tuner and rhythm stop."""
        for d in list(self._dialogs):
            d.cancel()
        for page in self.pages.values():
            _call(page, "reset_for_close", "on_hidden", "hidden")
        if self.model.editing:
            self.model.set_editing(False)
        if self.model.practice is not None:
            self.model.practice.hold()
        self._stop_rhythm()

    on_window_hidden = reset_for_close

    def on_window_shown(self) -> None:
        """The window comes back after a hide: the visible page wakes again (``reset_for_close``
        put the rhythm and tuner pages to sleep)."""
        _call(self.pages.get(self.section), "shown", "on_shown")

    def open(self, s: str) -> None:
        """A page; Sheet and Practice only with a song open (`--page sheet` without one stays put)."""
        if s in ("sheet", "practice") and not self.model.has_song:
            return
        if s == "askAi" and not self.model.ai_possible:
            s = "settings"
        if self.section == "practice" and s != "practice" and self.model.practice is not None:
            self.model.practice.pause()
        self._show(s)

    def _show(self, s: str) -> None:
        old = self.section
        page = self._build_page(s)
        if old != s:
            _call(self.pages.get(old), "hidden", "on_hidden")
            if old == "rhythm":
                self._stop_rhythm()
            elif old == "askAi" and s != "rhythm" and (
                    getattr(self.model, "rhythm_playing", False) or getattr(self.model, "rhythm_busy", False)):
                self._stop_rhythm()
        self.section = s
        self.stack.set_visible_child_name(s)
        _call(page, "shown", "on_shown")
        self.sidebar.refresh()
        self.app.page_changed()

    def open_ask_ai(self, prompt: str | None = None, category: str | None = None) -> None:
        if self.section == "practice" and self.model.practice is not None:
            self.model.practice.pause()
        self._ask_prompt, self._ask_category = prompt, category
        if not self.model.ai_possible:
            self.model.notice(tr("Ask AI is off. Turn it on in Settings › AI."))
            self._show("settings")
            return
        page = self._build_page("askAi")
        _call(page, "set_prompt", args=(prompt, category))
        self._show("askAi")

    def open_from_key(self, s: str) -> None:
        """Ctrl+1 … Ctrl+8: the page, or why it can't open."""
        if s in ("sheet", "practice") and not self.model.has_song:
            self.model.notice(tr("Open a song from the Library first."))
            return
        if s == "askAi":
            self.open_ask_ai()
            return
        self.open(s)

    def open_shortcuts(self) -> None:
        """Ctrl+? : the keyboard shortcuts (the Help page's card)."""
        self.open("help")
        page = self.pages.get("help")
        _call(page, "show_shortcuts")

    def choose_audio_file(self) -> None:
        """Open audio file… (Ctrl+O): the desktop's file chooser (portal), filtered to audio files and
        chord sheets; the chosen file is imported like a dropped one."""
        if self._dialogs:
            return
        if self.model.busy:
            self.model.notice(tr("An import is running; wait for it or cancel it."))
            return
        dialog = Gtk.FileDialog(title=tr("Open audio file"), modal=True)
        try:
            from gi.repository import Gio
            filters = Gio.ListStore.new(Gtk.FileFilter)
            audio = Gtk.FileFilter()
            audio.set_name(tr("Audio files"))
            for pattern in open_audio_filter_patterns():
                audio.add_pattern(pattern)
                audio.add_pattern(pattern.upper())
            audio.add_mime_type("audio/*")
            filters.append(audio)
            sheets = Gtk.FileFilter()
            sheets.set_name(tr("Chord sheets"))
            for ext in (".cho", ".chopro", ".chordpro", ".crd", ".pro", ".txt"):
                sheets.add_pattern(f"*{ext}")
            filters.append(sheets)
            rhythms = Gtk.FileFilter()
            rhythms.set_name(tr("Rhythm presets"))
            rhythms.add_pattern("*.rhythm.json")
            rhythms.add_pattern("*.json")
            filters.append(rhythms)
            dialog.set_filters(filters)
            dialog.set_default_filter(audio)
            music = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC)
            if music and os.path.isdir(music):
                dialog.set_initial_folder(Gio.File.new_for_path(music))
        except Exception as e:  # noqa: BLE001 - the dialog works without filters
            print(f"chords: file dialog filters: {e!r}", file=sys.stderr)

        def chosen(d, result):
            try:
                f = d.open_finish(result)
            except GLib.Error:
                return          # cancelled
            path = f.get_path() if f is not None else None
            if not path:
                self.model.notice(tr("That file can’t be opened from here."))
                return
            if self._try_import_rhythm_file(path):
                return
            self._show_progress_page()
            self.model.import_file(path)
        dialog.open(self.app.window, None, chosen)

    def _on_open_page(self, page: str) -> None:
        if page in ("settings", "rhythm"):
            self.open(page)
            return
        pending, self.pending_page = self.pending_page, None
        s = pending or (page if page in SECTIONS else None)
        if s is not None:
            self.open(s)

    def _changed(self) -> None:
        if not self.model.has_song and self.section in ("sheet", "practice"):
            self._show("library")
        self.sidebar.refresh()

    # --- start words -------------------------------------------------------------------------------
    def open_words(self, words: list[str]) -> None:
        """The words of a start: `--page <name>`, `--song <library id>`, `--last` (the song practised
        last), a file or a YouTube link."""
        m = self.model
        page = None
        song = None
        imports = []
        i = 0
        while i < len(words):
            w = words[i]
            if w == "--page" and i + 1 < len(words):
                page = words[i + 1] if words[i + 1] in SECTIONS else page
                i += 1
            elif w == "--song" and i + 1 < len(words):
                # a song of the library (an id it doesn't know does nothing)
                try:
                    song = words[i + 1] if m.library.get(words[i + 1]) is not None else song
                except Exception:  # noqa: BLE001 - an invalid id
                    pass
                i += 1
            elif w == "--last":
                song = song or self._last_song()
            elif core.extract_youtube_video_id(w) is not None:
                imports.append(lambda w=w: m.import_url(w))
            elif not w.startswith("-") and "\x00" not in w and os.path.isfile(file_path(w) or w):
                # a path, or a file:// URI (the launcher entry's %U, a file manager's "Open with")
                path = os.path.abspath(file_path(w) or w)
                # the same rule as drop / Ctrl+O / paste: a .rhythm.json or a .json rhythm file
                if self._try_import_rhythm_file(path):
                    return
                imports.append(lambda path=path: m.import_file(path))
            i += 1
        if not imports:
            if song is not None:
                # not while an import runs: it opens its own song when it ends
                if m.busy:
                    m.notice(tr("An import is running; wait for it or cancel it."))
                    return
                to = page or "sheet"
                if m.current_id == song:
                    self.open(to)
                    return

                from ui.model import opened as open_ok

                def opened(t, id_=song, to=to):
                    if open_ok(t, m, id_):
                        self.open(to)
                m.open(song).add_done_callback(opened)
                return
            if page is not None:
                if page == "practice" and not m.has_song:
                    last = self._last_song()
                    if last is not None and not m.busy:
                        from ui.model import opened as open_ok
                        m.open(last).add_done_callback(
                            lambda t, id_=last: self.open("practice") if open_ok(t, m, id_) else None)
                        return
                self.open(page)
            return
        if page is not None and page not in ("sheet", "practice"):
            self.open(page)
        # one import at a time (as a drop); another import running refuses it and keeps its page
        if m.busy:
            imports[0]()
            return
        if len(imports) > 1:
            m.notice(tr("One file at a time: the first one is imported."))
        self._launches += 1
        launch = self._launches
        self.pending_page = page if page in ("sheet", "practice") else None

        def done(_t):
            if self._launches == launch:
                self.pending_page = None
        imports[0]().add_done_callback(done)

    def _last_song(self) -> str | None:
        """The song practised last (else the newest)."""
        try:
            entries = self.model.library.list(sort=core.LibrarySort.last_played_desc)
        except Exception:  # noqa: BLE001
            return None
        return entries[0].id if entries else None

    # --- paste and drop ----------------------------------------------------------------------------
    # Whatever another program offers (clipboard, drop) is read through app_look.read_stream_bounded:
    # at most MAX_FOREIGN_BYTES and FOREIGN_READ_SECONDS, never GTK's own unbounded whole-value reads.
    def paste_from_clipboard(self) -> None:
        """Ctrl+V / Paste: the clipboard's text, bounded, then `take_text`."""
        display = Gdk.Display.get_default()
        if display is None:
            return
        clipboard = display.get_clipboard()
        formats = clipboard.get_formats()
        mimes = [m for m in ("text/uri-list", "text/plain;charset=utf-8", "UTF8_STRING", "text/plain")
                 if formats.contain_mime_type(m)]
        if not mimes:
            self.model.notice(tr("Nothing to paste: copy a YouTube link, audio file or chord sheet first."))
            return

        cancel, stop = offer_deadline()      # a clipboard owner that never answers: an error, not a hang

        def got(cb, result):
            stop()
            try:
                stream, _mime = cb.read_finish(result)
            except GLib.Error as e:
                self.model.notice(trf("Could not read the clipboard: {0}", [e.message]))
                return
            self._read_bounded(stream, MAX_FOREIGN_BYTES, self._pasted)
        clipboard.read_async(mimes[:1] if mimes[0] == "text/uri-list" else mimes, GLib.PRIORITY_DEFAULT, cancel, got)

    def _read_bounded(self, stream, limit: int, done) -> None:
        """`done(text)` with the stream's text, `done(None)` when it is longer than `limit`; a broken or
        stalled read is no text (never half of it: a cut link, a truncated sheet), only a notice."""
        def finished(data, problem):
            if data is not None:
                done(data.decode("utf-8", "replace"))
            elif problem == "too_long":
                done(None)
            else:
                self.model.notice(trf("Could not read the clipboard: {0}", [problem]))
        read_stream_bounded(stream, limit, finished)

    def _pasted(self, text: str | None) -> None:
        if text is None:
            self.model.notice(tr("That text is too long for a chord sheet."))
            return
        text = text.replace("\r\n", "\n").replace("\x00", "").strip()
        if not text:
            self.model.notice(tr("Nothing to paste: copy a YouTube link, audio file or chord sheet first."))
            return
        self.take_text(text)

    def _show_progress_page(self) -> None:
        if self.section != "library":
            self.open("library")

    def take_text(self, text: str):
        """A link imports, a chord sheet opens in the editor, a path (or a file manager's list of
        `file://` lines: the first one) imports that file."""
        m = self.model
        if len(text) > MAX_SHEET_CHARS:
            m.notice(tr("That text is too long for a chord sheet."))
            return None
        t = text.strip()
        if not t:
            m.notice(tr("Nothing to paste: copy a YouTube link, audio file or chord sheet first."))
            return None
        yt = core.find_youtube_url(t)
        if yt is not None:
            self._show_progress_page()
            return m.import_url(yt)
        lines = [l.strip() for l in t.split("\n") if l.strip() and not l.strip().startswith("#")]
        if lines and all(l.startswith("file:") for l in lines):
            paths = [p for p in (file_path(l) for l in lines) if p]
            if not paths:
                m.notice(tr("That file can’t be opened from here."))
                return None
            if self._try_import_rhythm_file(paths[0]):
                return None
            if len(paths) > 1:
                m.notice(tr("One file at a time: the first one is imported."))
            self._show_progress_page()
            return m.import_file(paths[0])
        if len(lines) == 1 and (t.startswith("/") or t.startswith("~/")):
            home = os.environ.get("HOME") or ""
            path = home + t[1:] if t.startswith("~/") and home else t
            if self._try_import_rhythm_file(path):
                return None
            self._show_progress_page()
            return m.import_file(path)
        if core.is_youtube_host_url(t):
            m.notice(tr("Could not import this YouTube link: it has no video ID. Copy the link of a single video, "
                        "not a playlist or channel."))
            return None
        if len(lines) == 1 and re.match(r"^https?://", t, re.I) and " " not in t:
            m.notice(tr("Only YouTube video links can be imported directly. Play it in your browser and press "
                        "Listen instead."))
            return None
        return m.import_text(t)

    def _install_drop(self, widget: Gtk.Widget) -> None:
        """Drops from other programs: an async target that reads the offer itself through
        `read_stream_bounded` (a Gtk.DropTarget with Gdk.FileList / str would let GTK read the whole
        offer with no limit or deadline). Only text/uri-list and plain text are taken."""
        formats = Gdk.ContentFormats.new(list(DROP_MIMES))
        target = Gtk.DropTargetAsync.new(formats, Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        target.connect("accept", self._drag_accept)
        target.connect("drag-enter", self._drag_enter)
        target.connect("drag-leave", lambda *_a: self.drop_overlay.set_visible(False))
        target.connect("drop", self._drop)
        widget.add_controller(target)

    @staticmethod
    def is_outside_drop(drop) -> bool:
        """Only drags from other programs import: a drag started in this window (a Practice lane being
        moved) has a Gdk.Drag of this process and is never "Drop to import"."""
        try:
            return drop is None or drop.get_drag() is None
        except Exception:  # noqa: BLE001
            return True

    @staticmethod
    def _drop_mimes(drop) -> list[str]:
        formats = drop.get_formats()
        return [m for m in DROP_MIMES if formats.contain_mime_type(m)]

    def _drag_accept(self, _target, drop) -> bool:
        if self._dialogs or not self.is_outside_drop(drop):
            return False
        return bool(self._drop_mimes(drop))

    def _drag_enter(self, _target, drop, _x, _y):
        if self._dialogs or not self.is_outside_drop(drop):
            return Gdk.DragAction(0)
        self.drop_overlay.set_visible(True)
        return Gdk.DragAction.COPY

    def _drop(self, _target, drop, _x, _y) -> bool:
        self.drop_overlay.set_visible(False)
        if self._dialogs or not self.is_outside_drop(drop):
            return False
        mimes = self._drop_mimes(drop)
        if not mimes:
            return False

        cancel, stop = offer_deadline()      # a drag source that never answers: a failed drop, not a hang

        def got(d, result):
            stop()
            try:
                stream, mime = d.read_finish(result)
            except GLib.Error:
                d.finish(Gdk.DragAction(0))
                self.dropped([], None)
                return

            def finished(data, _problem):
                d.finish(Gdk.DragAction.COPY if data is not None else Gdk.DragAction(0))
                if data is None:
                    self.dropped([], None)
                    return
                files, text = parse_drop(data.decode("utf-8", "replace"), mime)
                self.dropped(files, text)
            read_stream_bounded(stream, MAX_FOREIGN_BYTES, finished)
        drop.read_async(mimes, GLib.PRIORITY_DEFAULT, cancel, got)
        return True

    def _try_import_rhythm_file(self, path: str) -> bool:
        """If ``path`` is a ``.rhythm.json`` or ``.json`` rhythm preset/pack, read it safely
        (regular file, no symlink follow, 512 KiB cap), parse via ``parse_rhythm_import_json``,
        import into ``model.import_rhythm_presets``, select the first imported preset, and open
        the Rhythm page. Returns True when handled."""
        low = path.lower()
        if not (low.endswith(".rhythm.json") or low.endswith(".json")):
            return False
        limit = getattr(core, "MAX_RHYTHM_DOWNLOAD_BYTES", 512 * 1024)
        data = core.read_regular_bytes(path, max_bytes=limit, follow=False)
        try:
            # strict: a file with invalid UTF-8 is not a rhythm preset (no U+FFFD smuggled in)
            raw = "" if data is None else data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            if low.endswith(".rhythm.json"):
                self.model.notice(tr("That file is not a valid rhythm preset JSON."))
                return True
            return False
        if not raw.strip():
            if low.endswith(".rhythm.json"):
                try:
                    st = os.lstat(path)
                    if os.path.islink(path):
                        self.model.notice(tr("That file can’t be opened from here."))
                    elif st.st_size > limit:
                        self.model.notice(tr("That rhythm file is too large."))
                    else:
                        self.model.notice(tr("That file is not a valid rhythm preset JSON."))
                except OSError:
                    self.model.notice(tr("That file can’t be opened from here."))
                return True
            return False
        try:
            presets = core.parse_rhythm_import_json(raw, default_source=core.RhythmSource.FILE)
        except Exception:  # noqa: BLE001
            if low.endswith(".rhythm.json"):
                self.model.notice(tr("That file is not a valid rhythm preset JSON."))
                return True
            return False
        if not presets:
            return False
        # the library writes run off the GTK loop; the Rhythm page opens when they are done
        from ui.model import spawn
        model = self.model

        async def run():
            saved = await model.import_rhythm_presets_async(presets)
            if saved and not getattr(model, "_disposed", False):
                model.select_rhythm(saved[0], open_page=False)
                self.open("rhythm")
        spawn(run())
        return True

    def dropped(self, files: list[str], raw_text: str | None = None) -> None:
        """A drop: files import (the first one), links dragged from a browser go the way of a paste."""
        m = self.model
        is_web = re.compile(r"^https?://", re.I)
        web = [f.strip() for f in files if is_web.match(f.strip())]
        local = [f.strip() for f in files if f.strip() and not is_web.match(f.strip())]
        if not local and web:
            yt = next((y for y in (core.find_youtube_url(w) for w in web) if y), None)
            self.take_text(yt or web[0])
            return
        if local:
            if self._try_import_rhythm_file(local[0]):
                return
            # the note first, so a refusal (not audio, busy) is the message that stays
            if len(local) > 1:
                m.notice(tr("One file at a time: the first one is imported."))
            self._show_progress_page()
            m.import_file(local[0])
            return
        raw = (raw_text or "").strip()
        if raw:
            self.take_text(raw)
            return
        m.notice(tr("Nothing could be imported from that drop. Drop an audio file or YouTube link, or copy the link "
                    "and press Paste."))

    def _right_click(self, gesture, _n, x, y) -> None:
        """Right click anywhere on the Library (outside fields): Paste."""
        if self.section != "library" or self._dialogs:
            return
        picked = self.overlay.pick(x, y, Gtk.PickFlags.DEFAULT)
        w = picked
        while w is not None:
            if isinstance(w, (Gtk.Text, Gtk.TextView, Gtk.Entry)):
                return
            w = w.get_parent()
        from ui.app_look import popup_menu
        popup_menu(self.overlay, x, y, [(
            tr("Paste"), tr("YouTube link, file path or chord sheet (Ctrl+V)"), "edit-paste-symbolic",
            self.paste_from_clipboard, not self.model.busy)])

    # --- dialogs ------------------------------------------------------------------------------------
    def push_dialog(self, d: Dialog) -> None:
        self._dialogs.append(d)
        self.overlay.add_overlay(d.widget)

    def pop_dialog(self, d: Dialog) -> None:
        if d in self._dialogs:
            self._dialogs.remove(d)
            self.overlay.remove_overlay(d.widget)

    @property
    def dialog_open(self) -> bool:
        return bool(self._dialogs)

    def close_top_dialog(self) -> bool:
        if not self._dialogs:
            return False
        self._dialogs[-1].cancel()
        return True

    # --- notices --------------------------------------------------------------------------------------
    def _build_toast(self) -> Gtk.Revealer:
        rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP, halign=Gtk.Align.CENTER,
                           valign=Gtk.Align.END)
        box = Gtk.Box(spacing=AppSpace.sm)
        box.add_css_class("chords-toast")
        self.toast_label = label("", wrap=True, max_chars=70)
        self.toast_label.set_hexpand(True)
        box.append(self.toast_label)
        self.toast_action = button("", kind="text")
        self.toast_action.connect("clicked", lambda *_a: self._toast_act())
        box.append(self.toast_action)
        close = button(None, "window-close-symbolic", kind="icon", tooltip=tr("Close"),
                       on_click=self.hide_toast)
        box.append(close)
        rev.set_child(box)
        rev.set_reveal_child(False)
        rev.set_visible(False)
        self._toast_cb = None
        return rev

    def _show_notice(self, n) -> None:
        self.toast_label.set_label(n.text)
        self._toast_cb = n.on_action
        self.toast_action.set_visible(n.action is not None)
        if n.action is not None:
            from ui.app_look import set_button_label
            set_button_label(self.toast_action, n.action)
        self.toast.set_margin_bottom(60 if self.section == "practice" else 0)
        self.toast.set_visible(True)
        self.toast.set_reveal_child(True)
        if self._toast_timer:
            GLib.source_remove(self._toast_timer)
        self._toast_timer = GLib.timeout_add_seconds(7 if n.action is None else 12, self._toast_timeout)

    def _toast_timeout(self):
        self._toast_timer = 0
        self.hide_toast()
        return GLib.SOURCE_REMOVE

    def _toast_act(self) -> None:
        cb, self._toast_cb = self._toast_cb, None
        self.hide_toast()
        if cb is not None:
            cb()

    def hide_toast(self) -> None:
        if self._toast_timer:
            GLib.source_remove(self._toast_timer)
            self._toast_timer = 0
        self.toast.set_reveal_child(False)
        self.toast.set_visible(False)

    # --- keys ----------------------------------------------------------------------------------------
    def on_key(self, keyval: int, state: Gdk.ModifierType, window: Gtk.Window) -> bool:
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        alt = bool(state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK))
        typing = is_typing(window)
        if self._dialogs:
            if keyval == Gdk.KEY_Escape:
                return self.close_top_dialog()
            return False
        if ctrl and not alt:
            if keyval == Gdk.KEY_comma:
                self.open("settings")
                return True
            if keyval in (Gdk.KEY_l, Gdk.KEY_L):
                self.open("library")
                return True
            if keyval in (Gdk.KEY_v, Gdk.KEY_V) and not typing:
                self.paste_from_clipboard()
                return True
            if keyval in (Gdk.KEY_o, Gdk.KEY_O):
                self.choose_audio_file()
                return True
            if keyval in (Gdk.KEY_w, Gdk.KEY_W):
                self.app.hide_window()
                return True
            if keyval in (Gdk.KEY_question, Gdk.KEY_slash):
                self.open_shortcuts()
                return True
            page = PAGE_KEYS.get(keyval)
            if page is not None:
                self.open_from_key(page)
                return True
        if keyval == Gdk.KEY_F1 and not ctrl:
            self.open("help")
            return True
        if keyval == Gdk.KEY_Escape:
            page = self.page()
            if typing and self.section not in ("sheet",):
                window.set_focus(None)
                return True
            if _call(page, "handle_key", "on_key", args=(keyval, state)):
                return True
            if self.has_side_page:
                self.back()
                return True
            self.app.hide_window()
            return True
        if not typing:
            if _call(self.page(), "handle_key", "on_key", args=(keyval, state)):
                return True
        return False


class ChordsSidebar:
    """Maprisma Settings' sidebar: a rounded panel of entries; collapsed, an icon rail with the names
    as tooltips. The pages, then the light/dark button and Settings at the bottom."""

    WIDTH, RAIL_WIDTH = 220, 56

    def __init__(self, home: ChordsHome):
        self.home = home
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=False)
        self.widget.set_hexpand(False)      # its labels' hexpand must not widen it
        self.widget.add_css_class("chords-sidebar")
        self.entries: dict = {}
        self._long_pressed = False
        self.rebuild()

    @property
    def collapsed(self) -> bool:
        """The icon rail: chosen in the sidebar (saved), or by itself while the window is narrow
        (not saved; "Show the sidebar" opens it anyway until the window is wide again)."""
        if self.home.model.settings.get("sidebar_collapsed") is True:
            return True
        return self.narrow and not self.expanded_anyway

    narrow = False              # the window is narrower than AUTO_RAIL_WIDTH
    expanded_anyway = False     # … and the user opened the sidebar all the same

    def set_narrow(self, narrow: bool) -> None:
        if narrow == self.narrow:
            return
        before = self.collapsed
        self.narrow = narrow
        if not narrow:
            self.expanded_anyway = False
        if self.collapsed != before:
            self.rebuild()

    def _toggle_rail(self) -> None:
        saved = self.home.model.settings.get("sidebar_collapsed") is True
        if not saved and self.narrow:
            # the rail came by itself: open or close it for now, nothing saved
            self.expanded_anyway = not self.expanded_anyway
            self.rebuild()
            return
        self.home.app.set_setting("sidebar_collapsed", not saved)

    def rebuild(self) -> None:
        clear(self.widget)
        self.entries = {}
        rail = self.collapsed
        self.widget.set_size_request(self.RAIL_WIDTH if rail else self.WIDTH, -1)
        if rail:
            self.widget.add_css_class("chords-rail")
        else:
            self.widget.remove_css_class("chords-rail")
        self.toggle = self._entry("sidebar-show-symbolic", tr("Show the sidebar") if rail else tr("Collapse"),
                                  self._toggle_rail)
        self.widget.append(self.toggle)
        self.widget.append(Gtk.Separator())
        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        for s in ("library", "sheet", "practice", "tuner", "rhythm", "askAi"):
            e = self._entry(section_icon(s), section_name(s), lambda s=s: self._nav(s))
            self.entries[s] = e
            top.append(e)
        self.widget.append(top)
        self.widget.append(Gtk.Separator())
        self.appearance = self._entry("weather-clear-symbolic", "", self._toggle_appearance)
        press = Gtk.GestureLongPress()
        press.connect("pressed", self._long_press)
        self.appearance.add_controller(press)
        self.widget.append(self.appearance)
        for s in ("help", "settings"):
            e = self._entry(section_icon(s), section_name(s), lambda s=s: self._nav(s))
            self.entries[s] = e
            self.widget.append(e)
        self.refresh()

    def _entry(self, icon_name: str, text: str, on_click) -> Gtk.Button:
        b = Gtk.Button()
        b.add_css_class("chords-nav")
        # reachable with Tab (and Space/Enter), named for screen readers also as an icon rail
        b.set_focusable(True)
        b.update_property([Gtk.AccessibleProperty.LABEL], [text])
        box = Gtk.Box(spacing=AppSpace.sm)
        rail = self.collapsed
        img = icon(icon_name, 18 if rail else 16)
        box.append(img)
        name = label(text, "chords-nav-label", ellipsize=True)
        name.set_hexpand(True)
        detail = label("", "chords-nav-detail", ellipsize=True, max_chars=12)
        spin = Gtk.Spinner()
        b.base_tooltip = text
        if rail:
            box.set_halign(Gtk.Align.CENTER)
            b.set_tooltip_text(text)
        else:
            box.append(name)
            box.append(detail)
        box.append(spin)
        spin.set_visible(False)
        b.set_child(box)
        b.icon_widget, b.name_label, b.detail_label, b.spinner = img, name, detail, spin
        b.connect("clicked", lambda *_a: on_click())
        return b

    def _nav(self, s: str) -> None:
        self.home.open(s)

    def _long_press(self, *_a) -> None:
        # hold: follow the desktop
        self._long_pressed = True
        self.home.app.set_setting("appearance", "desktop")

    def _toggle_appearance(self) -> None:
        if self._long_pressed:
            self._long_pressed = False
            return
        self.home.app.set_setting("appearance", toggled_appearance(theme.is_dark()))

    def refresh(self) -> None:
        m = self.home.model
        rail = self.collapsed
        for s, e in self.entries.items():
            on = self.home.section == s
            if on:
                e.add_css_class("chords-nav-on")
            else:
                e.remove_css_class("chords-nav-on")
            enabled = m.has_song if s in ("sheet", "practice") else True
            # a disabled entry says why (a tooltip shows on an insensitive button too)
            e.set_sensitive(enabled)
            tip = f"{e.base_tooltip} ({page_shortcut(s)})" if enabled else tr("Open a song from the Library first.")
            if s == "sheet" and enabled and m.current is not None and m.current.title:
                tip = f"{m.current.title} ({page_shortcut(s)})"
            e.set_tooltip_text(tip)
        ask = self.entries.get("askAi")
        if ask is not None:
            ask.set_visible(m.ai_enabled)
        sheet = self.entries.get("sheet")
        if sheet is not None:
            title = m.current.title if (m.has_song and m.current is not None) else ""
            sheet.detail_label.set_label(title)
            sheet.detail_label.set_visible(bool(title) and not rail)
        lib = self.entries.get("library")
        if lib is not None:
            lib.spinner.set_visible(m.busy)
            lib.icon_widget.set_visible(not m.busy)
            if m.busy:
                lib.spinner.start()
            else:
                lib.spinner.stop()
        dark = theme.is_dark()
        appearance = m.settings.get("appearance") or "desktop"
        # the short name on the button, the long-press hint only in the tooltip (it was cut off)
        text = tr("Light mode") if dark else tr("Dark mode")
        tip = text if appearance == "desktop" else \
            (tr("Light mode (hold: follow the desktop)") if dark else tr("Dark mode (hold: follow the desktop)"))
        a = self.appearance
        box = a.get_child()
        new_icon = icon("weather-clear-symbolic" if dark else "weather-clear-night-symbolic", 18 if rail else 16)
        box.remove(a.icon_widget)
        box.prepend(new_icon)
        a.icon_widget = new_icon
        a.name_label.set_label(text)
        a.set_tooltip_text(tip)
        a.update_property([Gtk.AccessibleProperty.LABEL], [text])
