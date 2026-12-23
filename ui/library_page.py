"""The start page: one calm quick-add card (YouTube link, Ask AI, audio file drop, Listen, or a
pasted chord sheet) followed by the user's song library with search, sort, filters and one-click
Practice. Port of library_page.dart (SongRow, RenameDialog, PasteChordsDialog included)."""
from __future__ import annotations

import math
import os
import re
import shutil

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui.app_look import (AppSpace, guard_text_field, button, chip, clear, css, flow, flow_add, icon, label, menu_button,  # noqa: E402
                         rule, scrolled, set_button_label, spinner, window_footer)
from ui.core_bridge import naming_of, tr, trf  # noqa: E402
from ui.labels import (SPARKLE, duration_label, helper_destination, helper_forwarding, key_name, size_label,  # noqa: E402
                       source_icon, source_label, stage_label, style_label)
from ui import library_groups as groups_ui  # noqa: E402
from ui.rhythm_painter import RhythmMiniStripWidget  # noqa: E402

#: The search waits this long after the last key before the list filters (in memory).
SEARCH_DELAY_MS = 200
#: Song rows built at once; the rest follow in idle steps of this size (big libraries stay fast).
LAZY_ROWS = 40
_UNSET = object()

def dictation_command() -> str | None:
    """The dictation program the mic button drives (Superwhisper: `start` / `stop`; it types the text
    into the focused field itself). None: no mic button."""
    return shutil.which("superwhisper")


class MicButton:
    """Dictation into a field (maprisma_ui MicButton), shown only when a dictation command exists.
    Press: the field gets the keyboard and recording starts; press again: stop and insert."""

    def __init__(self, entry: Gtk.Widget, model=None):
        self.entry = entry
        self.model = model
        self.exe = dictation_command()
        self.recording = False
        self.widget = button(None, "audio-input-microphone-symbolic", kind="icon", tooltip=tr("Dictate"),
                             on_click=self.toggle)
        self.widget.set_visible(self.exe is not None)

    def _run(self, word: str) -> bool:
        import ui_util
        if ui_util.spawn_detached([self.exe, word]):
            return True
        if self.model is not None:
            self.model.notice(trf("Dictation is not available: {0}", [self.exe]))
        return False

    def toggle(self):
        if self.exe is None:
            return
        self.entry.grab_focus()
        if self.recording:
            self.recording = False
            self._run("stop")
        elif self._run("start"):
            self.recording = True
        self.widget.set_tooltip_text(tr("Stop and insert") if self.recording else tr("Dictate"))
        if self.recording:
            self.widget.add_css_class("chords-error")
        else:
            self.widget.remove_css_class("chords-error")


def _rhythm_source_label(source) -> str:
    val = getattr(source, "id", None) or getattr(source, "value", None) or str(source)
    return {
        "builtin": tr("Built-in"),
        "song": tr("From song"),
        "ai": tr("Ask AI"),
        "web": tr("Web"),
        "file": tr("File"),
        "custom": tr("Custom"),
    }.get(val, tr("Custom"))


def copy_name(name: str, suffix: str = " (Copy)") -> str:
    """``name`` with ``suffix``, the name shortened so the whole stays within MAX_RHYTHM_NAME_CHARS."""
    room = max(1, core.MAX_RHYTHM_NAME_CHARS - len(suffix))
    return f"{(name or '').strip()[:room].rstrip()}{suffix}"


def export_rhythm_file(folder: str, name: str, text: str) -> str:
    """Writes ``text`` as ``<name>.rhythm.json`` into ``folder`` (created 0700 when missing, never
    silently chmodded if existing; symlinks and group/world-writable directories are refused), as a
    new 0600 file via ``O_EXCL`` numbered " (2)" … " (999)"; returns the path written."""
    safe = core.safe_export_name(name or "", fallback="rhythm")
    data = text.encode("utf-8")
    dir_fd = core.open_export_folder(folder)
    try:
        for n in range(1, 1000):
            base = safe if n == 1 else f"{safe} ({n})"
            filename = f"{base}.rhythm.json"
            try:
                core.write_new_private_at(dir_fd, filename, data)
                return os.path.join(folder, filename)
            except FileExistsError:
                continue
        raise FileExistsError(17, "Too many existing rhythm export files", folder)
    finally:
        os.close(dir_fd)


def filter_rhythms(presets, *, query: str = "", source=None, favourites_only: bool = False) -> list:
    """In-memory search and source/favourite filtering for Library › Rhythms."""
    q = (query or "").strip().lower()
    out = []
    for p in presets:
        if favourites_only and not p.favourite:
            continue
        if source is not None and p.source != source:
            continue
        if q and not (
            q in p.name.lower()
            or q in (p.description or "").lower()
            or q in (p.style or "").lower()
            or q in p.time_signature_label.lower()
            or any(q in t.lower() for t in (p.tags or ()))
        ):
            continue
        out.append(p)
    return out


