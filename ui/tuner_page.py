"""Tuner category page ("Stimmen / Tone Tuning") for Guitar, Violin, and Bass:
full-page responsive layout with bespoke animated PyCairo instrument stages, precision cents
arc gauge, live PipeWire microphone pitch detection, and instrument-authentic reference tones
(1:1 GTK4 port of maprisma-chords/flutter_app/lib/tuner_page.dart).
"""
from __future__ import annotations

import math
import os
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from chords.tuner import (  # noqa: E402
    TunerDirection,
    TunerInstrument,
    TuningPreset,
    format_midi_note,
    match_chromatic,
    match_preset_string,
    preset_by_id,
    presets_for_instrument,
)
from ui import theme  # noqa: E402
from ui.app_look import AppSpace, button, clear, dropdown, icon, label, scrolled, window_header  # noqa: E402
from ui.core_bridge import naming_of, tr, trf  # noqa: E402
from ui.model import spawn  # noqa: E402
from ui.tuner_painter import (  # noqa: E402
    InstrumentStageGeometry,
    TunerAnimState,
    draw_instrument_stage,
    draw_tuner_gauge,
)


def _instrument_label(inst: TunerInstrument) -> str:
    return {
        TunerInstrument.guitar: tr("Guitar"),
        TunerInstrument.violin: tr("Violin"),
        TunerInstrument.bass: tr("Bass"),
        TunerInstrument.ukulele: tr("Ukulele"),
    }[inst]


def _instrument_icon(inst: TunerInstrument) -> str:
    return {
        TunerInstrument.guitar: "audio-x-generic-symbolic",
        TunerInstrument.violin: "folder-music-symbolic",
        TunerInstrument.bass: "audio-volume-high-symbolic",
        TunerInstrument.ukulele: "audio-x-generic-symbolic",
    }[inst]


def _instrument_hint(inst: TunerInstrument) -> str:
    return {
        TunerInstrument.guitar: tr("Pluck an open string or tap any tuning peg to hear its reference tone."),
        TunerInstrument.violin: tr("Bow an open string steadily or tap any wooden peg to hear its reference tone."),
        TunerInstrument.bass: tr("Pluck a bass string cleanly near the neck or tap any cloverleaf key for its tone."),
        TunerInstrument.ukulele: tr("Pluck an open ukulele string or tap any peg to hear its reference tone."),
    }[inst]


def _preset_label(preset: TuningPreset) -> str:
    return {
        "guitar_standard": tr("Standard"),
        "violin_standard": tr("Standard"),
        "guitar_drop_d": tr("Drop D"),
        "guitar_eb": tr("Half-step down (Eb)"),
        "guitar_open_g": tr("Open G"),
        "guitar_dadgad": tr("DADGAD"),
        "violin_cross_a": tr("Cross A (AEAE)"),
        "violin_gdad": tr("GDAD"),
        "bass_standard_4": tr("Standard (4-string)"),
        "bass_drop_d_4": tr("Drop D (4-string)"),
        "bass_eb_4": tr("Half-step down (4-string)"),
        "bass_standard_5": tr("Standard (5-string)"),
        "ukulele_standard": tr("Standard (GCEA)"),
        "ukulele_low_g": tr("Low-G"),
    }.get(preset.id, preset.name)


class _SizeBox(Gtk.Box):
    """Container reporting its allocated (width, height) after layout.

    The ``size_allocate`` override is not reached on every PyGObject/GTK build, so the frame
    clock's ``layout`` phase (connected while realized) reports size changes too."""

    def __init__(self, on_size, **kw):
        super().__init__(**kw)
        self._on_size = on_size
        self._last = (-1, -1)
        self._clock = None
        self._clock_id = 0
        self.connect("realize", self._on_realize)
        self._unrealize_id = self.connect("unrealize", self._on_unrealize)

    def do_size_allocate(self, width, height, baseline):
        Gtk.Box.do_size_allocate(self, width, height, baseline)
        self._report(width, height)

    def _report(self, width: int, height: int) -> None:
        if (width, height) != self._last and width > 0 and height > 0:
            self._last = (width, height)
            self._on_size(width, height)

    def _on_realize(self, _w) -> None:
        clock = self.get_frame_clock()
        if clock is not None and not self._clock_id:
            self._clock = clock
            self._clock_id = clock.connect("layout", lambda *_a: self._report(self.get_width(), self.get_height()))

    def _on_unrealize(self, _w) -> None:
        self.release_clock()

    def release_clock(self) -> None:
        if self._clock is not None and self._clock_id:
            self._clock.disconnect(self._clock_id)
        self._clock = None
        self._clock_id = 0


def _disable_flow_child_focus(flow: Gtk.FlowBox) -> None:
    child = flow.get_first_child()
    while child is not None:
        child.set_focusable(False)
        child = child.get_next_sibling()


