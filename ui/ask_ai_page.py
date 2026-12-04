"""Ask AI: the prompt composer with categories, instruments, prompt help cards, clickable examples
(clicking fills the box; only Ask sends), the open song's context, dictation and bounded answers.
Port of ask_ai_page.dart. Answers are shown as plain text (never markup) and never contain lyrics."""
from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from ui import core_bridge as core  # noqa: E402
from ui.app_look import (AppSpace, guard_text_field, button, chip, clear, css, flow, flow_add, icon, label, rule,  # noqa: E402
                         scrolled, window_header)
from ui.core_bridge import naming_of, tr, trf  # noqa: E402
from ui.labels import (SPARKLE, chord_name, helper_destination, helper_is_first_tier, helper_is_ollama,  # noqa: E402
                       key_name, send_notice, song_context_notice, SHEET_AI_SENDS)
from ui.model import instrument_display_name, spawn  # noqa: E402
from ui.rhythm_painter import RhythmMiniStripWidget  # noqa: E402

MAX_ANSWER_CHARS = 20000

# Categories of Ask AI (modeled after Maprisma's Ask AI): id, icon, label (English key).
ASK_AI_CATEGORIES = (
    ("songs", "folder-music-symbolic", "Songs"),
    ("chords", "view-grid-symbolic", "Chords & voicings"),
    ("rhythm", "audio-x-generic-symbolic", "Rhythm & groove"),
    ("practice", "applications-science-symbolic", "Practice coach"),
)

# Supported instruments for Ask AI coaching context.
ASK_AI_INSTRUMENTS = ("all", "guitar", "keys", "violin", "saxophone", "trumpet", "flute", "bass", "drums")


def _about(cat: str) -> str:
    return {
        "songs": tr("Look up chords, song structure and importable videos/streams by title and artist (never lyrics)."),
        "chords": tr("Ask for easier chord voicings, guitar grips, piano inversions or smooth transitions."),
        "rhythm": tr("Get strumming patterns, piano comping, bass lines, drum grooves and timing tips."),
    }.get(cat, tr("Build a short practice routine, improve tone or intonation, or master tricky bars."))


def _hint(cat: str) -> str:
    return {
        "songs": tr("Title and artist, e.g. “Knockin’ on Heaven’s Door – Bob Dylan”"),
        "chords": tr("Ask about chord shapes, piano voicings, fingerings or transitions…"),
        "rhythm": tr("Ask for a strumming pattern, groove or rhythm feel…"),
    }.get(cat, tr("Ask your practice coach…"))


def hardest_chord(model) -> str | None:
    """The open song's first chord whose default guitar shape requires a barre, as the
    sheet shows it; None without a song or when every chord is an open shape."""
    s = getattr(model, "sheet", None)
    if s is None:
        return None
    from ui.chord_diagram import shape_for
    naming = naming_of(model.settings.get("note_names"))
    for c in s.played.distinct_chords:
        shape = shape_for(c)
        if shape is not None and shape.barre is not None:
            return chord_name(c, naming)
    return None


def _examples(cat: str, hard: str | None = None, has_song: bool = False) -> list[tuple[str, str]]:
    if cat == "songs":
        return [("folder-music-symbolic", t) for t in ("Blowin’ in the Wind – Bob Dylan", "Take Five – Dave Brubeck",
                                                         "Knockin’ on Heaven’s Door – Bob Dylan",
                                                         "Autumn Leaves – Joseph Kosma")]
    if cat == "chords":
        # the barre question about a chord of this song (none when it has only easy chords)
        barre = [] if has_song and hard is None else [(
            "view-grid-symbolic", trf("How do I play {0} without a full barre?", [hard]) if hard
            else tr("How do I play F#m without a full barre?"))]
        return barre + [("audio-x-generic-symbolic", tr("Easy piano voicings and left-hand bass for this song’s chords")),
                        ("media-playlist-shuffle-symbolic", tr("How do I switch smoothly between G, Em, C and D?")),
                        ("preferences-system-symbolic", tr("Best key or capo position to play this song easily"))]
    if cat == "rhythm":
        return [("audio-x-generic-symbolic", tr("Create a 5/4 Take Five jazz groove preset")),
                ("folder-music-symbolic", tr("Create a playable rhythm preset for this song")),
                ("audio-x-generic-symbolic", tr("Reggae off-beat skank strumming preset at 84 BPM")),
                ("document-open-recent-symbolic", tr("6/8 Irish folk ballad strumming pattern preset"))]
    return [("applications-science-symbolic", tr("Give me a 10-minute practice plan for this song")),
            ("audio-x-generic-symbolic", tr("Tips for clean violin bowing, intonation and vibrato on solos")),
            ("audio-x-generic-symbolic", tr("Articulation and breathing tips for saxophone or trumpet solos")),
            ("media-playlist-repeat-symbolic", tr("How to practise a tricky solo or chord change with an A–B loop"))]