class LibraryPage:
    def __init__(self, model, home):
        self.model = model
        self.home = home
        self._packs_dialog = None
        self._sig = None
        self._lazy: list = []
        self._lazy_source = 0
        self.cards: list = []
        self._naming = None
        self.library_tab = "songs"      # "songs" | "rhythms"
        self._rhythm_source_filter = None
        self._rhythm_fav_only = False
        self.rhythm_rows: list = []
        self._ai_shown_helper = None
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("chords-page")

        # header: Library + one line + Help
        head = Gtk.Box(spacing=AppSpace.sm, margin_start=AppSpace.lg, margin_end=AppSpace.lg, margin_top=AppSpace.md,
                       margin_bottom=AppSpace.md)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        words.append(label(tr("Library"), "chords-title"))
        words.append(label(tr("Every song you import is kept here, ready to practise again."), "chords-dim chords-small",
                           ellipsize=True))
        head.append(words)
        root.append(head)
        root.append(rule())

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.lg, margin_start=AppSpace.lg,
                       margin_end=AppSpace.lg, margin_top=AppSpace.lg, margin_bottom=AppSpace.lg)
        # asked once: the app-launcher entry (nothing is written before "Add")
        self.launcher_ask = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.launcher_ask.set_visible(False)
        self._launcher_ask_shown = False
        body.append(self.launcher_ask)
        self.quick = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        css(self.quick, "chords-card chords-card-lg")
        body.append(self.quick)
        body.append(self._build_songs())
        self.scroll = scrolled(body)
        root.append(self.scroll)

        self.disk = label("", "chords-dim chords-small")
        root.append(window_footer(self.disk))
        self.widget = root

        self._build_quick_idle()
        model.add_listener(self.refresh)
        self.refresh()

    # --- the app-launcher question ----------------------------------------------------------------
    def _fill_launcher_ask(self):
        """Shown while Settings › Window › Show in the app launcher was never chosen (None); Add or
        Not now answers it for good (Settings can change it later)."""
        ask = self.model.settings.get("launcher_entry") is None
        if ask == self._launcher_ask_shown:
            return
        self._launcher_ask_shown = ask
        clear(self.launcher_ask)
        self.launcher_ask.set_visible(ask)
        if not ask:
            return
        card = Gtk.Box(spacing=AppSpace.md)
        css(card, "chords-card-accent")
        ic = icon("view-app-grid-symbolic", 18)
        ic.set_valign(Gtk.Align.START)
        ic.add_css_class("chords-accent")
        card.append(ic)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True)
        text.append(label(tr("Show Chords in the app launcher?"), "chords-strong", wrap=True))
        text.append(label(tr("Adds Chords to the app launcher and to “Open with” for audio files. You can remove it "
                             "in Settings › Window."), "chords-dim chords-small", wrap=True))
        actions = Gtk.Box(spacing=AppSpace.sm)
        self.launcher_add = button(tr("Add"), "list-add-symbolic", kind="tonal",
                                   on_click=lambda: self._answer_launcher(True))
        self.launcher_not_now = button(tr("Not now"), kind="text", on_click=lambda: self._answer_launcher(False))
        actions.append(self.launcher_add)
        actions.append(self.launcher_not_now)
        text.append(actions)
        card.append(text)
        self.launcher_ask.append(card)

    def _answer_launcher(self, add: bool):
        # set_setting saves it, syncs the entry (Add writes it; Not now has nothing to remove) and
        # refreshes the pages, which hides this card
        self.home.app.set_setting("launcher_entry", bool(add))

    # --- quick add -------------------------------------------------------------------------------
    def _build_quick_idle(self):
        q = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        top = Gtk.Box(spacing=AppSpace.md)
        badge = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        badge.add_css_class("chords-badge")
        badge.set_size_request(36, 36)
        ic = icon("folder-music-symbolic", 20)
        ic.set_halign(Gtk.Align.CENTER)
        ic.set_valign(Gtk.Align.CENTER)
        badge.set_hexpand(False)
        badge.append(ic)
        top.append(badge)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        words.append(label(tr("Drop an audio file or paste a YouTube link"), "chords-strong", wrap=True))
        words.append(label(tr("Drop an audio file or YouTube link anywhere, right-click to paste, listen to desktop "
                              "sound, or ask AI."), "chords-dim chords-small", wrap=True, lines=2))
        self.ai_hint = label("", "chords-dim chords-tiny", wrap=True)
        self.ai_hint.set_visible(False)
        top.append(words)
        q.append(top)

        line = Gtk.Box(spacing=AppSpace.sm)
        field_box = Gtk.Box(spacing=0, hexpand=True)
        self.ask_field = Gtk.Entry(hexpand=True)
        self.ask_field.set_max_length(2000)
        guard_text_field(self.ask_field)
        self.ask_field.connect("activate", lambda *_a: self._ask_or_import())
        self.ask_field.connect("changed", lambda *_a: self._field_changed())
        field_box.append(self.ask_field)
        self.mic = MicButton(self.ask_field, self.model)
        field_box.append(self.mic.widget)
        line.append(field_box)
        self.go = button(tr("Ask AI"), SPARKLE, kind="filled", on_click=self._go_clicked)
        line.append(self.go)
        q.append(line)
        q.append(self.ai_hint)

        actions = flow()
        self.open_btn = button(tr("Open audio file…"), "document-open-symbolic", kind="tonal",
                               tooltip=tr("Choose an audio file or chord sheet to import (Ctrl+O)"),
                               on_click=self.home.choose_audio_file)
        flow_add(actions, self.open_btn)
        self.paste_btn = button(tr("Paste"), "edit-paste-symbolic", kind="tonal",
                                tooltip=tr("Paste a YouTube link, audio file path or chord sheet (Ctrl+V)"),
                                on_click=self.home.paste_from_clipboard)
        flow_add(actions, self.paste_btn)
        self.listen_btn = button(tr("Listen"), "audio-speakers-symbolic", kind="outlined",
                                 tooltip=tr("Records what your desktop plays: start the song anywhere, e.g. in your "
                                            "browser."), on_click=lambda: self.model.start_listening())
        flow_add(actions, self.listen_btn)
        flow_add(actions, button(tr("Paste chords…"), "document-edit-symbolic", kind="outlined",
                                 on_click=self._paste_chords))
        q.append(actions)

        # "Keep a copy of dropped audio" is one setting: in Settings › Practice and export only
        self.idle_box = q
        self._field_changed()

    def _field_changed(self):
        text = self.ask_field.get_text()
        yt = core.find_youtube_url(text) is not None
        ai = self.model.ai_enabled
        self.ask_field.set_placeholder_text(
            tr("Paste a YouTube link, or type title and artist for Ask AI…") if ai else tr("Paste a YouTube link…"))
        # the star is the favourite's; Ask AI's sparkle is on the button
        self.ask_field.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY,
                                               "video-x-generic-symbolic" if yt or not ai else None)
        set_button_label(self.go, tr("Import") if yt or not ai else tr("Ask AI"),
                         "folder-download-symbolic" if yt or not ai else SPARKLE)
        self.go.set_sensitive(bool(text.strip()) and not self.model.busy)
        self._update_ai_hint(text)

    def _update_ai_hint(self, text: str | None = None) -> None:
        """Where pressing Ask AI sends the title, with the forwarding warning, right where it is pressed.
        Pins ``self._ai_shown_helper`` to the exact helper id actually rendered in ``self.ai_hint`` (None
        whenever empty, hidden, probing, or unavailable)."""
        if text is None:
            text = self.ask_field.get_text()
        words = text.strip()
        asking = bool(self.model.ai_enabled and words and not self._is_link(words))
        helper = self.model.ai_helper_in_use if asking else None
        missing = self.model.ai_helper_unavailable if asking else None
        shown_id = None
        if missing:
            self.ai_hint.set_label(trf("{0} is not available. Start it or choose another helper in Settings › AI.",
                                       [missing]))
            self.ai_hint.set_visible(True)
        elif isinstance(helper, dict) and isinstance(helper.get("id"), str):
            hint = trf("Ask AI sends the title to {0}. Enter only searches your library.", [helper_destination(helper)])
            self.ai_hint.set_label(f"{hint} {helper_forwarding(helper)}")
            self.ai_hint.set_visible(True)
            shown_id = helper["id"]
        else:
            self.ai_hint.set_label("")
            self.ai_hint.set_visible(False)
        self._ai_shown_helper = shown_id

    @staticmethod
    def _is_link(words: str) -> bool:
        return core.find_youtube_url(words) is not None or core.is_youtube_host_url(words) or \
            bool(re.match(r"^https?://", words, re.I))

    def _ask_or_import(self):
        """Enter in the quick-add field: a link imports; plain words only search the library. Asking the
        AI needs the Ask AI button (right above the destination and forwarding warning): Enter never
        sends anything to an AI, and its notice has no direct-send action."""
        words = self.ask_field.get_text().strip()
        if not words or self.model.busy:
            return
        if self._is_link(words):
            self._import_link(words)
            return
        self.search.set_text(words)        # search-changed sets the model's query
        self.model.set_query(words)
        if self.model.ai_enabled:
            # No "Ask AI" action on this toast (1.4.10): a send only happens from the Ask AI button
            # right above self.ai_hint (destination + forwarding warning).
            self.model.notice(tr("Enter searches your library. To look the song up, press Ask AI."))

    def _go_clicked(self):
        """The button: Import for a link, else Ask AI (an explicit click bound to the rendered helper)."""
        words = self.ask_field.get_text().strip()
        if not words or self.model.busy:
            return
        if self._is_link(words):
            self._import_link(words)
            return
        self._ask_ai(words, shown_helper=getattr(self, "_ai_shown_helper", None))

    def _import_link(self, words: str) -> None:
        # Smart input: YouTube links (and other URLs) go through take_text so valid YouTube links
        # import immediately and invalid URLs explain why.
        yt = core.find_youtube_url(words)
        if yt is not None:
            self.ask_field.set_text("")
            self.home.take_text(yt)
            return
        self.home.take_text(words)

    def _ask_ai(self, words: str, *, shown_helper=_UNSET) -> None:
        shown = getattr(self, "_ai_shown_helper", None) if shown_helper is _UNSET else shown_helper
        if not self.model.ai_enabled:
            self.model.notice(tr("Ask AI is off. Turn it on in Settings › AI."))
            return
        if self.model.busy:
            return
        self.model.ask_ai_for_song(words, shown_helper=shown)

    def _paste_chords(self):
        """A chord sheet pasted or typed: ChordPro or chords on their own line above the words."""
        from ui.home import Dialog
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        body.append(label(tr("ChordPro ([G]inline chords) or chords on their own line above the words, as on chord "
                             "websites."), "chords-small", wrap=True))
        frame = Gtk.Box()
        frame.add_css_class("chords-field-frame")
        view = Gtk.TextView(monospace=True, wrap_mode=Gtk.WrapMode.NONE, hexpand=True)
        from ui.home import MAX_FOREIGN_BYTES
        guard_text_field(view, paste_limit=MAX_FOREIGN_BYTES)
        view.add_css_class("chords-field")
        sw = scrolled(view, hscroll=True)
        sw.set_min_content_height(240)
        frame.append(sw)
        body.append(frame)
        dialog = None

        def ok():
            buf = view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            dialog.close()
            if text.strip():
                self.model.import_text(text)
        dialog = Dialog(self.home, tr("Paste chords"), body,
                        [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()),
                         button(tr("Open in the editor"), kind="filled", on_click=ok)], width=560, focus=view)
        dialog.show()

    def _build_recording(self, job) -> Gtk.Widget:
        """Listen: a live level meter, the time, Stop and Cancel."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        top = Gtk.Box(spacing=AppSpace.sm)
        dot = icon("media-record-symbolic", 18)
        dot.add_css_class("chords-error")
        top.append(dot)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        words.append(label(tr("Listening to the desktop’s sound"), "chords-strong"))
        words.append(label(tr("Start the song in your browser now."), "chords-dim chords-small", wrap=True))
        top.append(words)
        self.rec_time = label("", "chords-heading")
        top.append(self.rec_time)
        box.append(top)
        meter = Gtk.Box(spacing=AppSpace.sm)
        self.rec_icon = icon("audio-volume-high-symbolic", 18)
        meter.append(self.rec_icon)
        self.rec_level = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self.rec_level.add_css_class("chords-level")
        meter.append(self.rec_level)
        box.append(meter)
        self.rec_hint = label("", "chords-dim chords-small", wrap=True)
        box.append(self.rec_hint)
        row = Gtk.Box(spacing=AppSpace.sm, halign=Gtk.Align.END)
        row.append(button(tr("Cancel"), kind="outlined", on_click=lambda: self.model.cancel_import()))
        self.stop_btn = button(tr("Stop and find the chords"), "media-playback-stop-symbolic", kind="filled",
                               on_click=lambda: self.model.stop_listening())
        row.append(self.stop_btn)
        box.append(row)
        return box

    def _update_recording(self, job) -> None:
        level = 0.0 if job.silent or job.level <= 0 else max(0.0, min(1.0, 1 + math.log(job.level) / math.log(1000)))
        self.rec_level.set_fraction(level)
        if level > .92:
            self.rec_level.add_css_class("chords-loud")
        else:
            self.rec_level.remove_css_class("chords-loud")
        self.rec_time.set_label(f"{duration_label(job.seconds)} / {duration_label(float(self.model.max_import_seconds))}")
        self.rec_hint.set_label(tr("Silence: nothing is playing yet.") if job.silent
                                else tr("Recording stops by itself when the song is over."))
        self.rec_icon.set_from_icon_name("audio-volume-muted-symbolic" if job.silent else "audio-volume-high-symbolic")
        self.stop_btn.set_sensitive(job.started)

    def _build_progress(self, job) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        top = Gtk.Box(spacing=AppSpace.md)
        top.append(spinner(18))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self.prog_stage = label("", "chords-strong")
        words.append(self.prog_stage)
        self.prog_label = label("", "chords-dim chords-small", ellipsize=True)
        words.append(self.prog_label)
        top.append(words)
        cancel = button(tr("Cancel"), kind="outlined", on_click=lambda: self.model.cancel_import())
        cancel.set_valign(Gtk.Align.CENTER)
        top.append(cancel)
        box.append(top)
        self.prog_bar = Gtk.ProgressBar()
        self.prog_bar.add_css_class("chords-progress")
        box.append(self.prog_bar)
        self._pulse = 0
        return box

    def _update_progress(self, job) -> None:
        self.prog_stage.set_label(stage_label(job.stage))
        self.prog_label.set_label(job.label)
        if job.fraction is None:
            if not self._pulse:
                self._pulse = GLib.timeout_add(120, self._pulse_tick)
        else:
            self._stop_pulse()
            self.prog_bar.set_fraction(job.fraction)

    def _pulse_tick(self):
        if self.model.job is None or self.model.job.fraction is not None:
            self._pulse = 0
            return GLib.SOURCE_REMOVE
        self.prog_bar.pulse()
        return GLib.SOURCE_CONTINUE

    def _stop_pulse(self):
        if getattr(self, "_pulse", 0):
            GLib.source_remove(self._pulse)
            self._pulse = 0

    # --- songs & rhythms ---------------------------------------------------------------------------------
    def _build_songs(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
        head = Gtk.Box(spacing=AppSpace.sm)
        title = Gtk.Box(spacing=AppSpace.sm, hexpand=True)
        self.section_heading = label(tr("Your songs"), "chords-heading")
        title.append(self.section_heading)
        self.count = label("", "chords-count")
        self.count.set_valign(Gtk.Align.CENTER)
        title.append(self.count)
        tab_box = Gtk.Box(spacing=0)
        tab_box.add_css_class("linked")
        tab_box.set_valign(Gtk.Align.CENTER)
        self.tab_songs_btn = Gtk.ToggleButton(active=True)
        css(self.tab_songs_btn, "chords-pill toggle")
        self.tab_rhythms_btn = Gtk.ToggleButton(active=False)
        css(self.tab_rhythms_btn, "chords-pill toggle")
        self.tab_rhythms_btn.set_group(self.tab_songs_btn)
        self.tab_songs_btn.connect("toggled", lambda w: self._on_tab_toggled("songs") if w.get_active() else None)
        self.tab_rhythms_btn.connect("toggled", lambda w: self._on_tab_toggled("rhythms") if w.get_active() else None)
        tab_box.append(self.tab_songs_btn)
        tab_box.append(self.tab_rhythms_btn)
        self.tab_switcher = tab_box
        title.append(tab_box)
        head.append(title)
        self.search = Gtk.SearchEntry(placeholder_text=tr("Search title, artist, tags"))
        guard_text_field(self.search, max_chars=200)
        self.search.set_size_request(240, -1)
        self.search.set_max_width_chars(28)
        self.search.set_text(self.model.query)
        self.search.set_search_delay(SEARCH_DELAY_MS)   # typing settles before the list filters
        self.search.connect("search-changed", self._on_search_changed)
        self.search.connect("stop-search", self._on_search_stopped)
        head.append(self.search)
        self.sort_btn = menu_button(self._sort_entries, icon_name="view-sort-descending-symbolic", tooltip=tr("Sort"))
        head.append(self.sort_btn)
        box.append(head)
        # Artist / Style / Category / Group by (docs/library-groups.md)
        self.filters = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.filters)
        self.filter_bar = None
        self.chips = flow(AppSpace.xs)
        box.append(self.chips)
        # Rhythm controls (actions + source/favourite filters), visible on the Rhythms tab
        self.rhythm_controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        self.rhythm_actions = flow(AppSpace.xs)
        self.rhythm_chips = flow(AppSpace.xs)
        self.rhythm_controls.append(self.rhythm_actions)
        self.rhythm_controls.append(self.rhythm_chips)
        self.rhythm_controls.set_visible(False)
        box.append(self.rhythm_controls)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, margin_top=AppSpace.xs)
        box.append(self.list)
        return box

    def _on_search_changed(self, w) -> None:
        self.model.set_query(w.get_text())
        if self.library_tab == "rhythms":
            self.refresh()

    def _on_search_stopped(self, w) -> None:
        w.set_text("")
        self.model.set_query("")
        if self.library_tab == "rhythms":
            self.refresh()

    def _on_tab_toggled(self, tab: str) -> None:
        if tab != self.library_tab:
            self.library_tab = tab
            self.refresh()

    def set_library_tab(self, tab: str) -> None:
        if tab not in ("songs", "rhythms") or tab == self.library_tab:
            return
        self.library_tab = tab
        if tab == "songs" and not self.tab_songs_btn.get_active():
            self.tab_songs_btn.set_active(True)
        elif tab == "rhythms" and not self.tab_rhythms_btn.get_active():
            self.tab_rhythms_btn.set_active(True)
        self.refresh()

    def _sort_entries(self):
        s = core.LibrarySort
        cur = self.model.sort

        def mark(v):
            return "object-select-symbolic" if cur == v else "nf: "
        return [(tr("Newest first"), mark(s.added_desc), lambda: self.model.set_sort(s.added_desc)),
                (tr("By title"), mark(s.title_asc), lambda: self.model.set_sort(s.title_asc)),
                (tr("Last practised"), mark(s.last_played_desc), lambda: self.model.set_sort(s.last_played_desc))]

    def _fill_chips(self):
        """Only filters that can match: a source chip for kinds the library has (or the one chosen),
        Favourites when there is one; no row at all on an empty library."""
        m = self.model
        clear(self.chips)
        # the list the model read at its last scan (no disk scan per keystroke)
        everything = list(getattr(m, "all_entries", None) or [])
        kinds = {e.source.kind for e in everything}
        self.chips.set_visible(bool(everything))
        if any(e.favourite for e in everything) or m.favourites:
            flow_add(self.chips, chip(tr("Favourites"), "non-starred-symbolic", active=m.favourites,
                                      on_toggled=lambda on: m.set_filter(favourites=on)))
        for k in core.SourceKind:
            if k not in kinds and m.source != k:
                continue
            flow_add(self.chips, chip(source_label(k), source_icon(k), active=m.source == k,
                                      on_toggled=lambda on, k=k: m.set_filter(source=k) if on
                                      else m.set_filter(clear_source=True)))
        for t in sorted(m.all_tags):
            flow_add(self.chips, chip(t, "nf:\U000F04FC", active=m.tag == t,
                                      on_toggled=lambda on, t=t: m.set_filter(tag=t) if on else m.set_filter(clear_tag=True)))

    def _fill_filters(self):
        """The drop-downs, shown while the library has songs (or one of them still filters)."""
        m = self.model
        clear(self.filters)
        self.filter_bar = None
        if not (m.all_entries or m.filter_artist or m.filter_style or m.filter_category):
            self.filters.set_visible(False)
            return
        self.filter_bar = groups_ui.filter_bar(m, self.manage_categories)
        self.filters.append(self.filter_bar)
        self.filters.set_visible(True)

    def manage_categories(self):
        return groups_ui.manage_categories_dialog(self.home, self.model)

    def _make_row(self, e):
        return SongRow(self, e, self._naming).widget

    def _cancel_lazy(self):
        if getattr(self, "_lazy_source", 0):
            GLib.source_remove(self._lazy_source)
        self._lazy_source = 0
        self._lazy = []

    def _run_lazy(self, budget: int = LAZY_ROWS) -> bool:
        """Builds the next waiting rows (or group cards' rows) up to ``budget``; True while more wait."""
        spent = 0
        while self._lazy and spent < budget:
            spent += self._lazy.pop(0)() or 0
        return bool(self._lazy)

    def _lazy_tick(self):
        if self._run_lazy():
            return GLib.SOURCE_CONTINUE
        self._lazy_source = 0
        return GLib.SOURCE_REMOVE

    def finish_lazy(self) -> None:
        """Builds every waiting row now (tests, screenshots)."""
        while self._run_lazy(10 ** 9):
            pass
        self._cancel_lazy()

    def _drop_cards(self):
        """The group cards leave the page: their queued row builds are cancelled."""
        for card in self.cards:
            card.dispose()
        self.cards = []

    def _fill_list(self):
        m = self.model
        self._cancel_lazy()
        self._drop_cards()
        clear(self.list)
        entries = m.entries
        filtering = m.filtering
        if not entries:
            empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
            empty.add_css_class("chords-card-empty")
            ic = icon("folder-music-symbolic", 32)
            ic.add_css_class("chords-dim")
            empty.append(ic)
            empty.append(label(tr("No song matches.") if filtering else tr("No songs yet."), "chords-strong", xalign=0.5))
            empty.append(label(tr("Clear the search or the filters to see all songs.") if filtering else
                               tr("Drop an audio file above, paste a YouTube link or a chord sheet, or ask the AI."),
                               "chords-dim chords-small", xalign=0.5, wrap=True, justify_center=True))
            if not filtering:
                actions = Gtk.Box(spacing=AppSpace.sm)
                actions.set_halign(Gtk.Align.CENTER)
                actions.set_margin_top(AppSpace.sm)
                starter = button(
                    tr("Load starter song"), "media-playback-start-symbolic", kind="filled",
                    on_click=lambda: m.import_text(
                        "{title: Campfire Acoustic}\n"
                        "{artist: Starter Song}\n"
                        "{tempo: 96}\n"
                        "{key: G}\n"
                        "{start_of_verse: Verse 1}\n"
                        "[G]Four easy chords to [D]warm up your hands,\n"
                        "[Em]Smooth transitions and [C]steady rhythm bands.\n"
                        "{end_of_verse}\n"
                        "{start_of_chorus: Chorus}\n"
                        "[G]Strum along with the [D]Guitar Griffe line,\n"
                        "[Em]Capo or transpose [C]anytime.\n"
                        "{end_of_chorus}\n"
                    ),
                    sensitive=not m.busy,
                )
                starter.set_name("empty-starter-song")
                choose = button(tr("Choose a file"), "document-open-symbolic", kind="outlined",
                                tooltip=tr("Choose an audio file or chord sheet to import (Ctrl+O)"),
                                on_click=self.home.choose_audio_file, sensitive=not m.busy)
                actions.append(starter)
                actions.append(choose)
                empty.append(actions)
            self.list.append(empty)
            return
        self._naming = naming_of(m.settings.get("note_names"))
        if m.group_by == core.LibraryGroupBy.none:
            def add_row(e):
                self.list.append(self._make_row(e))
                return 1
            self._lazy = [lambda e=e: add_row(e) for e in entries]
        else:
            # every card's header at once (cheap); the rows of the open cards top first, lazily
            for g in m.groups:
                card = groups_ui.GroupCard(self, g, self._make_row, collapsed=m.is_group_collapsed(g))
                self.cards.append(card)
                self.list.append(card.widget)
            self._lazy = [card.build_body for card in self.cards if not card.collapsed]
        if self._run_lazy():
            self._lazy_source = GLib.idle_add(self._lazy_tick, priority=GLib.PRIORITY_LOW)

    def _fill_rhythm_controls(self):
        m = self.model
        clear(self.rhythm_actions)
        self.rhythm_open_btn = button(
            tr("Open Rhythm Practice"), "audio-x-generic-symbolic", kind="tonal",
            on_click=lambda: self.home.open("rhythm"),
        )
        flow_add(self.rhythm_actions, self.rhythm_open_btn)
        self.rhythm_ai_btn = button(
            tr("Create with Ask AI"), SPARKLE, kind="outlined",
            sensitive=m.ai_possible,
            on_click=lambda: self.home.open_ask_ai(category="rhythm"),
        )
        flow_add(self.rhythm_actions, self.rhythm_ai_btn)
        self.rhythm_packs_btn = button(
            tr("Web packs & import"), "folder-download-symbolic", kind="outlined",
            on_click=self._open_web_packs,
        )
        flow_add(self.rhythm_actions, self.rhythm_packs_btn)
        if getattr(m, "last_deleted_rhythm_name", None):
            self.rhythm_undo_btn = button(
                tr("Undo"), "edit-undo-symbolic", kind="text",
                tooltip=trf("Removed “{0}”.", [m.last_deleted_rhythm_name]),
                on_click=lambda: m.undo_delete_rhythm(),
            )
            flow_add(self.rhythm_actions, self.rhythm_undo_btn)
        else:
            self.rhythm_undo_btn = None

        clear(self.rhythm_chips)
        presets = m.rhythms
        sources_present = {p.source for p in presets}

        def set_fav(on: bool):
            self._rhythm_fav_only = bool(on)
            self.refresh()

        def set_src(on: bool, src):
            self._rhythm_source_filter = src if on else None
            self.refresh()

        flow_add(self.rhythm_chips, chip(
            tr("Favourites"), "non-starred-symbolic",
            active=self._rhythm_fav_only, on_toggled=set_fav,
        ))
        for src in core.RhythmSource:
            if src not in sources_present and self._rhythm_source_filter != src:
                continue
            flow_add(self.rhythm_chips, chip(
                _rhythm_source_label(src),
                active=self._rhythm_source_filter == src,
                on_toggled=lambda on, src=src: set_src(on, src),
            ))

    def _fill_rhythms(self):
        self._cancel_lazy()
        self._drop_cards()
        self.rhythm_rows = []
        clear(self.list)
        presets = filter_rhythms(
            self.model.rhythms,
            query=self.search.get_text(),
            source=self._rhythm_source_filter,
            favourites_only=self._rhythm_fav_only,
        )
        if not presets:
            empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
            empty.add_css_class("chords-card-empty")
            ic = icon("audio-x-generic-symbolic", 32)
            ic.add_css_class("chords-dim")
            empty.append(ic)
            empty.append(label(tr("No rhythm preset matches."), "chords-strong", xalign=0.5))
            self.list.append(empty)
            return
        for p in presets:
            row = RhythmRow(self, p)
            self.rhythm_rows.append(row)
            self.list.append(row.widget)

    def _open_web_packs(self) -> None:
        try:
            from ui.rhythm_page import show_web_rhythm_packs_dialog
        except ImportError:
            self.model.notice(tr("This page is not available in this build."))
            return
        if self._packs_dialog is not None:
            self._packs_dialog.present()
            return
        parent = self.home.app.window if getattr(self.home, "app", None) is not None else self.widget.get_root()
        win = show_web_rhythm_packs_dialog(parent, self.model)
        self._packs_dialog = win

        def gone(*_a):
            if self._packs_dialog is win:
                self._packs_dialog = None
            return False
        win.rhythm_dialog.on_closed = gone
        win.connect("destroy", gone)

    def _close_packs_dialog(self) -> None:
        win, self._packs_dialog = self._packs_dialog, None
        if win is not None:
            win.rhythm_dialog.close()

    def reset_for_close(self) -> None:
        """The window hides: the packs dialog doesn't float on alone."""
        self._close_packs_dialog()

    def open_rhythm(self, preset) -> None:
        self.model.select_rhythm(preset, open_page=True)
        if self.model.on_open_page is None and self.home is not None:
            self.home.open("rhythm")

    def duplicate_rhythm(self, preset) -> None:
        m = self.model
        try:
            dup = preset.copy_with(
                id=m.rhythm_library.generate_id(),
                name=copy_name(preset.name),
                source=core.RhythmSource.CUSTOM,
                clear_added_at=True,
            )
            saved = m.rhythm_library.save(dup)
        except Exception:  # noqa: BLE001
            m.notice(tr("Could not save the rhythm preset."))
            return
        m.reload_rhythms()
        m.notice(trf("Saved rhythm preset “{0}”.", [saved.name]))

    def export_rhythm(self, preset):
        """Library › Rhythms › Export JSON: the preset's JSON is made on the GTK loop, the file is
        written in the export worker (off the loop); a Task resolving to the path (or None)."""
        from ui.export_worker import finished, write_off_loop
        m = self.model

        def failed(_e=None):
            m.notice(tr("Could not export the rhythm preset."))
            return None
        try:
            folder, name, text = m.services.export_dir, preset.name, core.export_preset_json(preset)
        except Exception:  # noqa: BLE001
            return finished(failed())

        def saved(dest):
            m.notice(trf("Exported rhythm to {0}", [dest]))
            return dest
        return write_off_loop(lambda: export_rhythm_file(folder, name, text), saved, failed)

    def refresh(self):
        m = self.model
        job = m.job
        self._fill_launcher_ask()
        # the quick-add card: idle, progress or recording
        kind = None if job is None else ("rec" if job.listening else "prog")
        if kind != getattr(self, "_quick_kind", "none"):
            self._stop_pulse()
            clear(self.quick)
            if kind is None:
                self.quick.append(self.idle_box)
                self.quick.remove_css_class("chords-busy")
            else:
                self.quick.append(self._build_recording(job) if kind == "rec" else self._build_progress(job))
                self.quick.add_css_class("chords-busy")
            self._quick_kind = kind
        if kind == "rec":
            self._ai_shown_helper = None
            self._update_recording(job)
        elif kind == "prog":
            self._ai_shown_helper = None
            self._update_progress(job)
        else:
            self._field_changed()
            self.ask_field.set_sensitive(not m.busy)
            self.open_btn.set_sensitive(not m.busy)
        # the list only when it changed (progress ticks don't rebuild the rows)
        rhythms = getattr(m, "rhythms", ()) or ()
        # the steps too (frozen dataclasses compare by value): a step-only edit saved on the Rhythm
        # page refreshes its row and mini strip
        rhythm_sig = tuple((p.id, p.name, p.bpm, p.beats_per_bar, p.beat_unit, p.style, p.source, p.favourite,
                            p.subdivision, p.swing, p.bars, tuple(p.steps))
                           for p in rhythms)
        sig = (tuple((e.id, e.title, e.artist, e.favourite, tuple(e.tags), e.has_audio, e.duration_seconds, e.capo,
                      str(e.key), e.style, tuple(e.categories)) for e in m.entries), m.query, m.tag, m.source,
               m.favourites, tuple(sorted(m.all_tags)), m.settings.get("note_names"), m.busy,
               m.filter_artist, m.filter_style, m.filter_category, m.group_by,
               tuple((c.id, c.name, c.color) for c in m.categories),
               tuple((g.key, tuple(e.id for e in g.entries)) for g in m.groups),
               tuple((k, tuple((f.key, f.name, f.count) for f in v)) for k, v in sorted(m.facets.items())),
               self.library_tab, self._rhythm_source_filter, self._rhythm_fav_only,
               self.search.get_text(), rhythm_sig, getattr(m, "last_deleted_rhythm_name", None), m.ai_possible)
        if sig != self._sig:
            self._sig = sig
            n = len(m.entries)
            rn = len(rhythms)
            set_button_label(
                self.tab_songs_btn,
                tr("Songs") if n == 0 else f"{tr('Songs')} ({n})",
                "folder-music-symbolic", icon_size=15,
            )
            set_button_label(
                self.tab_rhythms_btn,
                f"{tr('Rhythms')} ({rn})",
                "audio-x-generic-symbolic", icon_size=15,
            )
            on_rhythms = self.library_tab == "rhythms"
            self.section_heading.set_label(tr("Rhythm presets") if on_rhythms else tr("Your songs"))
            self.search.set_placeholder_text(
                tr("Search rhythm, meter, style") if on_rhythms else tr("Search title, artist, tags")
            )
            self.sort_btn.set_visible(not on_rhythms)
            if on_rhythms:
                self.filters.set_visible(False)
                self.chips.set_visible(False)
                self.rhythm_controls.set_visible(True)
                self.count.set_visible(False)
                self._fill_rhythm_controls()
                self._fill_rhythms()
            else:
                self.rhythm_controls.set_visible(False)
                self.rhythm_rows = []
                self._fill_filters()
                self._fill_chips()
                self._fill_list()
                self.count.set_label(str(n))
                self.count.set_visible(n > 0)
            self.disk.set_label(trf("1 song · {0} on disk", [size_label(m.disk_usage)]) if n == 1
                                else trf("{0} songs · {1} on disk", [n, size_label(m.disk_usage)]))

    def shown(self):
        self.refresh()

    def dispose(self):
        self._close_packs_dialog()
        self._stop_pulse()
        self._cancel_lazy()
        self._drop_cards()
        self.model.remove_listener(self.refresh)

    # --- row actions -------------------------------------------------------------------------------------
    def open_song(self, id_: str, page: str):
        from ui.model import opened
        t = self.model.open(id_)
        # a song deleted from outside opens nothing (its row goes): no page then
        t.add_done_callback(lambda t: self.home.open(page) if opened(t, self.model, id_) else None)

    def action(self, e, action: str):
        m = self.model
        if action == "open":
            self.open_song(e.id, "sheet")
        elif action == "practice":
            self.open_song(e.id, "practice")
        elif action == "extract-rhythm":
            m.extract_rhythm_from_song(e.id, open_page=True)
        elif action == "open-video":
            url = (e.source.url or "").strip()
            if url:
                async def go():
                    if not await m._open_uri(url):
                        m.notice(tr("The browser could not be opened."))
                from ui.model import spawn
                spawn(go())
        elif action == "rename":
            self._rename(e)
        elif action == "tags":
            from ui.home import ask_text
            ask_text(self.home, title=tr("Tags"), label_text=tr("Tags, separated by commas"), initial=", ".join(e.tags),
                     hint=tr("For example: campfire, easy, to learn"), on_done=lambda t: m.set_tags(e.id, t.split(",")))
        elif action == "style":
            groups_ui.style_dialog(self.home, e.style, lambda st: m.set_style(e.id, st))
        elif action == "categories":
            groups_ui.categories_dialog(self.home, m, e.categories, lambda ids: m.set_categories(e.id, ids))
        elif action == "favourite":
            m.toggle_favourite(e.id)
        elif action == "reanalyse":
            self.find_again(e)
        elif action == "remove-audio":
            m.remove_audio(e.id)
        elif action == "export":
            from ui.model import opened

            def done(t):
                # exported only when the song really opened (never the one open before, or a
                # deleted song's sheet still in memory)
                if not opened(t, m, e.id):
                    return
                try:
                    from ui.pdf_export import export_sheet
                except ImportError:
                    m.notice(tr("PDF export is not available in this build."))
                    return
                export_sheet(m, m.settings)
            m.open(e.id).add_done_callback(done)
        elif action == "export-notes":
            from ui.model import opened
            m.open(e.id).add_done_callback(lambda t: self.export_notes(e) if opened(t, m, e.id) else None)
        elif action == "delete":
            m.delete(e.id)

    def export_notes(self, e) -> None:
        """Export notes PDF… (U2's ui/notes_pdf): the song is open; pick an instrument with notes."""
        m = self.model
        try:
            from ui.notes_pdf import export_notes_pdf, notes_instruments
            insts = notes_instruments(m)
        except ImportError:
            m.notice(tr("PDF export is not available in this build."))
            return
        except Exception as x:  # noqa: BLE001
            m.notice(trf("The PDF could not be saved: {0}", [x]))
            return
        if not insts:
            m.notice(tr("No notes found for this instrument."))
            return
        from ui.home import Dialog
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        body.append(label(tr("Notes of"), "chords-dim chords-small"))
        dialog = None

        def pick(inst):
            dialog.close()
            export_notes_pdf(m, inst, m.settings)
        for inst, name in insts:
            b = button(name, kind="text", on_click=lambda inst=inst: pick(inst))
            b.set_halign(Gtk.Align.START)
            body.append(b)
        dialog = Dialog(self.home, tr("Export notes PDF…"), body,
                        [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel())], width=360)
        dialog.show()

    def find_again(self, e) -> None:
        """Find the chords again: a sheet edited by hand is not replaced without asking."""
        m = self.model
        if not m.sheet_edited(e.id):
            m.reanalyse(e.id)
            return
        from ui.home import Dialog
        body = label(tr("This sheet was edited. Finding the chords again makes a new sheet from the recording. "
                        "Keep your sheet and only update the timing, key and solos, or replace it?"), wrap=True)
        dialog = None

        def run(keep: bool):
            dialog.close()
            m.reanalyse(e.id, keep_sheet=keep)
        dialog = Dialog(self.home, tr("Replace your edited chords?"), body,
                        [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()),
                         button(tr("Replace the sheet"), kind="outlined", on_click=lambda: run(False)),
                         button(tr("Keep my sheet"), kind="filled", on_click=lambda: run(True))], width=480)
        dialog.show()

    def _rename(self, e):
        from ui.home import Dialog
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        body.append(label(tr("Title"), "chords-dim chords-small"))
        title = Gtk.Entry(text=e.title)
        title.set_max_length(300)
        guard_text_field(title)
        body.append(title)
        body.append(label(tr("Artist"), "chords-dim chords-small"))
        artist = Gtk.Entry(text=e.artist)
        artist.set_max_length(300)
        guard_text_field(artist)
        body.append(artist)
        dialog = None

        def save():
            dialog.close()
            if title.get_text().strip():
                self.model.rename(e.id, title.get_text(), artist.get_text())
        artist.connect("activate", lambda *_a: save())
        title.connect("activate", lambda *_a: artist.grab_focus())
        dialog = Dialog(self.home, tr("Rename"), body, [button(tr("Cancel"), kind="text", on_click=lambda: dialog.cancel()),
                                                       button(tr("Save"), kind="filled", on_click=save)], focus=title)
        dialog.show()