class TunerPage:
    """Interactive Guitar / Violin / Bass Tuner category page."""

    WIDE_ENTER = 860
    WIDE_EXIT = 800
    FILL_HEIGHT = 540

    def __init__(self, model, home):
        self.model = model
        self.home = home
        self._anim = TunerAnimState()
        self._target_cents = 0.0
        self._in_tune_hold = 0.0
        self._in_tune_string_idx: int | None = None
        self._last_locked_tuned_idx: int | None = None
        self._tick_id = 0
        self._last_frame_s = 0.0
        self._reduced_hold_id = 0
        self._reduced_hold_idx: int | None = None
        self._layout_idle_id = 0
        self._disposed = False
        self._hidden = False
        self._wide = True
        self._fill_page = True
        self._last_inst: TunerInstrument | None = None
        self._last_preset_id: str | None = None
        self._last_naming = None
        self._strings_key: tuple | None = None
        self._string_widgets: list[tuple[int, Gtk.Button, Gtk.Label]] = []

        self.widget = _SizeBox(
            self._schedule_layout_check,
            orientation=Gtk.Orientation.VERTICAL,
            hexpand=True,
            vexpand=True,
        )
        self.widget.set_name("tuner-page")

        # Header with Reset + Listen (Mic) actions.
        self._reset_btn = button(tr("Reset"), "view-refresh-symbolic", kind="text", on_click=self._on_reset)
        self._reset_btn.set_name("tuner-reset-progress")
        self._listen_btn = button(tr("Listen (Mic)"), "audio-input-microphone-symbolic", kind="filled",
                                  on_click=self._on_toggle_listen)
        self._listen_btn.set_name("tuner-listen-btn")
        self._header = window_header(
            tr("Tuner"),
            subtitle="",
            actions=(self._reset_btn, self._listen_btn),
            on_back=home.back,
        )
        # Keep handle to subtitle label for live updates.
        self._subtitle_lbl = self._find_subtitle(self._header)
        self.widget.append(self._header)

        # Responsive outer content box (full-page when wide, scrollable when narrow/compact).
        self._content_host = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        self.widget.append(self._content_host)

        # Build reusable body pieces.
        self._controls_bar = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            row_spacing=AppSpace.xs,
            column_spacing=AppSpace.sm,
            homogeneous=False,
        )
        self._controls_bar.set_max_children_per_line(6)

        # Instrument selector buttons.
        self._inst_box = Gtk.Box(spacing=0)
        self._inst_box.add_css_class("linked")
        self._inst_buttons: dict[TunerInstrument, Gtk.Button] = {}
        for inst in TunerInstrument:
            b = button(_instrument_label(inst), _instrument_icon(inst), kind="outlined",
                       on_click=lambda i=inst: self.model.set_tuner_instrument(i))
            b.set_name(f"tuner-inst-{inst.id}")
            self._inst_box.append(b)
            self._inst_buttons[inst] = b
        self._controls_bar.append(self._inst_box)

        # Tuning preset dropdown container (rebuilt when instrument/naming changes).
        self._preset_wrap = Gtk.Box()
        self._preset_dd: Gtk.DropDown | None = None
        self._controls_bar.append(self._preset_wrap)

        # Concert pitch A4 control (430–450 Hz + 432 / 440 / 442 quick presets).
        self._a4_box = Gtk.Box(spacing=AppSpace.xs, valign=Gtk.Align.CENTER)
        self._a4_box.add_css_class("chords-card")
        self._a4_box.set_margin_top(0)
        self._a4_box.set_margin_bottom(0)
        self._a4_lbl = label("", "chords-strong chords-small chords-mono")
        self._a4_lbl.set_margin_start(8)
        self._a4_minus = button("", "list-remove-symbolic", kind="icon",
                                on_click=lambda: self.model.set_tuner_a4_hz(self.model.tuner_a4_hz - 1),
                                tooltip=tr("Lower concert pitch"))
        self._a4_minus.set_name("tuner-a4-minus")
        self._a4_plus = button("", "list-add-symbolic", kind="icon",
                               on_click=lambda: self.model.set_tuner_a4_hz(self.model.tuner_a4_hz + 1),
                               tooltip=tr("Raise concert pitch"))
        self._a4_plus.set_name("tuner-a4-plus")
        self._a4_box.append(self._a4_lbl)
        self._a4_box.append(self._a4_minus)
        self._a4_box.append(self._a4_plus)
        self._a4_presets: dict[int, Gtk.Button] = {}
        for hz in (432, 440, 442):
            pb = button(str(hz), kind="chip", on_click=lambda h=hz: self.model.set_tuner_a4_hz(h))
            pb.set_name(f"tuner-a4-{hz}")
            self._a4_box.append(pb)
            self._a4_presets[hz] = pb
        self._a4_box.set_margin_end(4)
        self._controls_bar.append(self._a4_box)
        _disable_flow_child_focus(self._controls_bar)

        # Error banner (hidden unless error).
        self._error_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._error_box.add_css_class("chords-card-error")
        self._error_box.set_name("tuner-error")
        self._error_box.set_visible(False)
        self._error_lbl = label("", "chords-small chords-error", wrap=True)
        self._error_box.append(self._error_lbl)

        # Left card: Animated Instrument Stage (fills full height!).
        self._stage_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True, vexpand=True)
        self._stage_card.add_css_class("chords-card")
        self._stage_card.set_margin_top(0)
        stage_hdr = Gtk.Box(spacing=AppSpace.xs, margin_start=AppSpace.md, margin_end=AppSpace.md, margin_top=AppSpace.sm)
        self._stage_icon_wrap = Gtk.Box()
        self._stage_title = label("", "chords-strong")
        self._stage_title.set_hexpand(True)
        self._progress_lbl = label("", "chords-small chords-strong")
        self._progress_lbl.set_name("tuner-progress-pill")
        stage_hdr.append(self._stage_icon_wrap)
        stage_hdr.append(self._stage_title)
        stage_hdr.append(self._progress_lbl)
        self._stage_card.append(stage_hdr)

        self._stage_area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self._stage_area.set_content_height(320)
        self._stage_area.set_draw_func(self._draw_stage)
        self._stage_area.set_cursor_from_name("pointer")
        click = Gtk.GestureClick()
        click.connect("released", self._on_stage_click)
        self._stage_area.add_controller(click)
        self._stage_card.append(self._stage_area)

        self._hint_lbl = label("", "chords-dim chords-small", wrap=True, xalign=0.5)
        self._hint_lbl.set_margin_start(AppSpace.md)
        self._hint_lbl.set_margin_end(AppSpace.md)
        self._hint_lbl.set_margin_bottom(AppSpace.sm)
        self._stage_card.append(self._hint_lbl)

        # Right column: Gauge card (expands to fill height) + Strings card (flush bottom).
        self._right_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.md, hexpand=True, vexpand=True)

        # Gauge card.
        self._gauge_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.xs, hexpand=True, vexpand=True)
        self._gauge_card.add_css_class("chords-card")
        self._gauge_area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self._gauge_area.set_content_height(145)
        self._gauge_area.set_draw_func(self._draw_gauge)
        self._gauge_area.set_margin_start(AppSpace.md)
        self._gauge_area.set_margin_end(AppSpace.md)
        self._gauge_area.set_margin_top(AppSpace.sm)
        self._gauge_card.append(self._gauge_area)

        readout_row = Gtk.Box(spacing=AppSpace.sm, halign=Gtk.Align.CENTER)
        self._note_lbl = label("—", "chords-title chords-mono", xalign=0.5)
        self._note_lbl.set_name("tuner-note-readout")
        self._cents_lbl = label("", "chords-strong chords-mono", xalign=0.5)
        self._cents_lbl.set_name("tuner-cents-readout")
        readout_row.append(self._note_lbl)
        readout_row.append(self._cents_lbl)
        self._gauge_card.append(readout_row)

        self._hz_lbl = label("", "chords-dim chords-small chords-mono", xalign=0.5)
        self._gauge_card.append(self._hz_lbl)

        self._status_lbl = label("", "chords-strong chords-small", xalign=0.5, wrap=True)
        self._status_lbl.set_name("tuner-status-pill")
        self._status_lbl.set_margin_start(AppSpace.md)
        self._status_lbl.set_margin_end(AppSpace.md)
        self._status_lbl.set_margin_bottom(AppSpace.sm)
        self._gauge_card.append(self._status_lbl)

        self._mic_bar = Gtk.ProgressBar(hexpand=True)
        self._mic_bar.set_name("tuner-mic-level")
        self._mic_bar.set_margin_start(AppSpace.md)
        self._mic_bar.set_margin_end(AppSpace.md)
        self._mic_bar.set_margin_bottom(AppSpace.sm)
        self._mic_bar.set_visible(False)
        self._gauge_card.append(self._mic_bar)
        self._right_col.append(self._gauge_card)

        # Strings & Reference tone card.
        self._strings_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=AppSpace.sm, hexpand=True)
        self._strings_card.add_css_class("chords-card")
        str_hdr = Gtk.Box(spacing=AppSpace.xs, margin_start=AppSpace.md, margin_end=AppSpace.md, margin_top=AppSpace.sm)
        str_title = label(tr("Strings"), "chords-strong")
        str_title.set_hexpand(True)
        self._auto_btn = button(tr("Auto"), kind="chip", on_click=self._on_auto)
        self._auto_btn.set_name("tuner-auto-chip")
        self._chromatic_btn = button(
            tr("Chromatic"),
            kind="chip",
            on_click=lambda: self.model.set_tuner_chromatic(not getattr(self.model, "tuner_chromatic", False)),
            tooltip=tr("Detect any note chromatically across the full range (28–1400 Hz)"),
        )
        self._chromatic_btn.set_name("tuner-chromatic-chip")
        self._repeat_btn = button(tr("Repeat tone"), "media-playlist-repeat-symbolic", kind="chip",
                                  on_click=lambda: self.model.set_tuner_repeat_tone(not self.model.tuner_repeat_tone))
        self._repeat_btn.set_name("tuner-repeat-chip")
        str_hdr.append(str_title)
        str_hdr.append(self._auto_btn)
        str_hdr.append(self._chromatic_btn)
        str_hdr.append(self._repeat_btn)
        self._strings_card.append(str_hdr)

        self._strings_row = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            row_spacing=AppSpace.xs,
            column_spacing=AppSpace.xs,
            homogeneous=True,
            margin_start=AppSpace.md,
            margin_end=AppSpace.md,
        )
        self._strings_row.set_min_children_per_line(2)
        self._strings_row.set_max_children_per_line(6)
        self._strings_card.append(self._strings_row)

        self._play_ref_btn = button(tr("Play reference tone"), "audio-volume-high-symbolic", kind="outlined",
                                    on_click=self._on_play_ref)
        self._play_ref_btn.set_name("tuner-play-ref-btn")
        self._play_ref_btn.set_margin_start(AppSpace.md)
        self._play_ref_btn.set_margin_end(AppSpace.md)
        self._play_ref_btn.set_margin_bottom(AppSpace.md)
        self._strings_card.append(self._play_ref_btn)
        self._right_col.append(self._strings_card)

        # Main two-pane container that switches horizontal <-> vertical on resize!
        self._panes = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=AppSpace.md, hexpand=True, vexpand=True)
        self._panes.set_homogeneous(False)
        self._panes.append(self._stage_card)
        self._panes.append(self._right_col)

        self._inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=AppSpace.md,
            hexpand=True,
            vexpand=True,
            margin_start=AppSpace.lg,
            margin_end=AppSpace.lg,
            margin_top=AppSpace.md,
            margin_bottom=AppSpace.lg,
        )
        self._inner.append(self._controls_bar)
        self._inner.append(self._error_box)
        self._inner.append(self._panes)
        # Keep _inner inside one permanent vertical-only ScrolledWindow so resizing never reparents
        # or steals focus, and short tiled windows scroll cleanly without allocation warnings.
        self._scroller = scrolled(self._inner)
        self._scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._content_host.append(self._scroller)
        self._apply_layout_mode(wide=True, fill=True)

        self._theme_cb = self._on_theme_changed
        theme.on_change(self._theme_cb)
        self.model.add_listener(self._sync)
        self.model.add_tuner_listener(self._sync)
        self._sync()

    @staticmethod
    def _find_subtitle(header: Gtk.Box) -> Gtk.Label | None:
        # window_header puts heading box as first child of row; add a subtitle label if none exists.
        row = header.get_first_child()
        if not isinstance(row, Gtk.Box):
            return None
        heading = row.get_first_child()
        if not isinstance(heading, Gtk.Box):
            return None
        lbl = label("", "chords-subtitle chords-small", ellipsize=True)
        heading.append(lbl)
        return lbl

    def _apply_layout_mode(self, *, wide: bool, fill: bool | None = None) -> None:
        self._wide = wide
        self._fill_page = wide if fill is None else (wide and fill)
        if wide:
            self._panes.set_orientation(Gtk.Orientation.HORIZONTAL)
            self._panes.set_homogeneous(False)
            self._stage_area.set_content_height(320 if self._fill_page else 240)
            self._gauge_area.set_content_height(145 if self._fill_page else 125)
            self._inner.set_vexpand(self._fill_page)
        else:
            self._panes.set_orientation(Gtk.Orientation.VERTICAL)
            self._panes.set_homogeneous(False)
            self._stage_area.set_content_height(260)
            self._gauge_area.set_content_height(125)
            self._inner.set_vexpand(False)

    def _schedule_layout_check(self, _w: int, _h: int) -> None:
        if self._disposed or self._layout_idle_id:
            return
        self._layout_idle_id = GLib.idle_add(self._check_layout_mode)

    def _check_layout_mode(self) -> bool:
        self._layout_idle_id = 0
        if self._disposed:
            return GLib.SOURCE_REMOVE
        w = self.widget.get_width()
        h = self.widget.get_height()
        if w <= 0 or h <= 0:
            return GLib.SOURCE_REMOVE
        want_wide = (w >= self.WIDE_EXIT) if self._wide else (w >= self.WIDE_ENTER)
        want_fill = want_wide and h >= self.FILL_HEIGHT
        if want_wide != self._wide or want_fill != self._fill_page:
            self._apply_layout_mode(wide=want_wide, fill=want_fill)
        return GLib.SOURCE_REMOVE

    def _naming(self):
        return naming_of(self.model.settings.get("note_names"))

    def _current_match(self):
        return self.model.tuner_match

    def _cancel_reduced_hold(self) -> None:
        if self._reduced_hold_id:
            GLib.source_remove(self._reduced_hold_id)
            self._reduced_hold_id = 0
        self._reduced_hold_idx = None

    def _is_reduced_or_offscreen(self) -> bool:
        return theme.reduced_motion() or os.environ.get("CHORDS_OFFSCREEN") == "1"

    def _sync(self) -> None:
        if self._disposed or self._hidden:
            return
        m = self.model
        inst = m.tuner_instrument
        preset = m.tuner_preset
        naming = self._naming()
        match = self._current_match()
        playing = m.tuner_playing_string

        # Update subtitle, stage header & hints.
        if self._subtitle_lbl is not None:
            self._subtitle_lbl.set_label(
                f"{_instrument_label(inst)} · {_preset_label(preset)} ({preset.summary(naming=naming)})"
            )
        self._stage_title.set_label(_instrument_label(inst))
        self._hint_lbl.set_label(_instrument_hint(inst))
        self._stage_area.set_name(f"tuner-stage-{inst.id}")
        if self._last_inst != inst:
            clear(self._stage_icon_wrap)
            self._stage_icon_wrap.append(icon(_instrument_icon(inst), 16))

        # Instrument segmented active styling.
        for candidate, b in self._inst_buttons.items():
            if candidate == inst:
                b.add_css_class("chords-filled")
                b.remove_css_class("chords-outlined")
            else:
                b.remove_css_class("chords-filled")
                b.add_css_class("chords-outlined")

        # Rebuild preset dropdown ONLY when instrument or naming changes (never destroy inside selection handler).
        if self._last_inst != inst or self._last_naming != naming or self._preset_dd is None:
            self._last_inst = inst
            self._last_preset_id = preset.id
            self._last_naming = naming
            clear(self._preset_wrap)
            choices = [(p.id, f"{_preset_label(p)}  ({p.summary(naming=naming)})") for p in presets_for_instrument(inst)]
            self._preset_dd = dropdown(
                choices,
                preset.id,
                lambda pid: self.model.set_tuner_preset(preset_by_id(pid, fallback_instrument=inst)),
            )
            self._preset_dd.set_name("tuner-preset-dropdown")
            self._preset_wrap.append(self._preset_dd)
        elif self._last_preset_id != preset.id:
            self._last_preset_id = preset.id
            dd = self._preset_dd
            vals = getattr(dd, "values", ())
            if preset.id in vals:
                dd.ready = False
                dd.set_selected(vals.index(preset.id))
                dd.ready = True

        # Concert pitch A4 controls.
        self._a4_lbl.set_label(trf("A4 = {0} Hz", [m.tuner_a4_hz]))
        self._a4_minus.set_sensitive(m.tuner_a4_hz > 430)
        self._a4_plus.set_sensitive(m.tuner_a4_hz < 450)
        for hz, pb in self._a4_presets.items():
            if m.tuner_a4_hz == hz:
                pb.add_css_class("chords-chip-on")
            else:
                pb.remove_css_class("chords-chip-on")

        # Header buttons.
        self._reset_btn.set_visible(bool(m.tuner_tuned_strings))
        self._listen_btn.set_sensitive(not m.tuner_busy)
        self._set_btn_label(self._listen_btn, tr("Stop listening") if m.tuner_listening else tr("Listen (Mic)"))
        if m.tuner_listening:
            self._listen_btn.add_css_class("chords-running")
        else:
            self._listen_btn.remove_css_class("chords-running")

        # Error banner.
        if m.tuner_error:
            self._error_lbl.set_label(m.tuner_error)
            self._error_box.set_visible(True)
        else:
            self._error_box.set_visible(False)

        # Progress pill.
        tuned_count = len(m.tuner_tuned_strings)
        all_tuned = tuned_count >= len(preset.strings) and len(preset.strings) > 0
        self._progress_lbl.set_label(
            tr("All strings in tune!") if all_tuned else trf("{0}/{1} tuned", [tuned_count, len(preset.strings)])
        )

        # Update animation state & 350 ms hold for reduced-motion/offscreen mode.
        reduced = self._is_reduced_or_offscreen()
        chromatic = bool(getattr(m, "tuner_chromatic", False))
        if match is not None:
            next_idx = None if chromatic else match.string.index
            if self._in_tune_string_idx != next_idx:
                self._in_tune_string_idx = next_idx
                self._in_tune_hold = 0.0
                self._last_locked_tuned_idx = None
            self._anim.voiced = True
            self._anim.active_string = next_idx
            self._anim.direction = match.direction
            self._target_cents = match.gauge_cents
            if reduced:
                self._anim.needle_cents = self._target_cents
                self._anim.lock_glow = 1.0 if match.in_tune else 0.0
                self._anim.amplitude = 0.7
                if match.in_tune and not chromatic and match.string.index >= 0:
                    idx = match.string.index
                    if self._reduced_hold_idx != idx:
                        self._cancel_reduced_hold()
                        self._reduced_hold_idx = idx
                        self._reduced_hold_id = GLib.timeout_add(350, self._on_reduced_hold_done, idx)
                else:
                    self._cancel_reduced_hold()
            else:
                self._cancel_reduced_hold()
                if not m.tuner_holding_dropout:
                    rms_boost = min(1.0, max(0.35, ((m.tuner_event.rms if m.tuner_event else 0.1) * 5.0)))
                    self._anim.amplitude = max(self._anim.amplitude, rms_boost)
        elif playing is not None:
            self._cancel_reduced_hold()
            self._anim.voiced = False
            self._anim.active_string = playing
            self._anim.direction = None
            self._target_cents = 0.0
            self._in_tune_hold = 0.0
            self._in_tune_string_idx = None
            self._anim.amplitude = max(self._anim.amplitude, 0.92)
            if reduced:
                self._anim.needle_cents = 0.0
                self._anim.lock_glow = 0.0
        else:
            self._cancel_reduced_hold()
            self._anim.voiced = False
            self._anim.direction = None
            self._anim.active_string = None if chromatic else m.tuner_locked_string
            self._target_cents = 0.0
            self._in_tune_hold = 0.0
            self._in_tune_string_idx = None
            if reduced:
                self._anim.needle_cents = 0.0
                self._anim.amplitude = 0.0
                self._anim.lock_glow = 0.0

        # Readouts & status text.
        active_idx = (None if chromatic else match.string.index) if match is not None else (
            playing if playing is not None else (None if chromatic else m.tuner_locked_string)
        )
        active_str = preset.strings[active_idx] if (active_idx is not None and 0 <= active_idx < len(preset.strings)) else None
        if chromatic and match is not None:
            self._note_lbl.set_label(format_midi_note(match.detected_midi, naming=naming, prefer_flat=preset.prefer_flat))
        elif active_str is not None:
            self._note_lbl.set_label(active_str.label(naming=naming))
        elif match is not None:
            self._note_lbl.set_label(format_midi_note(match.detected_midi, naming=naming))
        else:
            self._note_lbl.set_label("—")

        if match is not None:
            sign = "+" if match.cents >= 0 else ""
            self._cents_lbl.set_label(f"{sign}{match.cents:.1f} ¢")
            self._hz_lbl.set_label(f"{match.hz:.1f} Hz  /  {match.target_hz:.1f} Hz")
            if match.direction == TunerDirection.in_tune:
                self._status_lbl.set_label(tr("In tune!"))
            elif match.direction == TunerDirection.flat:
                self._status_lbl.set_label(tr("Too low — tighten"))
            else:
                self._status_lbl.set_label(tr("Too high — loosen"))
        else:
            self._cents_lbl.set_label("0.0 ¢" if m.tuner_listening else "")
            if active_str is not None:
                self._hz_lbl.set_label(f"{active_str.hz(a4_hz=float(m.tuner_a4_hz)):.1f} Hz")
            else:
                self._hz_lbl.set_label(trf("A4 = {0} Hz", [m.tuner_a4_hz]))
            if playing is not None and active_str is not None:
                self._status_lbl.set_label(trf("Playing reference {0}", [active_str.label(naming=naming)]))
            elif m.tuner_listening:
                self._status_lbl.set_label(
                    tr("Chromatic — play any note…") if chromatic else tr("Listening — play an open string…")
                )
            else:
                self._status_lbl.set_label(tr("Tap a string to hear it, or press Listen (Mic)."))

        # Mic level bar.
        if m.tuner_listening:
            rms = m.tuner_event.rms if m.tuner_event is not None else 0.0
            self._mic_bar.set_fraction(min(1.0, max(0.0, rms * 5.0)))
            self._mic_bar.set_visible(True)
        else:
            self._mic_bar.set_visible(False)

        # Auto, Chromatic & Repeat chips.
        if not chromatic and m.tuner_locked_string is None:
            self._auto_btn.add_css_class("chords-chip-on")
        else:
            self._auto_btn.remove_css_class("chords-chip-on")
        if chromatic:
            self._chromatic_btn.add_css_class("chords-chip-on")
        else:
            self._chromatic_btn.remove_css_class("chords-chip-on")
        if m.tuner_repeat_tone:
            self._repeat_btn.add_css_class("chords-chip-on")
        else:
            self._repeat_btn.remove_css_class("chords-chip-on")

        # Reference play/stop button.
        self._set_btn_label(
            self._play_ref_btn,
            tr("Stop tone") if playing is not None else tr("Play reference tone"),
        )

        # Rebuild string buttons ONLY when preset, naming, or concert pitch A4 changes; update state in place otherwise.
        strings_key = (preset.id, naming, m.tuner_a4_hz)
        if strings_key != self._strings_key:
            self._strings_key = strings_key
            clear(self._strings_row)
            self._string_widgets = []
            for s in preset.strings:
                hz_val = s.hz(a4_hz=float(m.tuner_a4_hz))
                col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, halign=Gtk.Align.CENTER)
                top_lbl = label(s.label(naming=naming), "chords-strong", xalign=0.5)
                col.append(top_lbl)
                col.append(label(f"{hz_val:.1f} Hz", "chords-dim chords-small chords-mono", xalign=0.5))
                sb = Gtk.Button()
                sb.set_child(col)
                sb.set_name(f"tuner-string-{s.index}")
                sb.connect("clicked", lambda _w, idx=s.index: self._select_and_pluck(idx))
                self._strings_row.append(sb)
                self._string_widgets.append((s.index, sb, top_lbl))
            _disable_flow_child_focus(self._strings_row)
        for idx, sb, top_lbl in self._string_widgets:
            s = preset.strings[idx]
            is_locked = m.tuner_locked_string == idx
            is_sel = is_locked or playing == idx
            is_tuned = idx in m.tuner_tuned_strings
            base = s.label(naming=naming)
            if is_tuned:
                want_top = f"{base} ✓"
            elif is_locked and playing != idx:
                want_top = f"{base} 🔒"
            else:
                want_top = base
            if top_lbl.get_label() != want_top:
                top_lbl.set_label(want_top)
            if is_sel:
                sb.add_css_class("chords-filled")
                sb.remove_css_class("chords-outlined")
            else:
                sb.remove_css_class("chords-filled")
                sb.add_css_class("chords-outlined")

        self._update_ticker()
        self._stage_area.queue_draw()
        self._gauge_area.queue_draw()

    @staticmethod
    def _set_btn_label(btn: Gtk.Button, text: str) -> None:
        child = btn.get_child()
        if isinstance(child, Gtk.Box):
            w = child.get_first_child()
            while w is not None:
                if isinstance(w, Gtk.Label):
                    w.set_label(text)
                    return
                w = w.get_next_sibling()
        elif isinstance(child, Gtk.Label):
            child.set_label(text)

    def _on_reduced_hold_done(self, idx: int) -> bool:
        self._reduced_hold_id = 0
        if self._disposed:
            return GLib.SOURCE_REMOVE
        cur = self._current_match()
        if cur is not None and cur.in_tune and cur.string.index == idx:
            self.model.mark_tuner_string_tuned(idx)
        return GLib.SOURCE_REMOVE

    def _should_animate(self) -> bool:
        if self._disposed or self._is_reduced_or_offscreen():
            return False
        m = self.model
        return (
            m.tuner_listening
            or m.tuner_playing_string is not None
            or self._anim.amplitude > 0.02
            or self._anim.lock_glow > 0.02
            or self._anim.ripple > 0.01
            or abs(self._anim.needle_cents - self._target_cents) > 0.15
        )

    def _update_ticker(self) -> None:
        if self._should_animate():
            if not self._tick_id:
                self._last_frame_s = time.monotonic()
                self._tick_id = self._stage_area.add_tick_callback(self._on_tick)
        elif self._tick_id:
            self._stage_area.remove_tick_callback(self._tick_id)
            self._tick_id = 0

    def _on_tick(self, _widget, _clock) -> bool:
        if self._disposed or not self._should_animate():
            self._tick_id = 0
            return GLib.SOURCE_REMOVE
        now = time.monotonic()
        dt = max(0.001, min(0.05, now - self._last_frame_s))
        self._last_frame_s = now

        m = self.model
        speed = 20.0 if m.tuner_instrument == TunerInstrument.bass else (
            36.0 if m.tuner_instrument == TunerInstrument.violin else 28.0
        )
        self._anim.phase = (self._anim.phase + dt * speed) % (math.tau * 100.0)
        self._anim.bow_progress = (self._anim.bow_progress + dt * 0.55) % 1.0
        self._anim.needle_cents += (self._target_cents - self._anim.needle_cents) * (1.0 - math.exp(-dt * 12.0))

        if self._anim.voiced and self._anim.direction in (TunerDirection.flat, TunerDirection.sharp):
            sign = 1.0 if self._anim.direction == TunerDirection.flat else -1.0
            self._anim.peg_angle = sign * (0.45 + 0.55 * math.sin(now * 5.5))
        else:
            self._anim.peg_angle *= math.exp(-dt * 8.0)

        if m.tuner_playing_string is not None:
            floor = 0.78 if m.tuner_instrument == TunerInstrument.violin else 0.35
            self._anim.amplitude = max(floor, self._anim.amplitude * math.exp(-dt * 0.7))
        elif self._anim.voiced and not m.tuner_holding_dropout:
            rms_lvl = min(1.0, max(0.30, ((m.tuner_event.rms if m.tuner_event else 0.08) * 5.0)))
            self._anim.amplitude += (rms_lvl - self._anim.amplitude) * (1.0 - math.exp(-dt * 8.0))
        elif self._anim.voiced and m.tuner_holding_dropout:
            self._anim.amplitude = max(0.22, self._anim.amplitude * math.exp(-dt * 1.8))
        else:
            self._anim.amplitude *= math.exp(-dt * 3.8)
            if self._anim.amplitude < 0.01:
                self._anim.amplitude = 0.0

        in_tune_now = self._anim.voiced and self._anim.direction == TunerDirection.in_tune
        if in_tune_now:
            self._anim.lock_glow = min(1.0, self._anim.lock_glow + dt * 4.5)
            if not m.tuner_holding_dropout:
                self._in_tune_hold += dt
            idx = self._anim.active_string
            if self._in_tune_hold >= 0.35 and idx is not None and idx >= 0 and self._last_locked_tuned_idx != idx:
                self._last_locked_tuned_idx = idx
                self._anim.ripple = 0.02
                m.mark_tuner_string_tuned(idx)
        else:
            self._in_tune_hold = 0.0
            self._last_locked_tuned_idx = None
            self._anim.lock_glow = max(0.0, self._anim.lock_glow - dt * 3.0)

        if self._anim.ripple > 0.0:
            self._anim.ripple += dt * 1.45
            if self._anim.ripple >= 1.0:
                self._anim.ripple = 0.0

        self._stage_area.queue_draw()
        self._gauge_area.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _draw_stage(self, _area, cr, w, h) -> None:
        m = self.model
        draw_instrument_stage(
            cr,
            w,
            h,
            anim=self._anim,
            instrument=m.tuner_instrument,
            preset=m.tuner_preset,
            naming=self._naming(),
            scheme=theme.color_scheme(),
            tuned_strings=frozenset(m.tuner_tuned_strings),
            locked_string=m.tuner_locked_string,
            playing_string=m.tuner_playing_string,
            tighten_label=tr("Tighten"),
            loosen_label=tr("Loosen"),
            reduced=self._is_reduced_or_offscreen(),
        )

    def _draw_gauge(self, _area, cr, w, h) -> None:
        draw_tuner_gauge(cr, w, h, anim=self._anim, scheme=theme.color_scheme())

    def _select_and_pluck(self, index: int) -> None:
        self.model.set_tuner_locked_string(index)
        self._pluck(index)

    def _pluck(self, index: int) -> None:
        if not (0 <= index < len(self.model.tuner_preset.strings)):
            return
        self._anim.active_string = index
        self._anim.amplitude = 1.0
        self._update_ticker()
        self._stage_area.queue_draw()
        spawn(self.model.play_tuner_string(index))

    def _on_stage_click(self, _gesture, _n, x: float, y: float) -> None:
        w = self._stage_area.get_width()
        h = self._stage_area.get_height()
        if w <= 0 or h <= 0:
            return
        g = InstrumentStageGeometry(w, h, self.model.tuner_instrument, len(self.model.tuner_preset.strings))
        hit = g.hit_test(x, y)
        if hit is not None:
            self._pluck(hit)

    def _on_toggle_listen(self) -> None:
        spawn(self.model.toggle_tuner())

    def _on_auto(self) -> None:
        self.model.set_tuner_chromatic(False)
        self.model.set_tuner_locked_string(None)

    def _on_reset(self) -> None:
        self.model.reset_tuner_progress()

    def _on_play_ref(self) -> None:
        if self.model.tuner_playing_string is not None:
            spawn(self.model.stop_tuner_tone())
        else:
            self._pluck(self.model.tuner_locked_string if self.model.tuner_locked_string is not None else 0)

    def _on_theme_changed(self, *_args) -> None:
        if not self._disposed:
            self._stage_area.queue_draw()
            self._gauge_area.queue_draw()

    # --- keyboard & page lifecycle hooks (called by ChordsHome) ------------------------------------
    def on_key(self, keyval: int, state) -> bool:
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK)
        if mods:
            return False
        root = self.widget.get_root()
        focused = root.get_focus() if isinstance(root, Gtk.Window) else None
        # Ignore shortcuts while a popover (e.g. preset dropdown menu) has focus.
        w = focused
        while w is not None:
            if isinstance(w, Gtk.Popover):
                return False
            w = w.get_parent()
        if keyval == Gdk.KEY_space:
            # Keep Space for focused buttons/dropdowns so keyboard activation works normally.
            if focused is not None and isinstance(focused, (Gtk.Button, Gtk.DropDown, Gtk.ToggleButton, Gtk.Switch)):
                return False
            spawn(self.model.toggle_tuner())
            return True
        if keyval in (Gdk.KEY_r, Gdk.KEY_R):
            idx = self.model.tuner_locked_string if self.model.tuner_locked_string is not None else (
                self.model.tuner_playing_string if self.model.tuner_playing_string is not None else 0
            )
            self._pluck(idx)
            return True
        preset = self.model.tuner_preset
        for i in range(min(6, len(preset.strings))):
            if keyval in (getattr(Gdk, f"KEY_{i + 1}"), getattr(Gdk, f"KEY_KP_{i + 1}")):
                idx = len(preset.strings) - 1 - i
                if 0 <= idx < len(preset.strings):
                    self._pluck(idx)
                    return True
        return False

    def on_shown(self) -> None:
        self._hidden = False
        self._sync()

    def on_hidden(self) -> None:
        self._hidden = True
        self._cancel_reduced_hold()
        if self._tick_id:
            self._stage_area.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        spawn(self.model.stop_tuner_session())

    def reset_for_close(self) -> None:
        self.on_hidden()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._cancel_reduced_hold()
        self.widget.release_clock()
        if self._layout_idle_id:
            GLib.source_remove(self._layout_idle_id)
            self._layout_idle_id = 0
        if self._tick_id:
            self._stage_area.remove_tick_callback(self._tick_id)
            self._tick_id = 0
        theme.off_change(self._theme_cb)
        self.model.remove_listener(self._sync)
        self.model.remove_tuner_listener(self._sync)
        spawn(self.model.stop_tuner_session())
