"""Settings: the family's Window section (Language, Appearance, Corners, App skin, F12), then chords
(left-handed diagrams with a preview, note names), practice and export (practice speed range, default
speed, timeline, note capture, paper, maximum import length, keep a copy), AI (on/off and the agent, through
plugin_ai) and About (Your data). Port of settings_page.dart. Explanations go into tooltips and a
dim line under the title, as the original's descriptions."""
from __future__ import annotations

import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui import theme  # noqa: E402
from ui.app_look import AppSpace, button, clear, dropdown, label, scrolled, section_card, spinner, window_header  # noqa: E402
from ui.core_bridge import tr, trf  # noqa: E402
from chords.settings import DEFAULT_SPEED_CHOICES  # noqa: E402
from ui.skin import APP_SKINS, SKIN_KEY, normalize_skin, skin_label  # noqa: E402
from ui.theme import ROUNDED_RADIUS, SLIGHT_RADIUS  # noqa: E402


def _row(title: str, control: Gtk.Widget, description: str | None = None) -> Gtk.Box:
    row = Gtk.Box(spacing=AppSpace.md, margin_top=AppSpace.xs, margin_bottom=AppSpace.xs)
    words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
    words.append(label(title, wrap=True))
    if description:
        words.append(label(description, "chords-dim chords-small", wrap=True))
        control.set_tooltip_text(description)
    row.append(words)
    control.set_valign(Gtk.Align.CENTER)
    row.append(control)
    return row