class SongRow:
    """One saved song: tinted source badge, title, meta, one-click Practice, ★, menu."""

    def __init__(self, page: LibraryPage, e, naming):
        self.page = page
        facts = []
        if e.artist:
            facts.append(e.artist)
        if e.style:
            facts.append(style_label(e.style))
        if e.duration_seconds is not None:
            facts.append(duration_label(e.duration_seconds))
        if e.key is not None:
            facts.append(trf("Key {0}", [key_name(e.key, naming)]))
        if e.capo > 0:
            facts.append(trf("Capo {0}", [e.capo]))
        if e.has_audio:
            facts.append(tr("audio kept"))
        url = (e.source.url or "").strip()
        has_video = bool(re.match(r"^https?://", url))
        kind = e.source.kind.name

        row = Gtk.Box(spacing=AppSpace.md)
        css(row, "chords-card chords-card-pad")
        badge = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        badge.add_css_class("chords-badge")
        badge.add_css_class("chords-badge-lg")
        badge.set_size_request(40, 40)
        ic = icon(source_icon(e.source.kind), 22)
        ic.set_halign(Gtk.Align.CENTER)
        ic.set_valign(Gtk.Align.CENTER)
        badge.set_hexpand(False)
        badge.append(ic)
        badge.set_tooltip_text(source_label(e.source.kind))
        row.append(badge)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        words.append(label(e.title or tr("Untitled"), "chords-strong", ellipsize=True))
        # a title cut off in a narrow window can still be read in full
        words.set_tooltip_text(" — ".join(x for x in ((e.title or tr("Untitled")), e.artist) if x))
        if facts:
            words.append(label(" · ".join(facts), "chords-dim chords-small", ellipsize=True))
        # the song's categories that exist (unknown ids are not shown), then its tags
        cats = [c for c in (page.model.category_by_id(cid) for cid in e.categories) if c is not None] \
            if page.model is not None else []
        if e.tags or cats:
            tags = flow(AppSpace.xs)
            for c in cats:
                tag = Gtk.Box(spacing=4)
                tag.add_css_class("chords-cat-tag")
                tag.append(groups_ui.CategoryDot(c.color, 7))
                tag.append(label(c.name))
                flow_add(tags, tag)
            for t in e.tags:
                flow_add(tags, label(t, "chords-tag"))
            words.append(tags)
        row.append(words)
        practice = button(tr("Practice"), "media-playback-start-symbolic", kind="tonal",
                          on_click=lambda: page.open_song(e.id, "practice"))
        practice.set_valign(Gtk.Align.CENTER)
        row.append(practice)
        fav = button(None, "starred-symbolic" if e.favourite else "non-starred-symbolic", kind="icon",
                     tooltip=tr("Remove from favourites") if e.favourite else tr("Add to favourites"),
                     on_click=lambda: page.model.toggle_favourite(e.id))
        if e.favourite:
            fav.add_css_class("chords-fresh")
        fav.set_valign(Gtk.Align.CENTER)
        row.append(fav)

        can_reanalyse = e.has_audio or (kind == "youtube" and has_video) or \
            (kind == "file" and bool((e.source.original_path or "").strip()))

        def entries():
            a = page.action
            out = [(tr("Open sheet"), "x-office-document-symbolic", lambda: a(e, "open")),
                   (tr("Practice"), "media-playback-start-symbolic", lambda: a(e, "practice"))]
            if e.has_audio:
                out.append((tr("Extract rhythm preset"), "audio-x-generic-symbolic", lambda: a(e, "extract-rhythm")))
            if can_reanalyse:
                out.append((tr("Find the chords again"), "view-refresh-symbolic", lambda: a(e, "reanalyse")))
            if has_video:
                out.append((tr("Open original video"), "video-x-generic-symbolic", lambda: a(e, "open-video")))
            out.append(None)
            out += [(tr("Rename…"), "document-edit-symbolic", lambda: a(e, "rename")),
                    (tr("Tags…"), "nf:\U000F04FC", lambda: a(e, "tags")),
                    (tr("Style…"), "audio-x-generic-symbolic", lambda: a(e, "style")),
                    (tr("Categories…"), "nf:\U000F0316", lambda: a(e, "categories")),
                    (tr("Remove from favourites") if e.favourite else tr("Add to favourites"),
                     "starred-symbolic" if e.favourite else "non-starred-symbolic", lambda: a(e, "favourite"))]
            if e.has_audio:
                out.append((tr("Remove audio, keep sheet"), "audio-volume-muted-symbolic", lambda: a(e, "remove-audio")))
            out.append((tr("Export PDF and ChordPro"), "document-save-as-symbolic", lambda: a(e, "export")))
            if e.has_audio:
                out.append((tr("Export notes PDF…"), "audio-x-generic-symbolic", lambda: a(e, "export-notes")))
            out.append(None)
            out.append((tr("Delete"), "user-trash-symbolic", lambda: a(e, "delete"), "danger"))
            return out
        more = menu_button(entries, tooltip=tr("More"))
        more.set_valign(Gtk.Align.CENTER)
        row.append(more)

        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        row.add_controller(click)
        row.set_cursor_from_name("pointer")
        self.entry = e
        self.widget = row
        self.buttons = (practice, fav, more)

    def _clicked(self, gesture, n, x, y):
        picked = self.widget.pick(x, y, Gtk.PickFlags.DEFAULT)
        w = picked
        while w is not None and w is not self.widget:
            if isinstance(w, (Gtk.Button, Gtk.MenuButton)):
                return
            w = w.get_parent()
        self.page.open_song(self.entry.id, "sheet")