def _helper_display_label(h: dict) -> str:
    """The helper's name in the drop-down, nothing added (no label says where it sends, 1.4.10)."""
    return str(h.get("name") or h.get("id") or "")


def _auto_helper(ready: list[dict]) -> dict | None:
    return core.automatic_helper(ready)


def helper_choices(model) -> list[tuple[str, str]]:
    """(helper_id, display_label) choices for the Ask AI helper drop-down: Automatic first, then every
    ready helper in Automatic's order (CLI agents, llama.cpp / LM Studio, Ollama last)."""
    ready = core.automatic_order(model.ai_ready_helpers)
    auto = _auto_helper(ready)
    auto_label = trf("Automatic ({0})", [auto.get("name") or auto.get("id")]) if auto else tr("Automatic")
    choices: list[tuple[str, str]] = [("", auto_label)]
    for h in ready:
        choices.append((h["id"], _helper_display_label(h)))
    saved = model.ai_helper_choice             # a legacy "shared" is Automatic
    if saved and all(c[0] != saved for c in choices):
        choices.append((saved, saved))
    return choices


class AskAiPage:
    def __init__(self, model, home):
        self.model = model
        self.home = home
        self.category = "chords" if model.has_song else "songs"
        s = model.solo_instrument
        self.instrument = "guitar" if s in ("guitar1", "guitar2", "guitar3") else (s if s in ASK_AI_INSTRUMENTS else "all")
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.add_css_class("chords-page")
        root.append(window_header(tr("Ask AI"), subtitle=tr("Multi-instrument coach, song lookup, voicings and rhythm help."),
                                  on_back=home.back))
        self.loading = Gtk.ProgressBar()
        self.loading.add_css_class("chords-progress")
        self.loading.set_visible(False)
        root.append(self.loading)

        self._helper_choices_sig = None
        self._ai_shown_helper = None
        self.helper_bar = self._build_helper_bar()
        # Where a question goes, with the forwarding warning: ALWAYS pinned outside the scroll view
        # (1.4.11) while a helper would answer, so it can never scroll off-screen while Ask, Enter,
        # or the song-context tips/chord-check controls remain clickable; never part of the closable
        # token hint.
        self.send_notice = label("", "chords-small", wrap=True)
        self.send_notice.set_name("ask-ai-send-notice")
        self.pinned_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs,
                                  margin_start=AppSpace.lg, margin_end=AppSpace.lg,
                                  margin_top=AppSpace.md, margin_bottom=AppSpace.sm)
        self.pinned_bar.set_name("ask-ai-pinned-bar")
        self.pinned_bar.append(self.helper_bar)
        self.pinned_bar.append(self.send_notice)
        root.append(self.pinned_bar)
        root.append(rule())

        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, margin_start=AppSpace.lg,
                            margin_end=AppSpace.lg, margin_top=AppSpace.md, margin_bottom=AppSpace.lg)
        self.scroll = scrolled(self.body)
        root.append(self.scroll)
        self.widget = root

        self.categories = flow()
        self.instruments = flow(AppSpace.xs)
        self.help_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs)
        css(self.help_card, "chords-card chords-card-pad")
        self.context = Gtk.Box()
        self.composer = self._build_composer()
        self.result = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md)
        self.token_hint = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._hint_sig = None
        for w in (self.token_hint, self.categories, self.instruments,
                  self.help_card, self.context, self.composer, self.result):
            self.body.append(w)
        from ui.suggested_videos import SuggestedVideosCard
        self.videos = SuggestedVideosCard(model, for_song_id=None)
        self.body.append(self.videos.widget)
        self._sig = None
        self._pulse = 0
        self._fill_static()
        model.add_listener(self.refresh)
        self.refresh()

    def set_prompt(self, prompt: str | None, category: str | None) -> None:
        """Opened from the Sheet ("Open Ask AI…", a chord's Ask AI): category and words prefilled."""
        if category in [c[0] for c in ASK_AI_CATEGORIES]:
            self.category = category
            self._fill_static()
        if prompt:
            self.entry.set_text(prompt)
            self.entry.set_position(-1)
        GLib.idle_add(lambda: (self.entry.grab_focus(), GLib.SOURCE_REMOVE)[1])

    def shown(self):
        self.refresh()
        # the helpers again (idle only): the banner names the helper the next question really uses,
        # also when an agent signed in or a model server started since the last check
        self._refresh_helpers()
        GLib.idle_add(lambda: (self.entry.grab_focus(), GLib.SOURCE_REMOVE)[1])

    # --- building -------------------------------------------------------------------------------------
    def _build_helper_bar(self) -> Gtk.Widget:
        row = Gtk.Box(spacing=AppSpace.sm)
        row.set_valign(Gtk.Align.CENTER)
        ic = icon(SPARKLE, 15)
        ic.add_css_class("chords-accent")
        row.append(ic)
        row.append(label(f"{tr('Helper')}:", "chords-dim chords-small chords-strong"))
        dd = Gtk.DropDown()
        dd.set_name("ask-ai-helper-select")
        dd.set_valign(Gtk.Align.CENTER)
        dd.set_tooltip_text(tr("Choose which AI agent or model server Ask AI uses for song lookup, chord checks "
                               "and practice coaching."))
        dd.values = []
        dd.ready = False
        dd.connect("notify::selected", self._on_helper_selected)
        self.helper_dropdown = dd
        row.append(dd)
        self.helper_refresh_btn = button(None, "view-refresh-symbolic", kind="icon",
                                         tooltip=tr("Refresh AI agents and model servers"),
                                         on_click=self._refresh_helpers)
        self.helper_refresh_btn.set_name("ask-ai-helper-refresh")
        self.helper_refresh_btn.set_valign(Gtk.Align.CENTER)
        row.append(self.helper_refresh_btn)
        self.helper_spinner = Gtk.Spinner()
        self.helper_spinner.set_size_request(16, 16)
        self.helper_spinner.set_valign(Gtk.Align.CENTER)
        self.helper_spinner.set_visible(False)
        row.append(self.helper_spinner)
        return row

    def _on_helper_selected(self, dd: Gtk.DropDown, _param) -> None:
        if not getattr(dd, "ready", False) or self.model.ai_busy:
            return
        idx = dd.get_selected()
        values = getattr(dd, "values", [])
        if not (0 <= idx < len(values)):
            return
        chosen = values[idx]
        saved = self.model.ai_helper_choice
        if chosen != saved:
            self.model.set_setting("ai_helper", chosen)

    def _refresh_helpers(self) -> None:
        if self.model.ai_busy or self.model.ai_helpers_loading:
            return
        self.model.refresh_ai_helpers()

    def _sync_helper_selector(self) -> None:
        dd = self.helper_dropdown
        choices = helper_choices(self.model)
        values = [c[0] for c in choices]
        labels = [c[1] for c in choices]
        saved = self.model.ai_helper_choice
        target = values.index(saved) if saved in values else 0
        sig = (tuple(values), tuple(labels))
        dd.ready = False
        try:
            if sig != self._helper_choices_sig:
                self._helper_choices_sig = sig
                dd.values = values
                dd.set_model(Gtk.StringList.new(labels))
            if dd.get_selected() != target:
                dd.set_selected(target)
        finally:
            dd.ready = True
        busy = self.model.ai_busy
        loading = bool(self.model.ai_helpers_loading)
        dd.set_sensitive(not busy)
        self.helper_refresh_btn.set_sensitive(not busy and not loading)
        self.helper_spinner.set_visible(loading)
        if loading:
            self.helper_spinner.start()
        else:
            self.helper_spinner.stop()

    def _fill_static(self) -> None:
        clear(self.categories)
        for cid, ic, name in ASK_AI_CATEGORIES:
            flow_add(self.categories, chip(tr(name), ic, active=self.category == cid,
                                           on_toggled=lambda on, cid=cid: self._set_category(cid)))
        clear(self.instruments)
        self.instruments.set_visible(self.category != "songs")
        flow_add(self.instruments, label(f"{tr('Instrument')}:", "chords-dim chords-tiny chords-strong"))
        for inst in ASK_AI_INSTRUMENTS:
            flow_add(self.instruments, chip(instrument_display_name(inst), active=self.instrument == inst,
                                            on_toggled=lambda on, inst=inst: self._set_instrument(inst)))
        clear(self.help_card)
        cat = next(c for c in ASK_AI_CATEGORIES if c[0] == self.category)
        head = Gtk.Box(spacing=AppSpace.sm)
        ic = icon(cat[1], 16)
        ic.add_css_class("chords-accent")
        head.append(ic)
        head.append(label(tr(cat[2]), "chords-strong"))
        self.help_card.append(head)
        self.help_card.append(label(f"{_about(self.category)} {tr('Only Ask or Enter sends the question.')}",
                                    "chords-dim chords-small", wrap=True))
        ex = flow(AppSpace.xs)
        for ic_name, text in _examples(self.category, hardest_chord(self.model), self.model.has_song):
            b = button(text, ic_name, kind="chip", icon_size=15, on_click=lambda text=text: self._fill_example(text))
            flow_add(ex, b)
        self.help_card.append(ex)
        self.examples = ex
        self.entry.set_placeholder_text(_hint(self.category))

    def _set_category(self, cid: str) -> None:
        if cid != self.category:
            self.category = cid
        GLib.idle_add(lambda: (self._fill_static(), self.refresh(), self.entry.grab_focus(), GLib.SOURCE_REMOVE)[-1])

    def _set_instrument(self, inst: str) -> None:
        self.instrument = inst
        GLib.idle_add(lambda: (self._fill_static(), GLib.SOURCE_REMOVE)[1])

    def _fill_example(self, text: str) -> None:
        self.entry.set_text(text)
        self.entry.set_position(-1)
        self.entry.grab_focus()

    def _build_composer(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
        css(box, "chords-card chords-card-pad")
        line = Gtk.Box()
        self.entry = Gtk.Entry(hexpand=True)
        self.entry.set_max_length(2000)
        guard_text_field(self.entry)
        # Enter is an explicit action like the Ask button (the help line says "Ask or Enter")
        self.entry.connect("activate", lambda *_a: self._send())
        line.append(self.entry)
        from ui.library_page import MicButton
        self.mic = MicButton(self.entry, self.model)
        line.append(self.mic.widget)
        box.append(line)
        row = Gtk.Box(spacing=AppSpace.sm)
        info = Gtk.Box(spacing=AppSpace.sm, hexpand=True)
        self.helper_label = label("", "chords-dim chords-tiny", wrap=True)
        self.helper_label.set_hexpand(True)
        info.append(self.helper_label)
        info.append(button(tr("Change"), kind="text", on_click=lambda: self.home.open("settings")))
        row.append(info)
        self.cancel = button(tr("Cancel"), kind="outlined", on_click=self._cancel)
        row.append(self.cancel)
        self.send = button(tr("Ask"), SPARKLE, kind="filled", on_click=self._send)
        row.append(self.send)
        box.append(row)
        self.composer_box = box
        return box

    # --- actions --------------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        m = self.model
        return (m.job is not None and m.job.stage == "ai") if self.category == "songs" else m.asking_coach

    def _send(self) -> None:
        text = self.entry.get_text().strip()
        if not text or self.running:
            return
        # Bind the click/Enter synchronously to the exact helper id rendered in self.send_notice.
        shown = getattr(self, "_ai_shown_helper", None)
        m = self.model
        if self.category == "songs":
            if m.busy:
                return
            m.ask_ai_for_song(text, shown_helper=shown)
            return
        m.ask_guitar_coach(text, category=self.category, instrument=self.instrument,
                           language=m.settings.get("language"), shown_helper=shown,
                           shown_context=list(getattr(self, "_ai_shown_context", None) or []),
                           shown_song=getattr(self, "_ai_shown_song", None))

    def _cancel(self) -> None:
        if self.category == "songs":
            self.model.cancel_import()
        else:
            self.model.cancel_coach()

    # --- refresh ---------------------------------------------------------------------------------------
    def _fill_send_notice(self) -> None:
        """Where the next question goes and that the helper may pass it on: always pinned outside the
        scroll view (never closed with the token hint), the chosen helper that is not ready, or nothing
        without a helper. Pins ``self._ai_shown_helper`` to the exact helper id rendered here."""
        m = self.model
        helper = getattr(m, "ai_helper_in_use", None)
        missing = getattr(m, "ai_helper_unavailable", None)
        text = send_notice(helper, missing)
        # 1.4.14: a coach question also names the open song's details that go along; the send then
        # carries only these fields (self._ai_shown_context), never one the notice did not list.
        fields = []
        if text and not missing and self.category != "songs":
            fields = list(m.coach_context_fields()) if hasattr(m, "coach_context_fields") else []
            extra = song_context_notice(fields)
            if extra:
                text = f"{text} {extra}"
        self._ai_shown_context = fields
        self._ai_shown_song = getattr(m, "current_id", None) if fields else None
        self.send_notice.set_label(text)
        self.send_notice.set_visible(bool(text))
        self._ai_shown_helper = (
            helper.get("id")
            if (not missing and isinstance(helper, dict) and isinstance(helper.get("id"), str) and text)
            else None
        )

    def _fill_token_hint(self) -> None:
        """What a question costs (cost only, never where it goes: that is ``send_notice``): an agent's
        tokens or plan; llama-server / LM Studio use no API tokens of an online service. Closable (this
        run) and switchable off (Settings › AI › Token hint brings it back)."""
        m = self.model
        helper = m.ai_helper_in_use
        sig = (m.show_token_hint, helper.get("id") if helper else None,
               helper.get("name") if helper else None,
               helper.get("kind") if helper else None,
               helper.get("tokens") if helper else None)
        if sig == self._hint_sig:
            return
        self._hint_sig = sig
        clear(self.token_hint)
        self.token_hint.set_visible(m.show_token_hint)
        if not m.show_token_hint:
            return
        name = helper.get("name") or helper.get("id")
        card = Gtk.Box(spacing=AppSpace.md)
        css(card, "chords-card-accent")
        ic = icon("dialog-information-symbolic", 18)
        ic.set_valign(Gtk.Align.START)
        ic.add_css_class("chords-accent")
        card.append(ic)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True)
        # cost only (1.4.10): no text here says where a question goes or that it stays anywhere
        if helper_is_first_tier(helper):
            text.append(label(trf("Costs with {0}", [name]), "chords-strong", wrap=True))
            text.append(label(tr("llama-server and LM Studio use no API tokens of an online service."),
                              "chords-dim chords-small", wrap=True))
        elif helper_is_ollama(helper):
            text.append(label(trf("Costs with {0}", [name]), "chords-strong", wrap=True))
            text.append(label(tr("Ollama's cloud models count against your ollama.com account; Chords does not "
                                 "use the models Ollama lists as cloud ones."), "chords-dim chords-small", wrap=True))
        else:
            text.append(label(trf("Uses the tokens of {0}", [name]), "chords-strong", wrap=True))
            text.append(label(tr("Every question counts against this agent's plan limits or API tokens. "
                                 "llama-server and LM Studio use no API tokens of an online service: choose "
                                 "one in Settings › AI."), "chords-dim chords-small", wrap=True))
        never = button(tr("Don't show again"), kind="text", on_click=lambda: m.close_token_hint(forever=True))
        never.set_halign(Gtk.Align.START)
        text.append(never)
        card.append(text)
        close = button(None, "window-close-symbolic", kind="icon", tooltip=tr("Close"),
                       on_click=lambda: m.close_token_hint())
        close.set_valign(Gtk.Align.START)
        card.append(close)
        self.token_hint.append(card)

    def refresh(self) -> None:
        m = self.model
        self._sync_helper_selector()
        self._fill_send_notice()
        self._fill_token_hint()
        running = self.running
        self.loading.set_visible(running)
        if running and not self._pulse:
            self._pulse = GLib.timeout_add(120, self._pulse_tick)
        self.entry.set_sensitive(not running)
        self.cancel.set_visible(running)
        self.send.set_sensitive(not running)
        from ui.app_look import set_button_label
        set_button_label(self.send, tr("Asking the AI…") if running else tr("Ask"), None if running else SPARKLE)
        if running:
            self.composer_box.add_css_class("chords-busy")
        else:
            self.composer_box.remove_css_class("chords-busy")
        for child in _children(self.examples):
            child.set_sensitive(not running)
        use = m.ai_helper_in_use
        missing = m.ai_helper_unavailable
        self.helper_label.set_label(
            trf("AI: {0} · Never returns lyrics.", [helper_destination(use)]) if use else
            trf("{0} is not available. Start it or choose another helper in Settings › AI.", [missing]) if missing else
            tr("Uses the AI agent or model server chosen in Settings › AI. Never returns lyrics."))
        sig = (m.has_song, m.current_id, m.asking_ai, m.options.transpose, m.options.capo, m.options.easy,
               m.coach_question, id(m.coach_answer), m.coach_error, m.has_detection,
               m.settings.get("note_names"), self.category,
               bool(getattr(m, "rhythm_playing", False)), getattr(getattr(m, "active_rhythm", None), "id", None))
        if sig != self._sig:
            if self._sig is not None and self._sig[1] != sig[1]:
                self._fill_static()         # the examples name the new song's chords
            self._sig = sig
            self._fill_context()
            self._fill_result()
        show_videos = self.category == "songs" and (m.searching_videos or bool(m.suggested_videos)
                                                   or m.video_search_error is not None)
        self.videos.for_song_id = m.suggested_videos_for_id
        self.videos.refresh()
        self.videos.widget.set_visible(show_videos)

    def _pulse_tick(self):
        if not self.running:
            self._pulse = 0
            self.loading.set_visible(False)
            return GLib.SOURCE_REMOVE
        self.loading.pulse()
        return GLib.SOURCE_CONTINUE

    def _fill_context(self) -> None:
        clear(self.context)
        m = self.model
        s = m.sheet
        if not m.has_song or s is None:
            self.context.set_visible(False)
            return
        self.context.set_visible(True)
        naming = naming_of(m.settings.get("note_names"))
        b = m.base
        chords = ", ".join(chord_name(c, naming) for c in list(s.played.distinct_chords)[:8])
        parts = [b.title or (m.current.title if m.current else "") or tr("Untitled")]
        if s.sounding_key is not None:
            parts.append(trf("Key {0}", [key_name(s.sounding_key, naming)]))
        if s.capo > 0:
            parts.append(trf("Capo {0}", [s.capo]))
        if chords:
            parts.append(chords)
        card = flow(AppSpace.sm, AppSpace.xs)
        card.add_css_class("chords-card-accent")
        card.set_hexpand(True)
        ic = icon("x-office-document-symbolic", 16)
        ic.add_css_class("chords-accent")
        flow_add(card, ic)
        flow_add(card, label(trf("Current song: {0}", [" · ".join(parts)]), "chords-small", wrap=True))

        def tips():
            shown = getattr(self, "_ai_shown_helper", None)
            self.home.open("sheet")
            m.ask_tips(shown_helper=shown)

        def check():
            shown = getattr(self, "_ai_shown_helper", None)
            self.home.open("sheet")
            m.ask_check(shown_helper=shown)
        t = button(tr("Beginner tips and strumming"), "dialog-information-symbolic", kind="text", on_click=tips,
                   sensitive=not m.asking_ai)
        flow_add(card, t)
        if m.has_detection:
            flow_add(card, button(tr("Check the detected chords"), "object-select-symbolic", kind="text",
                                  on_click=check, sensitive=not m.asking_ai))
        # 1.4.14: what these two sends carry from the song (the pinned notice above says where they go)
        flow_add(card, label(tr(SHEET_AI_SENDS), "chords-dim chords-small", wrap=True))
        self.context.append(card)

    def _audition_rhythm(self, preset) -> None:
        spawn(self.model.audition_rhythm_preset(preset))

    def _save_ai_rhythm(self, preset, *, open_page: bool) -> None:
        m = self.model
        try:
            nxt = preset.copy_with(
                id=m.rhythm_library.generate_id(),
                source=core.RhythmSource.AI,
                clear_added_at=True,
            )
            saved = m.rhythm_library.save(nxt)
        except Exception:  # noqa: BLE001
            m.notice(tr("Could not save the rhythm preset."))
            return
        m.reload_rhythms()
        m.select_rhythm(saved, open_page=open_page)
        m.notice(trf("Saved rhythm preset “{0}”.", [saved.name]))
        if open_page and m.on_open_page is None and self.home is not None:
            self.home.open("rhythm")

    def _fill_result(self) -> None:
        clear(self.result)
        self.rhythm_preset_card = None
        m = self.model
        if m.coach_error is not None:
            card = Gtk.Box(spacing=AppSpace.sm)
            card.add_css_class("chords-card-error")
            ic = icon("dialog-error-symbolic", 18)
            ic.add_css_class("chords-error")
            card.append(ic)
            msg = label(m.coach_error, wrap=True, selectable=True)
            msg.set_hexpand(True)
            card.append(msg)
            self.result.append(card)
        res = m.coach_answer
        if res is not None:
            answer = (getattr(res, "answer", "") or "")[:MAX_ANSWER_CHARS]
            tips = [str(t)[:2000] for t in (getattr(res, "tips", ()) or ())][:20]
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm)
            css(card, "chords-card chords-card-pad chords-card-answer")
            head = Gtk.Box(spacing=AppSpace.sm)
            ic = icon(SPARKLE, 16)
            ic.add_css_class("chords-accent")
            head.append(ic)
            q = label(m.coach_question or tr("Ask AI"), "chords-accent chords-strong", wrap=True)
            q.set_hexpand(True)
            head.append(q)
            copy_text = "\n".join([answer] + [f"• {t}" for t in tips])

            def copy():
                display = Gdk.Display.get_default()
                if display is not None:
                    display.get_clipboard().set(copy_text)
                m.notice(tr("Copied to clipboard."))
            head.append(button(None, "edit-copy-symbolic", kind="icon", tooltip=tr("Copy"), on_click=copy))
            head.append(button(None, "window-close-symbolic", kind="icon", tooltip=tr("Clear"), on_click=m.clear_coach))
            card.append(head)
            card.append(label(answer, wrap=True, selectable=True))
            for t in tips:
                row = Gtk.Box(spacing=AppSpace.xs)
                row.append(label("•", "chords-accent chords-strong"))
                tl = label(t, "chords-small", wrap=True, selectable=True)
                tl.set_hexpand(True)
                row.append(tl)
                card.append(row)
            preset = getattr(res, "rhythm_preset", None)
            if preset is not None:
                pcard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, margin_top=AppSpace.xs)
                css(pcard, "chords-card chords-card-pad chords-card-accent")
                phead = Gtk.Box(spacing=AppSpace.sm)
                pic = icon("audio-x-generic-symbolic", 18)
                pic.add_css_class("chords-accent")
                phead.append(pic)
                pname = label(preset.name, "chords-strong", ellipsize=True)
                pname.set_hexpand(True)
                phead.append(pname)
                pmeta = label(f"{preset.time_signature_label} · {round(preset.bpm)} BPM",
                              "chords-count chords-count-accent")
                pmeta.set_valign(Gtk.Align.CENTER)
                phead.append(pmeta)
                pcard.append(phead)
                if getattr(preset, "description", ""):
                    pcard.append(label(preset.description, "chords-dim chords-small", wrap=True))
                if getattr(preset, "strum_summary", ""):
                    pcard.append(label(preset.strum_summary, "chords-mono chords-small", wrap=True))
                strip = RhythmMiniStripWidget(width=0, height=22)
                strip.set_hexpand(True)
                strip.set_preset(preset)
                pcard.append(strip)
                playing_this = bool(
                    getattr(m, "rhythm_playing", False)
                    and getattr(m, "active_rhythm", None) is not None
                    and m.active_rhythm.id == preset.id
                )
                actions = flow(AppSpace.sm, AppSpace.xs)
                actions.set_margin_top(AppSpace.xs)
                audition_btn = button(
                    tr("Stop") if playing_this else tr("Preview"),
                    "media-playback-stop-symbolic" if playing_this else "media-playback-start-symbolic",
                    kind="outlined",
                    on_click=lambda p=preset: self._audition_rhythm(p),
                )
                save_btn = button(
                    tr("Save to Library"),
                    "bookmark-new-symbolic",
                    kind="outlined",
                    on_click=lambda p=preset: self._save_ai_rhythm(p, open_page=False),
                )
                practice_btn = button(
                    tr("Save & Practice"),
                    "audio-x-generic-symbolic",
                    kind="filled",
                    on_click=lambda p=preset: self._save_ai_rhythm(p, open_page=True),
                )
                flow_add(actions, audition_btn)
                flow_add(actions, save_btn)
                flow_add(actions, practice_btn)
                pcard.append(actions)
                pcard.audition_button = audition_btn
                pcard.save_button = save_btn
                pcard.practice_button = practice_btn
                pcard.strip = strip
                self.rhythm_preset_card = pcard
                card.append(pcard)
            self.result.append(card)

    def dispose(self) -> None:
        self.model.remove_listener(self.refresh)
        self.videos.dispose()
        if self._pulse:
            GLib.source_remove(self._pulse)
            self._pulse = 0


def _children(w):
    c = w.get_first_child() if w is not None else None
    while c is not None:
        yield c
        c = c.get_next_sibling()