class ChordsSettingsPage:
    def __init__(self, home):
        self.home = home
        self.model = home.model
        self.ready = False
        self._disposed = False
        self.appearance_dd = None
        self.ai_helper_dd = None
        self.ai_refresh_btn = None
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("chords-page")
        root.append(window_header(tr("Settings"), on_back=home.back, back_tooltip=tr("Back (Esc)")))
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.lg, margin_start=AppSpace.lg,
                            margin_end=AppSpace.lg, margin_top=AppSpace.lg, margin_bottom=AppSpace.xl)
        clamp = Gtk.Box(halign=Gtk.Align.FILL)
        self.body.set_hexpand(True)
        clamp.append(self.body)
        root.append(scrolled(clamp))
        self.widget = root
        # what the model knows already (the window checked at start); a check still running is joined
        self._helpers = home.model.ai_helpers
        self._loading = False
        self.refresh()
        # no new check under a running Ask AI question (its helper list would change under it); a
        # check that already runs is still joined, and Refresh works again once the question ends
        if not self.model.ai_busy or getattr(self.model, "ai_helpers_loading", False):
            self._refresh_helpers()
        # the sidebar's light/dark button while Settings shows (app.set_setting tells the model's
        # listeners; the palette may not even change) and a new theme: Appearance follows at once
        self._theme_hook = self._sync_appearance
        self.model.add_listener(self._theme_hook)
        theme.on_change(self._theme_hook)

    def _sync_appearance(self) -> None:
        """The Appearance and AI helper rows show the saved choice (set elsewhere, e.g. the sidebar's
        light/dark button or the Ask AI page) without rebuilding the page."""
        if self._disposed:
            return
        dd = self.appearance_dd
        if dd is not None:
            want = self.model.settings.get("appearance") or "desktop"
            values = getattr(dd, "values", [])
            if want in values and dd.get_selected() != values.index(want):
                dd.ready = False
                try:
                    dd.set_selected(values.index(want))
                finally:
                    dd.ready = True
        refresh_btn = getattr(self, "ai_refresh_btn", None)
        if refresh_btn is not None:
            refresh_btn.set_sensitive(not self.model.ai_busy)     # not while a question runs
        ai_dd = self.ai_helper_dd
        if ai_dd is not None:
            ai_dd.set_sensitive(bool(getattr(self, "_ai_on", True)) and not self.model.ai_busy)
            want_ai = self.model.ai_helper_choice     # a legacy "shared" is Automatic
            ai_values = getattr(ai_dd, "values", [])
            if want_ai in ai_values and ai_dd.get_selected() != ai_values.index(want_ai):
                ai_dd.ready = False
                try:
                    ai_dd.set_selected(ai_values.index(want_ai))
                finally:
                    ai_dd.ready = True
            elif want_ai not in ai_values and not self._loading:
                self._helpers = self.model.ai_helpers
                self._fill_ai(self.model.settings)

    def shown(self) -> None:
        """Back on Settings: every row from the saved settings again (the sidebar's light/dark button,
        Practice's interval or the Ask AI page may have changed some), and the AI helpers as the model
        knows them now (a check still running is joined; the refresh button checks again)."""
        if not self._loading and self.model.ai_helpers is not None:
            self._helpers = self.model.ai_helpers
        self.refresh()
        if not self._loading and self.model.ai_helpers_loading:
            self._refresh_helpers()
        self._check_tagger()

    def _check_tagger(self) -> None:
        """Asks the engine once which instrument detection it runs (About shows it)."""
        if getattr(self.model, "instrument_tagger", None) is not None:
            return
        check = getattr(self.model, "check_tagger", None)
        if check is None:
            return
        task = check()

        def done(_t):
            GLib.idle_add(lambda: (self._tagger_done(), GLib.SOURCE_REMOVE)[1])
        if task is not None:
            task.add_done_callback(done)

    def _tagger_done(self) -> None:
        if self._disposed:
            return
        lab = getattr(self, "tagger_label", None)
        if lab is not None:
            lab.set_label(self.tagger_text())

    def set(self, key: str, value) -> None:
        if not self.ready:
            return
        if self.home.app.set_setting(key, value) is False:
            # not saved: every row from the stored settings again, so the drop-down (or switch) the
            # user just changed snaps back (not inside its own signal: the rows are made anew)
            GLib.idle_add(lambda: (not self._disposed and self.refresh(), GLib.SOURCE_REMOVE)[1])
            return
        if key == "ai_token_hint" and value:
            self.model.token_hint_closed = False
        # the speed range changes the Default speed choices (a wide one shows clamped under normal)
        if key in ("ai_enabled", "left_handed", "ai_token_hint", "practice_speed_range"):
            GLib.idle_add(lambda: (not self._disposed and self.refresh(), GLib.SOURCE_REMOVE)[1])

    def refresh(self) -> None:
        """(Re)fill every row from the saved settings."""
        self.ready = False
        s = self.model.settings
        clear(self.body)
        self.body.append(self._window(s))
        self.body.append(self._chords(s))
        self.body.append(self._practice(s))
        self.ai_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.body.append(self.ai_card)
        self._fill_ai(s)
        self.body.append(self._about())
        self.ready = True

    def _switch(self, key: str, value: bool) -> Gtk.Switch:
        sw = Gtk.Switch(active=value)
        sw.connect("notify::active", lambda w, _p: self.set(key, w.get_active()))
        return sw

    def _choice(self, key: str, choices, value) -> Gtk.DropDown:
        return dropdown(choices, value, lambda v: self.set(key, v))

    def _window(self, s) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        names = core.language_names
        system = names.get(core.system_language(), "English")
        box.append(_row(tr("Language"), self._choice(
            "language", [("auto", trf("System ({0})", [system]))] + list(names.items()), s.get("language") or "auto")))
        self.appearance_dd = self._choice(
            "appearance", [("desktop", tr("Follow the desktop")), ("light", tr("Light")), ("dark", tr("Dark"))],
            s.get("appearance") or "desktop")
        box.append(_row(tr("Appearance"), self.appearance_dd,
                        tr("Light and Dark keep the desktop’s accent colour and corners.")))
        box.append(_row(tr("Corners"), self._choice(
            "corners", [("desktop", tr("Like the desktop")), ("slight", trf("Slightly rounded ({0} px)", [SLIGHT_RADIUS])),
                        ("rounded", trf("Rounded ({0} px)", [ROUNDED_RADIUS])), ("square", tr("Square"))],
            s.get("corners") or "desktop")))
        box.append(_row(tr("App skin"), skin_dropdown(normalize_skin(s.get(SKIN_KEY)), lambda v: self.set(SKIN_KEY, v)),
            tr("Visual accent for cards and borders; Native keeps your desktop theme untouched.")))
        box.append(_row(tr("F12 saves a screenshot"), self._switch("screenshot_key", s.get("screenshot_key") is not False),
                        tr("A picture of this window goes to ~/Pictures/Chords; then you can add a note about what is "
                           "wrong, saved next to it.")))
        # on only once the user agreed (True); None (not asked yet) and False show off
        self.launcher_switch = self._switch("launcher_entry", s.get("launcher_entry") is True)
        box.append(_row(tr("Show in the app launcher"), self.launcher_switch,
                        tr("Chords in the app launcher, and “Open with Chords” for audio files. Off removes the "
                           "entry Chords made (~/.local/share/applications/org.omarchy.chords.desktop).")))
        return section_card(tr("Window"), box)

    def _chords(self, s) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        left = s.get("left_handed") is True
        box.append(_row(tr("Left-handed diagrams"), self._switch("left_handed", left),
                        tr("The strings mirrored: the low E string on the right.")))
        preview = Gtk.Box(spacing=AppSpace.md)
        try:
            from ui.chord_diagram import ChordDiagram
            for c in ("C", "F", "Bm"):
                d = ChordDiagram(core.Chord.parse(c), width=52, left_handed=left)
                preview.append(d if isinstance(d, Gtk.Widget) else d.widget)
        except Exception as e:  # noqa: BLE001 - no diagram: the names only
            print(f"chords: left-handed preview: {e!r}", file=sys.stderr)
            for c in ("C", "F", "Bm"):
                preview.append(label(c, "chords-chord"))
        box.append(_row(tr("Preview"), preview))
        box.append(_row(tr("Note names"), self._choice(
            "note_names", [("letters", tr("C D E F G A B")), ("solfege", tr("Do Re Mi Fa Sol La Si")),
                           ("german", tr("C D E F G A H (German)"))], s.get("note_names") or "letters")))
        return section_card(tr("Chords"), box)

    def _practice(self, s) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        rng = s.get("practice_speed_range") if s.get("practice_speed_range") in ("normal", "wide") else "normal"
        self.speed_range_dd = self._choice(
            "practice_speed_range", [("normal", tr("50–100 % (normal)")), ("wide", tr("40–120 % (wide)"))], rng)
        self.speed_range_dd.set_name("settings-practice-speed-range")
        box.append(_row(tr("Practice speed range"), self.speed_range_dd,
                        tr("Wider range: slower for hard passages, faster to push yourself. The pitch stays the same.")))
        speeds = DEFAULT_SPEED_CHOICES[rng]
        speed = s.get("default_speed") if s.get("default_speed") in DEFAULT_SPEED_CHOICES["wide"] else 100
        speed = min(max(speed, speeds[0]), speeds[-1])  # a 120 % set under "wide" shows 100 % under "normal"
        self.default_speed_dd = self._choice("default_speed", [(n, f"{n} %") for n in speeds], speed)
        self.default_speed_dd.set_name("settings-default-speed")
        box.append(_row(tr("Default speed"), self.default_speed_dd,
                        tr("Where Practice starts for a song you haven’t practised yet; slower keeps the pitch.")))
        box.append(_row(tr("Count-in"), self._switch("practice_count_in", s.get("practice_count_in") is True),
                        tr("Count one bar in before playing")))
        box.append(_row(tr("Timeline tooltips"), self._switch("timeline_tooltips", s.get("timeline_tooltips") is not False),
                        tr("Show “not playing here” hints with quick-jump times on quiet instrument lanes.")))
        self.beat_timeline_switch = self._switch("timeline_beat", s.get("timeline_beat") is not False)
        self.beat_timeline_switch.set_name("settings-timeline-beat")
        box.append(_row(tr("Beat timeline"), self.beat_timeline_switch,
                        tr("Show an optional beat lane in Practice with bar starts, beat numbers and off-beat markers.")))
        secs = s.get("timeline_seconds") if s.get("timeline_seconds") in (0, 2, 4, 8, 16) else 8
        box.append(_row(tr("Timeline interval"), self._choice(
            "timeline_seconds", [(0, tr("Live (0 s)"))] + [(n, trf("{0} s", [n])) for n in (2, 4, 8, 16)], secs),
            tr("Time span shown across the Practice timeline lanes (Live = 0 s).")))
        cap = s.get("note_capture") if s.get("note_capture") in ("standard", "high", "max") else "max"
        box.append(_row(tr("Note capture"), self._choice(
            "note_capture", [("max", tr("Max")), ("high", tr("High")), ("standard", tr("Standard"))], cap),
            tr("How densely melody and solo notes are detected. Max catches fast runs and quieter notes in dense mixes.")))
        box.append(_row(tr("Paper size"), self._choice("paper", [("a4", "A4"), ("letter", tr("Letter"))],
                                                       s.get("paper") or "a4")))
        choices = list(core.MAX_IMPORT_MINUTE_CHOICES)
        mins = s.get("max_import_minutes") if s.get("max_import_minutes") in choices else core.DEFAULT_MAX_IMPORT_MINUTES
        box.append(_row(tr("Maximum import length"), self._choice(
            "max_import_minutes", [(m, trf("{0} min", [m])) for m in choices], mins),
            tr("Longest audio file, YouTube video or Listen recording to import.")))
        box.append(_row(tr("Keep a copy of dropped audio"), self._switch("keep_audio", s.get("keep_audio") is not False),
                        tr("The library keeps the file so Practice and “Find the chords again” work after the original "
                           "is moved. YouTube audio is always kept.")))
        return section_card(tr("Practice and export"), box)

    # --- AI ----------------------------------------------------------------------------------------
    def _refresh_helpers(self) -> None:
        """The agents and model servers plugin_ai finds (the model checks them off the GTK loop; a check
        already running at start is joined, so this never shows "none found" too early)."""
        self._loading = True
        self._fill_ai(self.model.settings)
        task = self.model.refresh_ai_helpers()

        def done(t):
            helpers = None
            if not t.cancelled() and t.exception() is None:
                helpers = t.result()
            if helpers is None:
                helpers = self.model.ai_helpers or []
            GLib.idle_add(lambda: (self._helpers_done(helpers), GLib.SOURCE_REMOVE)[1])
        task.add_done_callback(done)

    def _on_refresh_clicked(self) -> None:
        """Settings › AI › Refresh: checks the helpers again, never while an Ask AI question runs
        (as on the Ask AI page; the list it answers from would change under it)."""
        if self._disposed or self._loading or self.model.ai_busy:
            return
        self._refresh_helpers()

    def _helpers_done(self, helpers) -> None:
        if self._disposed:
            return
        self._helpers = helpers
        self._loading = False
        was = self.ready
        self.ready = False
        self._fill_ai(self.model.settings)
        self.ready = was

    def _fill_ai(self, s) -> None:
        card = getattr(self, "ai_card", None)
        if card is None:
            return
        was = self.ready
        self.ready = False
        clear(card)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        on = self.model.ai_enabled
        auto = self.model.ai_auto
        box.append(_row(tr("Ask AI"), self._switch("ai_enabled", on),
                        tr("Song look-ups, chord checks, tips and the practice coach through an AI agent or a model "
                           "server. On by itself as soon as one is installed, until you switch it off. Off: nothing "
                           "is sent anywhere.") if auto else
                        tr("Song look-ups, chord checks, tips and the practice coach through an AI agent or a model "
                           "server. Off: nothing is sent anywhere.")))
        everything = core.automatic_order(self._helpers or [])   # the order "The first one that is ready" means
        ready = [h for h in everything if core.helper_ready(h)]
        saved = self.model.ai_helper_choice           # a legacy "shared" is Automatic
        choices = [("", tr("The first one that is ready"))] + [(h["id"], h["name"]) for h in ready]
        if saved and all(c[0] != saved for c in choices):
            choices.append((saved, saved))
        helper = self._choice("ai_helper", choices, saved)
        self._ai_on = on
        helper.set_sensitive(on and not self.model.ai_busy)     # not while a question runs on the old one
        self.ai_helper_dd = helper
        box.append(_row(tr("AI agent & LLM"), helper,
                        tr("Choose which AI agent or model server Ask AI uses for song lookup, chord checks "
                           "and practice coaching.")))
        names = [h["name"] for h in ready]
        waiting = [h["name"] for h in everything if not core.helper_ready(h)]
        status = tr("Checking available agents and model servers…") if self._loading else (
            tr("No signed-in AI agent or running model server found. Sign in to an agent or start a model server "
               "(llama-server, Ollama, LM Studio).")
            if not names else trf("Ready: {0}", [", ".join(names)]))
        if waiting and not self._loading:
            status += " · " + trf("Installed but not ready: {0}", [", ".join(waiting)])
        if self._loading:
            refresh = spinner(16)
            self.ai_refresh_btn = None
        else:
            refresh = button(None, "view-refresh-symbolic", kind="icon", tooltip=tr("Refresh"),
                             on_click=self._on_refresh_clicked)
            refresh.set_name("settings-ai-refresh")
            refresh.set_sensitive(not self.model.ai_busy)
            self.ai_refresh_btn = refresh
        box.append(_row(tr("Available agents & LLMs"), refresh, status))
        if everything and not self._loading:
            box.append(self._helper_list(everything))
        box.append(_row(tr("Token hint"), self._switch("ai_token_hint", s.get("ai_token_hint") is not False),
                        tr("Shows on the Ask AI page what a question costs: an agent uses its tokens or plan limits, "
                           "llama-server and LM Studio use no API tokens of an online service. Where a question "
                           "goes is always shown.")))
        card.append(section_card(tr("AI"), box))
        self.ready = was

    @staticmethod
    def _helper_list(helpers) -> Gtk.Widget:
        """Every helper found, with plugin_ai's note on what it may do (or why it is not ready), in the
        interface language."""
        from ui.labels import helper_note
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, margin_bottom=AppSpace.xs)
        for h in helpers[:24]:
            name = str(h.get("name") or h.get("id") or "")[:80]
            note = helper_note(h.get("note") or "")
            ready = core.helper_ready(h)
            line = Gtk.Box(spacing=AppSpace.sm)
            dot = label("●" if ready else "○", "chords-good chords-small" if ready else "chords-dim chords-small")
            dot.set_valign(Gtk.Align.START)
            line.append(dot)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            words.append(label(name, "chords-small", wrap=True))
            if note:
                words.append(label(note, "chords-dim chords-tiny", wrap=True))
            line.append(words)
            box.append(line)
        return box

    def tagger_text(self) -> str:
        """Settings › About: which instrument detection the engine runs (its hello reply's `tagger`)."""
        t = getattr(self.model, "instrument_tagger", None)
        if t is None:
            return tr("Instrument detection: checking…")
        if t == "neural":
            return tr("Instrument detection: neural model (onnxruntime).")
        return tr("Instrument detection: approximate. Install python-onnxruntime-cpu for better results.")

    def _about(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        box.append(_item(tr("Chords"), tr("Turns a song into an easy chord sheet with multi-instrument solos and "
                                          "notation. A port of Maprisma Chords for Omarchy.")))
        self.tagger_label = label(self.tagger_text(), "chords-dim chords-small", wrap=True)
        box.append(self.tagger_label)
        box.append(_item(tr("Your data"), tr(
            "Songs: ~/.local/share/omarchy-chords/library (only you can read it); rhythm presets: "
            "~/.local/share/omarchy-chords/rhythms; settings: ~/.config/omarchy/chords; exports: "
            "~/Documents/Chords; screenshots: ~/Pictures/Chords. Tuner microphone audio is analysed locally "
            "and never recorded or sent. What leaves this PC: a YouTube link you paste is fetched from "
            "YouTube; when you press Search YouTube on a song’s videos card, "
            "the song’s title and artist are searched on YouTube; optional web rhythm "
            "packs you import are downloaded over HTTPS; with Ask AI on, "
            "your request goes to the AI helper you chose above, which may pass it on to other services.")))
        return section_card(tr("About"), box)

    def dispose(self) -> None:
        self._disposed = True
        theme.off_change(self._theme_hook)
        try:
            self.model.remove_listener(self._theme_hook)
        except Exception:  # noqa: BLE001 - already gone
            pass


def skin_dropdown(value: str, on_changed) -> Gtk.DropDown:
    """App skin with a colour dot per skin (its accent, ringed in its border colour; Native: none)."""
    from ui.skin import skin_style
    from ui import theme
    labels = [skin_label(i, tr) for i in APP_SKINS]
    dd = Gtk.DropDown.new_from_strings(labels)

    def setup(_f, item):
        row = Gtk.Box(spacing=AppSpace.sm)
        dot = Gtk.DrawingArea(content_width=12, content_height=12, valign=Gtk.Align.CENTER)
        row.append(dot)
        row.append(Gtk.Label(xalign=0))
        item.set_child(row)

    def bind(_f, item):
        row = item.get_child()
        dot, text = row.get_first_child(), row.get_last_child()
        i = item.get_position()
        text.set_label(labels[i] if 0 <= i < len(labels) else "")
        style = skin_style(APP_SKINS[i]) if 0 <= i < len(APP_SKINS) else None
        dot.set_visible(style is not None)
        if style is not None:
            def draw(_a, cr, w, h, st=style):
                r = min(w, h) / 2 - 1
                cr.arc(w / 2, h / 2, r, 0, 6.2832)
                cr.set_source_rgb(*theme.rgba(st.accent))
                cr.fill_preserve()
                cr.set_line_width(1.5)
                cr.set_source_rgb(*theme.rgba(st.border_tint))
                cr.stroke()
            dot.set_draw_func(draw)
    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", setup)
    factory.connect("bind", bind)
    dd.set_factory(factory)
    try:
        dd.set_selected(APP_SKINS.index(value))
    except ValueError:
        dd.set_selected(0)
    dd.values = list(APP_SKINS)

    def changed(w, _p):
        i = w.get_selected()
        if 0 <= i < len(APP_SKINS):
            on_changed(APP_SKINS[i])
    dd.connect("notify::selected", changed)
    return dd


def _item(title: str, description: str) -> Gtk.Widget:
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    box.append(label(title))
    box.append(label(description, "chords-dim chords-small", wrap=True, selectable=True))
    return box