class RhythmRow:
    """One rhythm preset: time-signature badge, name, meta, mini groove strip, Practice, ★, menu."""

    def __init__(self, page: LibraryPage, preset):
        self.page = page
        self.preset = preset
        src_lbl = _rhythm_source_label(preset.source)
        meta = [f"{round(preset.bpm)} BPM"]
        if preset.style:
            meta.append(style_label(preset.style))
        meta.append(src_lbl)

        row = Gtk.Box(spacing=AppSpace.md)
        css(row, "chords-card chords-card-pad")
        badge = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        css(badge, "chords-badge chords-badge-lg")
        badge.set_size_request(44, 44)
        badge.set_hexpand(False)
        sig_lbl = label(preset.time_signature_label, "chords-accent chords-strong", xalign=0.5)
        sig_lbl.set_hexpand(True)
        sig_lbl.set_valign(Gtk.Align.CENTER)
        badge.append(sig_lbl)
        row.append(badge)

        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True, valign=Gtk.Align.CENTER)
        words.append(label(preset.name, "chords-strong", ellipsize=True))
        words.set_tooltip_text(preset.name)
        words.append(label(" · ".join(meta), "chords-dim chords-small", ellipsize=True))
        if preset.strum_summary:
            words.append(label(preset.strum_summary, "chords-dim chords-tiny chords-mono", ellipsize=True))
        strip = RhythmMiniStripWidget(width=180, height=18)
        strip.set_preset(preset)
        strip.set_halign(Gtk.Align.START)
        strip.set_margin_top(2)
        words.append(strip)
        row.append(words)

        practice = button(tr("Practice"), "media-playback-start-symbolic", kind="tonal",
                          on_click=lambda: page.open_rhythm(preset))
        practice.set_valign(Gtk.Align.CENTER)
        row.append(practice)

        fav = button(None, "starred-symbolic" if preset.favourite else "non-starred-symbolic", kind="icon",
                     tooltip=tr("Remove from favourites") if preset.favourite else tr("Add to favourites"),
                     on_click=lambda: page.model.toggle_rhythm_favourite(preset.id))
        if preset.favourite:
            fav.add_css_class("chords-fresh")
        fav.set_valign(Gtk.Align.CENTER)
        row.append(fav)

        def entries():
            out = [
                (tr("Practice"), "media-playback-start-symbolic", lambda: page.open_rhythm(preset)),
                (tr("Duplicate"), "edit-copy-symbolic", lambda: page.duplicate_rhythm(preset)),
                (tr("Export JSON"), "document-save-as-symbolic", lambda: page.export_rhythm(preset)),
            ]
            if not preset.is_built_in:
                out.append(None)
                out.append((tr("Delete"), "user-trash-symbolic",
                            lambda: page.model.delete_rhythm(preset.id), "danger"))
            return out

        more = menu_button(entries, tooltip=tr("More"))
        more.set_valign(Gtk.Align.CENTER)
        row.append(more)

        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        row.add_controller(click)
        row.set_cursor_from_name("pointer")
        self.strip = strip
        self.widget = row
        self.buttons = (practice, fav, more)

    def _clicked(self, gesture, n, x, y):
        picked = self.widget.pick(x, y, Gtk.PickFlags.DEFAULT)
        w = picked
        while w is not None and w is not self.widget:
            if isinstance(w, (Gtk.Button, Gtk.MenuButton)):
                return
            w = w.get_parent()
        self.page.open_rhythm(self.preset)
