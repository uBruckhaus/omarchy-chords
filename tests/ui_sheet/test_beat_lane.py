"""Beat Timeline Lane painter, header trailing, settings sync and TimelineView integration tests;
the song's meter (time signature override) and the model's Rhythm Practice state."""
from __future__ import annotations

import asyncio
import os
import unittest

from tests.ui_sheet.helpers import (HAS_DISPLAY, SCHEME, FakeClock, FakePlayer, GLibLoop, TempHome, add_audio_song,
                                    add_sheet, band_analysis, click, count_color, find, make_model, surface, texts,
                                    timeline_of, window_with)

from ui.beat_lane import (BeatLaneHeaderTrailing, BeatLanePainter, beat_legend_label, player_time_signature,
                          secondary_accent_beat)
from ui.timeline_view import PLAY_LINE_AT, TimelineClock, TimelineGeometry, paint_timeline_grid


class _PhasedPlayer(FakePlayer):
    """FakePlayer with configurable ``beat_phase`` and downbeat helpers."""

    def __init__(self, timeline=(), beats=(), duration=None, t=0.0, beat_phase: int = 0):
        super().__init__(timeline=timeline, beats=beats, duration=duration, t=t)
        self.beat_phase = beat_phase

    def beat_in_bar(self, index: int) -> int:
        bpb = self.BEATS_PER_BAR
        return ((index - self.beat_phase) % bpb + bpb) % bpb + 1

    def bar_number(self, index: int) -> int:
        shifted = index - self.beat_phase
        return (0 if shifted < 0 else shifted // self.BEATS_PER_BAR) + 1

    def is_downbeat(self, index: int) -> bool:
        return self.beat_in_bar(index) == 1


class _MeterPlayer(_PhasedPlayer):
    """A player in another meter (e.g. 5/4, 6/8) with a settable override like PracticeController."""

    def __init__(self, *a, bpb: int = 4, unit: int = 4, **k):
        super().__init__(*a, **k)
        self.BEATS_PER_BAR = self.beats_per_bar = bpb
        self.beat_unit = unit
        self.time_signature = None
        self.set_calls: list = []

    @property
    def effective_time_signature(self):
        from ui.core_bridge import TimeSignature
        return self.time_signature or TimeSignature(self.BEATS_PER_BAR, self.beat_unit)

    def set_time_signature(self, ts):
        self.set_calls.append(ts)
        self.time_signature = ts
        if ts is not None:
            self.BEATS_PER_BAR = self.beats_per_bar = ts.beats_per_bar
            self.beat_unit = ts.beat_unit


class _RhythmEngine:
    """FakeEngine's rhythm commands (EngineClient's API) on top of ui-shell's fake."""

    def __new__(cls):
        from tests.ui_shell.helpers import FakeEngine

        class Engine(FakeEngine):
            def __init__(self):
                super().__init__()
                self.update_result = True

            async def rhythm_start(self, **params):
                self._check("rhythm_start", **params)

            async def rhythm_update(self, **params):
                self._check("rhythm_update", **params)
                return self.update_result

            async def rhythm_stop(self):
                self._check("rhythm_stop")

            async def rhythm_preview_hit(self, **params):
                self._check("rhythm_preview_hit", **params)
        return Engine()


class MeterHelpersTest(unittest.TestCase):
    def test_legend_label_and_secondary_accent_follow_the_meter(self):
        self.assertEqual(beat_legend_label(4), "2 3 4 Beat")
        self.assertEqual(beat_legend_label(3), "2 3 Beat")
        self.assertEqual(beat_legend_label(5), "2 3 4 5 Beat")
        self.assertEqual(beat_legend_label(2), "2 Beat")
        self.assertEqual(beat_legend_label(7), "2–7 Beat")
        plain = FakePlayer(timeline_of(["G"]), beats=[0.0, 0.5])
        self.assertEqual(player_time_signature(plain).label, "4/4")
        self.assertEqual(secondary_accent_beat(plain), 3)
        for bpb, unit, second in ((5, 4, 4), (6, 8, 4), (7, 8, 5), (12, 8, 7), (3, 4, None)):
            p = _MeterPlayer(timeline_of(["G"]), beats=[0.0, 0.5], bpb=bpb, unit=unit)
            self.assertEqual(player_time_signature(p).label, f"{bpb}/{unit}")
            self.assertEqual(secondary_accent_beat(p), second, f"{bpb}/{unit}")

    def test_core_bridge_reexports_meter_and_rhythm(self):
        from ui import core_bridge as core
        for name in ("TimeSignature", "downbeat_phase_from_chords", "RhythmError", "RhythmSource", "StrumStroke",
                     "RhythmStep", "RhythmPreset", "WebRhythmPack", "BUILT_IN_RHYTHM_PRESETS",
                     "CURATED_WEB_RHYTHM_PACKS", "RhythmLibrary", "extract_rhythm_preset", "export_preset_json",
                     "export_pack_json", "parse_rhythm_import_json", "fetch_rhythm_presets_from_url",
                     "MAX_RHYTHM_DOWNLOAD_BYTES", "RhythmTickEvent", "RhythmStoppedEvent", "rhythm_start_params",
                     "rhythm_update_params", "rhythm_preview_hit_params"):
            self.assertTrue(hasattr(core, name), name)
        self.assertEqual([t.label for t in core.TimeSignature.PRESETS][:4], ["4/4", "3/4", "5/4", "6/8"])

    def test_engine_client_rhythm_events_and_wire(self):
        from ui import core_bridge as core
        c = core.EngineClient(argv=["/bin/true"])
        ticks, stops, all_events = [], [], []
        c.rhythm_tick_events.listen(ticks.append)
        c.rhythm_stopped_events.listen(stops.append)
        c.events.listen(all_events.append)
        c._handle_event({"event": "rhythm_tick", "playing": True, "counting_in": False, "bar": 2, "beat": 3,
                         "step": 5, "step_progress": 1.7, "bpm": 96})
        c._handle_event({"event": "rhythm_tick", "playing": True})            # malformed: dropped
        c._handle_event({"event": "rhythm_stopped", "reason": "audio_error"})
        c._handle_event({"event": "rhythm_stopped", "reason": 3})            # malformed: dropped
        c._handle_event({"event": "rhythm_stopped", "reason": "x" * 100})    # oversized: dropped
        self.assertEqual(len(ticks), 1)
        self.assertIsInstance(ticks[0], core.RhythmTickEvent)
        self.assertEqual((ticks[0].bar, ticks[0].beat, ticks[0].step, ticks[0].step_progress, ticks[0].bpm),
                         (2, 3, 5, 1.0, 96.0))
        self.assertEqual([s.reason for s in stops], ["audio_error"])
        self.assertEqual(len(all_events), 2)
        # the engine reads the ramp flat and a master volume
        wire = c._rhythm_wire(core.rhythm_update_params(bpm=100, ramp={"bars": 4, "step_bpm": 5, "max_bpm": 140}),
                              0.7)
        self.assertNotIn("ramp", wire)
        self.assertEqual((wire["ramp_bars"], wire["ramp_step_bpm"], wire["ramp_max_bpm"], wire["volume"]),
                         (4, 5.0, 140.0, 0.7))
        off = c._rhythm_wire(core.rhythm_update_params(clear_ramp=True), None)
        self.assertEqual(off, {"ramp_bars": 0})
        c.dispose_sync()


class BeatLanePainterTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__()

    def _player(self, *, t: float = 0.0, beat_phase: int = 0, beats=None):
        b = [i * 0.5 for i in range(64)] if beats is None else list(beats)
        return _PhasedPlayer(timeline_of(["G", "Em", "C", "D"] * 4), beats=b, t=t, beat_phase=beat_phase)

    def test_current_beat_bar_and_shifted_downbeat_phase(self):
        p = self._player(t=1.0, beat_phase=2)
        clock = FakeClock(p, 1.0)  # beat index 2 -> downbeat of bar 1
        painter = BeatLanePainter(clock, 8.0, SCHEME)
        self.assertEqual(painter.current_beat, 2)
        self.assertEqual(painter.current_beat_in_bar, 1)
        self.assertEqual(painter.current_bar, 1)
        self.assertTrue(p.is_downbeat(2))
        self.assertFalse(p.is_downbeat(0))

        clock.t = 1.5  # index 3 -> beat 2 of bar 1
        self.assertEqual(painter.current_beat, 3)
        self.assertEqual(painter.current_beat_in_bar, 2)
        self.assertEqual(painter.current_bar, 1)

        clock.t = 3.0  # index 6 -> downbeat of bar 2
        self.assertEqual(painter.current_beat, 6)
        self.assertEqual(painter.current_beat_in_bar, 1)
        self.assertEqual(painter.current_bar, 2)

        # Render with shifted downbeat phase
        s, cr = surface(800, 110)
        painter.paint(cr, 800, 110)
        self.assertGreater(count_color(s, SCHEME["primary"], 45), 20)

    def test_renders_across_wide_and_narrow_widths_and_zooms(self):
        p = self._player(t=2.0)
        clock = FakeClock(p, 2.0)
        for width, height, secs in ((960, 120, 4.0), (600, 100, 8.0), (260, 96, 8.0), (140, 92, 16.0), (80, 92, 16.0)):
            painter = BeatLanePainter(clock, secs, SCHEME)
            s, cr = surface(width, height)
            painter.paint(cr, width, height)
            self.assertGreater(count_color(s, SCHEME["primary"], 50), 5, f"{width}x{height}@{secs}s")

    def test_empty_beats_renders_cleanly(self):
        p = self._player(t=0.0, beats=[])
        clock = FakeClock(p, 0.0)
        painter = BeatLanePainter(clock, 8.0, SCHEME)
        self.assertEqual(painter.current_beat, -1)
        self.assertEqual(painter.current_beat_in_bar, 0)
        self.assertEqual(painter.current_bar, 0)
        s, cr = surface(600, 100)
        painter.paint(cr, 600, 100)
        # Play line and legend diamond still paint without errors
        self.assertGreater(count_color(s, SCHEME["on_surface"], 45), 10)

    def test_reduced_motion_disables_play_line_bloom_and_clock_notifies_on_beat(self):
        p = self._player(t=2.06)  # 60 ms past downbeat at 2.0 s -> bloom active when not reduced
        clock_normal = FakeClock(p, 2.06, reduced=False)
        clock_reduced = FakeClock(p, 2.06, reduced=True)

        s_norm, cr_norm = surface(800, 120)
        BeatLanePainter(clock_normal, 4.0, SCHEME).paint(cr_norm, 800, 120)
        s_red, cr_red = surface(800, 120)
        BeatLanePainter(clock_reduced, 4.0, SCHEME).paint(cr_red, 800, 120)

        # In a band right around the play line (bloom ring extends ~20-34 px from play_x),
        # normal mode paints additional accent halo/ring pixels compared to reduced motion.
        px = int(800 * PLAY_LINE_AT)
        ring_band = (px - 36, 20, px + 36, 95)
        self.assertNotEqual(bytes(s_norm.get_data()), bytes(s_red.get_data()))
        self.assertGreater(count_color(s_norm, SCHEME["primary"], 80, region=ring_band),
                           count_color(s_red, SCHEME["primary"], 80, region=ring_band))

        # TimelineClock._lit_changed tracks beat_at(x) so reduced motion wakes on beat transitions
        p2 = self._player(t=0.0)
        real_clock = TimelineClock(p2)
        real_clock.reduced = True
        self.assertTrue(real_clock._lit_changed())
        self.assertFalse(real_clock._lit_changed())
        p2.position.value = 0.55  # beat 0 -> beat 1 inside the same 2.0 s chord
        self.assertTrue(real_clock._lit_changed())
        real_clock.dispose()

    def test_five_four_counts_to_five_and_paints_with_its_legend(self):
        p = _MeterPlayer(timeline_of(["Ebm", "Bbm"] * 6), beats=[i * 0.5 for i in range(60)], t=0.0, bpb=5)
        clock = FakeClock(p, 0.0)
        painter = BeatLanePainter(clock, 8.0, SCHEME)
        seen = []
        for k in range(11):
            clock.t = k * 0.5
            seen.append((painter.current_beat_in_bar, painter.current_bar))
        self.assertEqual([b for b, _ in seen], [1, 2, 3, 4, 5, 1, 2, 3, 4, 5, 1])
        self.assertEqual([bar for _, bar in seen][:6], [1, 1, 1, 1, 1, 2])
        self.assertEqual(painter.beat_legend, "2 3 4 5 Beat")
        self.assertEqual(BeatLanePainter(FakeClock(self._player(), 0.0), 8.0, SCHEME).beat_legend, "2 3 4 Beat")
        s, cr = surface(900, 110)
        clock.t = 1.5   # Beat 4: the secondary accent in 5/4
        painter.paint(cr, 900, 110)
        self.assertGreater(count_color(s, SCHEME["primary"], 45), 20)

    def test_paint_timeline_grid_uses_is_downbeat(self):
        from ui.chord_diagram import set_color
        p = self._player(t=1.0, beat_phase=2)  # beat 2 (1.0 s) is downbeat; beat 0 (0.0 s) is beat 3
        g = TimelineGeometry(800, 4.0, 1.0)
        s, cr = surface(800, 100)
        set_color(cr, SCHEME["surface_container_low"])
        cr.paint()
        paint_timeline_grid(cr, 800, 100, g, p, SCHEME)
        # Full-height bar line at beat 2 (x = play_x = 240)
        x_down = int(round(g.x_of(1.0)))
        self.assertGreater(count_color(s, SCHEME["outline_variant"], 20, region=(x_down - 2, 30, x_down + 3, 70)), 0)
        # No full-height bar line at beat 0 (x = 40) in middle band
        x_non = int(round(g.x_of(0.0)))
        self.assertEqual(count_color(s, SCHEME["outline_variant"], 20, region=(x_non - 2, 30, x_non + 3, 70)), 0)


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class BeatLaneWidgetTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()
        self.win = None
        self.page = None

    def tearDown(self):
        if self.page is not None:
            self.page.dispose()
            self.page = None
        if self.win is not None:
            self.win.destroy()
            self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open_practice(self, entry, width=1280, height=900):
        from ui.practice_page import PracticePage
        self.loop.run(self.model.open(entry.id))
        self.page = PracticePage(self.model)
        self.win = window_with(self.page.widget, width, height)
        self.page.shown()
        self.loop.pump(.4)
        return self.page.timeline

    def test_starts_open_as_second_lane_toggles_via_model_and_dock_pill_and_persists(self):
        tv = self.open_practice(add_audio_song(self.services.library, analysis=band_analysis(), duration=24))
        # Open by default and second right after Chords
        self.assertTrue(self.model.show_beat_lane)
        self.assertIsNotNone(find(tv, "card-beat"))
        self.assertIn("timeline-beat", tv.lanes)
        dock_pill = find(tv, "dock-lane-beat")
        self.assertIsNotNone(dock_pill)

        # Toggle closed via dock pill, then open again
        click(dock_pill)
        self.loop.pump(.3)
        self.assertFalse(self.model.show_beat_lane)
        self.assertIs(self.services.settings.read()["timeline_beat"], False)
        self.assertNotIn("timeline-beat", self.page.timeline.lanes)

        dock_pill = find(self.page.timeline, "dock-lane-beat")
        click(dock_pill)
        self.loop.pump(.3)
        tv = self.page.timeline
        self.assertTrue(self.model.show_beat_lane)
        self.assertIs(self.services.settings.read()["timeline_beat"], True)
        self.assertIn("timeline-beat", tv.lanes)

        # Verify header trailing widgets (BPM pill, 4-dot meter, ? info button)
        bpm_w = find(tv, "beat-lane-bpm")
        meter_w = find(tv, "beat-lane-meter")
        info_w = find(tv, "beat-lane-info")
        self.assertIsNotNone(bpm_w)
        self.assertEqual(bpm_w.get_label(), "120 BPM")
        self.assertIsNotNone(meter_w)
        self.assertIsNotNone(info_w)
        self.assertIn("tap your foot", info_w.get_tooltip_text() or "")

        # Info button carries the explanation popover with title and legend badges
        pop = info_w.get_popover()
        self.assertIsNotNone(pop)
        self.assertEqual(pop.get_name(), "beat-info-popover")
        pop_texts = " ".join(texts(pop))
        self.assertIn("What is a beat?", pop_texts)
        self.assertIn("1 Bar start", pop_texts)
        self.assertIn("2 3 4 Beat", pop_texts)
        self.assertIn("& Off-beat", pop_texts)

        # Live 4-dot meter tracks beat transitions
        self.model.practice.seek(0.0)
        self.loop.pump(.1)
        self.assertEqual(meter_w.beat_in_bar, 1)
        self.model.practice.seek(0.55)
        self.loop.pump(.1)
        self.assertEqual(meter_w.beat_in_bar, 2)
        self.model.practice.seek(1.05)
        self.loop.pump(.1)
        self.assertEqual(meter_w.beat_in_bar, 3)
        self.model.practice.seek(1.55)
        self.loop.pump(.1)
        self.assertEqual(meter_w.beat_in_bar, 4)

        # Toggle closed via model
        self.model.toggle_lane("beat")
        self.loop.pump(.3)
        self.assertFalse(self.model.show_beat_lane)
        self.assertIs(self.services.settings.read()["timeline_beat"], False)
        self.assertNotIn("timeline-beat", self.page.timeline.lanes)

    def test_meter_dropdown_overrides_the_song_meter_and_practice_this_rhythm_extracts(self):
        entry = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        tv = self.open_practice(entry)
        p = self.model.practice
        self.assertEqual(p.effective_time_signature.label, "4/4")
        sig = find(tv, "beat-lane-meter-sig")
        self.assertIsNotNone(sig)
        items = [sig.get_model().get_string(i) for i in range(sig.get_model().get_n_items())]
        self.assertEqual(items[0], "Auto (4/4)")
        self.assertIn("5/4", items)
        self.assertIn("6/8", items)
        self.assertEqual(sig.get_selected(), 0)
        self.assertEqual(find(tv, "beat-lane-meter").beats_per_bar, 4)

        sig.set_selected(items.index("3/4"))
        self.loop.pump(.4)
        self.assertEqual(self.model.time_signature_override.label, "3/4")
        self.assertEqual(p.time_signature.label, "3/4")
        self.assertEqual(p.BEATS_PER_BAR, 3)
        self.assertEqual(self.services.library.read_practice(entry.id).time_signature, "3/4")
        tv = self.page.timeline
        meter = find(tv, "beat-lane-meter")
        self.assertEqual(meter.beats_per_bar, 3)
        self.assertIsNone(meter.secondary_beat)
        sig = find(tv, "beat-lane-meter-sig")
        self.assertEqual(sig.get_model().get_string(sig.get_selected()), "3/4")
        # beats count 1 2 3 1 … from Beat 1 of the bars
        phase = p.beat_phase
        self.assertEqual([p.beat_in_bar(phase + k) for k in range(7)], [1, 2, 3, 1, 2, 3, 1])

        # back to Auto
        sig.set_selected(0)
        self.loop.pump(.4)
        self.assertIsNone(self.model.time_signature_override)
        self.assertEqual(self.model.practice.BEATS_PER_BAR, 4)
        self.assertIsNone(self.services.library.read_practice(entry.id).time_signature)

        # "Practice this rhythm" extracts the groove into Rhythm Practice
        opened = []
        self.model.on_open_page = opened.append
        btn = find(self.page.timeline, "beat-lane-practice-rhythm")
        self.assertIsNotNone(btn)
        self.assertEqual(btn.get_tooltip_text(), "Practice this rhythm")
        click(btn)
        self.loop.pump(.1)
        a = self.model.active_rhythm
        self.assertEqual(a.source_song_id, entry.id)
        self.assertFalse(a.is_built_in)
        self.assertIn(a.id, [r.id for r in self.model.rhythms])
        self.assertEqual(opened, ["rhythm"])

    def test_sheet_page_time_signature_pill(self):
        from ui.sheet_page import SheetPage
        entry = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        self.loop.run(self.model.open(entry.id))
        page = SheetPage(self.model)
        self.win = window_with(page.widget, 1280, 900)
        self.loop.pump(.3)
        dd = find(page.widget, "sheet-time-signature")
        self.assertIsNotNone(dd)
        items = [dd.get_model().get_string(i) for i in range(dd.get_model().get_n_items())]
        self.assertEqual(items[0], "Auto (4/4)")
        dd.set_selected(items.index("6/8"))
        self.loop.pump(.3)
        self.assertEqual(self.model.effective_time_signature.label, "6/8")
        dd = find(page.widget, "sheet-time-signature")
        self.assertEqual(dd.get_model().get_string(dd.get_selected()), "6/8")
        page.dispose()

    def test_right_sidebar_toggle_hides_dock_and_persists(self):
        entry = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        tv = self.open_practice(entry)
        self.assertIsNotNone(find(tv, "timeline-guitar-dock"))
        toggle = find(tv, "timeline-sidebar-toggle")
        self.assertIsNotNone(toggle)
        self.assertTrue(toggle.get_active())

        click(toggle)
        self.loop.pump(.3)
        self.assertFalse(self.model.timeline_sidebar)
        self.assertIs(self.services.settings.read()["timeline_sidebar"], False)
        self.assertIsNone(find(self.page.timeline, "timeline-guitar-dock"))

        toggle = find(self.page.timeline, "timeline-sidebar-toggle")
        self.assertIsNotNone(toggle)
        self.assertFalse(toggle.get_active())
        click(toggle)
        self.loop.pump(.3)
        self.assertTrue(self.model.timeline_sidebar)
        self.assertIs(self.services.settings.read()["timeline_sidebar"], True)
        self.assertIsNotNone(find(self.page.timeline, "timeline-guitar-dock"))

    def test_header_trailing_adapts_to_narrow_width(self):
        p = _PhasedPlayer(timeline_of(["G", "C"]), beats=[0.0, 0.5, 1.0, 1.5], t=0.5)
        clock = FakeClock(p, 0.5)
        wide = BeatLaneHeaderTrailing(clock, bpm=120.0, available_width=400.0)
        self.assertIsNotNone(wide.bpm_label)
        self.assertIsNotNone(wide.meter)
        self.assertEqual(wide.meter.beat_in_bar, 2)
        wide.dispose()

        narrow = BeatLaneHeaderTrailing(clock, bpm=120.0, available_width=180.0)
        self.assertIsNone(narrow.bpm_label)
        self.assertIsNone(narrow.meter)
        self.assertIsNotNone(narrow.info_button)
        self.assertIsNone(narrow.practice_rhythm_button)
        narrow.dispose()

    def test_header_meter_dots_signature_and_practice_button_follow_the_player(self):
        p = _MeterPlayer(timeline_of(["G", "C"] * 4), beats=[i * 0.5 for i in range(16)], t=1.5, bpb=5)
        clock = FakeClock(p, 1.5)
        pressed = []
        h = BeatLaneHeaderTrailing(clock, bpm=100.0, available_width=600.0, on_practice_rhythm=lambda: pressed.append(1))
        self.assertEqual(h.meter.beats_per_bar, 5)
        self.assertEqual(h.meter.secondary_beat, 4)
        self.assertEqual(h.meter.beat_in_bar, 4)
        self.assertEqual(h.time_signature_label, "5/4")
        self.assertIsNotNone(h.sig_dropdown)
        self.assertEqual(h.sig_dropdown.get_selected(), 0)          # Auto
        click(h.practice_rhythm_button)
        self.assertEqual(pressed, [1])
        h.select_time_signature("6/8")
        self.loop.pump(.05)
        self.assertEqual([t.label for t in p.set_calls], ["6/8"])
        h._sync()
        self.assertEqual(h.meter.beats_per_bar, 6)
        self.assertEqual(h.meter.secondary_beat, 4)
        self.assertEqual(h.sig_dropdown.get_model().get_string(h.sig_dropdown.get_selected()), "6/8")
        h.dispose()
        # a player without a setter shows the meter as a plain label
        plain = BeatLaneHeaderTrailing(FakeClock(_PhasedPlayer(timeline_of(["G"]), beats=[0.0, 0.5]), 0.0),
                                       available_width=600.0)
        self.assertIsNone(plain.sig_dropdown)
        self.assertEqual(plain.sig_label.get_label(), "4/4")
        self.assertIsNone(plain.practice_rhythm_button)
        plain.dispose()

    def test_settings_timeline_beat_switch_syncs_practice_page(self):
        from types import SimpleNamespace
        from ui.settings_page import ChordsSettingsPage

        entry = add_sheet(self.services.library, "{title: S}\n{tempo: 100}\n[G]a [C]b [D]c [G]d\n")
        tv = self.open_practice(entry)
        self.assertIn("timeline-beat", tv.lanes)

        # Wire Settings page to update model & settings the same way ui/app.py does
        def set_setting(key, value):
            self.services.settings.set(key, value)
            if key == "timeline_beat":
                self.model.set_beat_lane(value is True, persist=False)

        home = SimpleNamespace(model=self.model, back=lambda: None, app=SimpleNamespace(set_setting=set_setting))
        sp = ChordsSettingsPage(home)
        sw = find(sp.widget, "settings-timeline-beat")
        self.assertIsNotNone(sw)
        self.assertTrue(sw.get_active())

        sw.set_active(False)
        self.loop.pump(.3)
        self.assertFalse(self.model.show_beat_lane)
        self.assertIs(self.services.settings.read()["timeline_beat"], False)
        self.assertNotIn("timeline-beat", self.page.timeline.lanes)

        sw.set_active(True)
        self.loop.pump(.3)
        self.assertTrue(self.model.show_beat_lane)
        self.assertIs(self.services.settings.read()["timeline_beat"], True)
        self.assertIn("timeline-beat", self.page.timeline.lanes)
        sp.dispose()


class _ModelCase(unittest.TestCase):
    """A real ChordsModel on fakes with a rhythm-capable engine, on a plain asyncio loop."""

    def setUp(self):
        from tests.ui_shell.helpers import make_services
        from ui.model import ChordsModel
        self.home = TempHome().__enter__()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.engine = _RhythmEngine()
        self.services = make_services(engine=self.engine)
        self.model = ChordsModel(self.services)
        self.notices = []
        self.model.notices.listen(self.notices.append)

    def tearDown(self):
        self.model.dispose()
        self.loop.run_until_complete(asyncio.sleep(0))
        self.loop.close()
        asyncio.set_event_loop(None)
        self.home.__exit__()

    def run_(self, coro):
        return self.loop.run_until_complete(coro)

    def settle(self):
        for _ in range(5):
            self.loop.run_until_complete(asyncio.sleep(0))

    def calls(self, cmd):
        return [p for c, p in self.engine.calls if c == cmd]


class ModelMeterTest(_ModelCase):
    def test_override_persists_retimes_bars_and_reverts_to_auto(self):
        from ui.core_bridge import TimeSignature
        entry = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        self.run_(self.model.open(entry.id))
        m, p = self.model, self.model.open_practice()
        self.assertIsNone(p.time_signature)
        self.assertEqual(m.detected_time_signature.label, "4/4")
        self.assertEqual(p.effective_time_signature.label, "4/4")
        self.assertEqual((p.BEATS_PER_BAR, p.beat_unit), (4, 4))
        self.assertEqual(m.effective_downbeats(p.beats)[:3], [0.0, 2.0, 4.0])

        changes = []
        m.add_listener(lambda: changes.append(1))
        p.set_time_signature(TimeSignature(5, 4))
        self.assertTrue(changes)
        self.assertEqual(p.time_signature.label, "5/4")
        self.assertEqual(p.effective_time_signature.label, "5/4")
        self.assertEqual(p.BEATS_PER_BAR, 5)
        self.assertEqual(p.secondary_accent_beat, 4)
        self.assertEqual(self.services.library.read_practice(entry.id).time_signature, "5/4")
        phase = p.beat_phase
        self.assertTrue(0 <= phase < 5)
        self.assertEqual([p.beat_in_bar(phase + k) for k in range(6)], [1, 2, 3, 4, 5, 1])
        downs = m.effective_downbeats(p.beats)
        self.assertEqual(downs[1] - downs[0], 2.5)

        m.set_time_signature("6/8")
        self.assertEqual((p.BEATS_PER_BAR, p.beat_unit), (6, 8))
        m.set_time_signature("bogus")               # ignored
        self.assertEqual(p.effective_time_signature.label, "6/8")
        p.set_time_signature(None)
        self.assertIsNone(p.time_signature)
        self.assertEqual(p.BEATS_PER_BAR, 4)
        self.assertIsNone(self.services.library.read_practice(entry.id).time_signature)

    def test_sheet_song_clock_bars_and_notes_pdf_follow_the_meter(self):
        from ui.notes_pdf import notes_source
        entry = add_sheet(self.services.library, "{title: Waltz}\n{tempo: 90}\n{time: 3/4}\n[G]a [C]b [D]c [G]d\n")
        self.run_(self.model.open(entry.id))
        p = self.model.open_practice()
        self.assertEqual(self.model.detected_time_signature.label, "3/4")
        self.assertEqual(p.BEATS_PER_BAR, 3)
        # one chord a bar of three beats on the clock
        self.assertAlmostEqual(p.timeline[1].start - p.timeline[0].start, 3 * 60 / 90, places=6)
        self.assertIsNone(notes_source(self.model, "lead"))   # no audio: no notes PDF

        audio = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        self.run_(self.model.open(audio.id))
        self.model.set_time_signature("7/8")
        src = notes_source(self.model, "violin")
        self.assertEqual((src.beats_per_bar, src.beat_unit), (7, 8))


class ModelRhythmTest(_ModelCase):
    def test_defaults_library_and_listeners(self):
        from ui.core_bridge import BUILT_IN_RHYTHM_PRESETS
        m = self.model
        self.assertEqual(m.active_rhythm.id, BUILT_IN_RHYTHM_PRESETS[0].id)
        self.assertFalse(m.rhythm_dirty or m.rhythm_playing)
        self.assertEqual(m.rhythm_bpm, BUILT_IN_RHYTHM_PRESETS[0].bpm)
        self.assertEqual(set(m.rhythm_mutes), {"strum", "kick", "snare", "hat", "click"})
        self.assertGreaterEqual(len(m.rhythms), len(BUILT_IN_RHYTHM_PRESETS))
        self.assertTrue(m.rhythm_library.root_dir.startswith(os.environ["XDG_DATA_HOME"]))
        self.assertEqual(len(m.rhythm_chord_freqs), 6)            # open G: all six strings
        m.set_rhythm_chord("D")
        self.assertEqual(m.rhythm_chord, "D")
        self.assertEqual(len(m.rhythm_chord_freqs), 4)            # xxO23 2
        m.set_rhythm_chord("not a chord")
        self.assertEqual(m.rhythm_chord, "D")

    def test_start_ticks_only_reach_rhythm_listeners_and_stop(self):
        from ui.core_bridge import RhythmStoppedEvent, RhythmTickEvent
        m = self.model
        app_changes, stage = [], []
        m.add_listener(lambda: app_changes.append(1))
        m.add_rhythm_listener(lambda: stage.append(m.rhythm_tick))
        m.set_rhythm_count_in_bars(1)
        m.set_rhythm_volume(0.5)
        self.run_(m.start_rhythm())
        self.assertTrue(m.rhythm_playing)
        start = self.calls("rhythm_start")[-1]
        a = m.active_rhythm
        self.assertEqual((start["bpm"], start["beats_per_bar"], start["beat_unit"], start["subdivision"]),
                         (a.bpm, a.beats_per_bar, a.beat_unit, a.subdivision))
        self.assertEqual((start["count_in_bars"], start["volume"]), (1, 0.5))
        self.assertEqual(len(start["steps"]), a.total_steps)
        self.assertIsNone(start["ramp"])
        self.assertTrue(m.rhythm_tick.counting_in)

        before = len(app_changes)
        for k in range(30):
            self.engine.events.add(RhythmTickEvent(playing=True, counting_in=False, bar=1, beat=k % 4 + 1, step=k,
                                                   step_progress=0.0, bpm=a.bpm))
        self.assertEqual(len(app_changes), before)                # no window redraws for ticks
        self.assertEqual(stage[-1].step, 29)

        # the engine reports it stopped (a song started): the stage clears
        self.engine.events.add(RhythmTickEvent(playing=False, counting_in=False, bar=1, beat=1, step=0,
                                               step_progress=0.0, bpm=a.bpm))
        self.assertFalse(m.rhythm_playing)
        self.assertIsNone(m.rhythm_tick)

        self.run_(m.toggle_rhythm())
        self.assertTrue(m.rhythm_playing)
        self.engine.events.add(RhythmStoppedEvent(reason="audio_error"))
        self.assertFalse(m.rhythm_playing)
        self.assertEqual(m.rhythm_error, "Audio output stopped responding.")

        # a song took the output: stopped, but no error
        self.run_(m.start_rhythm())
        self.assertIsNone(m.rhythm_error)
        self.engine.events.add(RhythmStoppedEvent(reason="replaced"))
        self.assertFalse(m.rhythm_playing)
        self.assertIsNone(m.rhythm_error)

        self.run_(m.start_rhythm())
        self.run_(m.stop_rhythm())
        self.assertFalse(m.rhythm_playing)
        self.assertTrue(self.calls("rhythm_stop"))

    def test_live_updates_and_update_false_stops_cleanly(self):
        m = self.model
        self.run_(m.start_rhythm())
        m.set_rhythm_bpm(101)
        self.settle()
        self.assertEqual(self.calls("rhythm_update")[-1]["bpm"], 101.0)
        self.assertTrue(m.rhythm_dirty)
        m.set_rhythm_ramp(4, 5, 140)
        self.settle()
        last = self.calls("rhythm_update")[-1]
        self.assertEqual(last["ramp"], {"bars": 4, "step_bpm": 5.0, "max_bpm": 140.0})
        m.set_rhythm_ramp(0, 5, 140)
        self.settle()
        self.assertTrue(self.calls("rhythm_update")[-1]["clear_ramp"])
        m.toggle_rhythm_mute("kick")
        self.settle()
        self.assertTrue(self.calls("rhythm_update")[-1]["mutes"]["kick"])
        m.toggle_rhythm_mute("nope")
        # nothing running on the engine any more: playback stops instead of a frozen stage
        self.engine.update_result = False
        m.set_rhythm_swing(0.2)
        self.settle()
        self.assertFalse(m.rhythm_playing)
        self.assertIsNone(m.rhythm_tick)

    def test_subdivision_keeps_offbeats_and_meter_copies_bar_by_bar(self):
        from ui.core_bridge import RhythmStep, StrumStroke, TimeSignature
        m = self.model
        a = m.active_rhythm.copy_with(beats_per_bar=4, beat_unit=4, subdivision=2, bars=2,
                                      steps=[RhythmStep(strum=StrumStroke.DOWN if i % 2 == 0 else StrumStroke.UP,
                                                        kick=0.1 * (i % 8), accent=i == 8) for i in range(16)])
        m.select_rhythm(a)
        and_of_2 = a.steps[3]
        m.set_rhythm_subdivision(4)
        self.assertEqual(m.active_rhythm.subdivision, 4)
        self.assertEqual(m.active_rhythm.steps[6], and_of_2)          # & of 2 stays the & of 2
        self.assertEqual(m.active_rhythm.steps[5], RhythmStep())       # new 16ths start empty
        m.set_rhythm_subdivision(2)
        self.assertEqual(list(m.active_rhythm.steps), list(a.steps))   # back: nothing lost

        bar2 = a.steps[8:16]
        m.set_rhythm_time_signature(TimeSignature(5, 4))
        b = m.active_rhythm
        self.assertEqual((b.beats_per_bar, b.beat_unit, b.subdivision, b.bars), (5, 4, 2, 2))
        self.assertEqual(list(b.steps[10:18]), list(bar2))             # bar 2 stays bar 2
        self.assertEqual(list(b.steps[0:8]), list(a.steps[0:8]))
        beat5 = b.steps[8]                                             # a new beat: hat + click
        self.assertGreater(beat5.hat, 0)
        self.assertTrue(b.steps[16 + 2].accent is False)
        m.set_rhythm_time_signature("6/8")
        c = m.active_rhythm
        self.assertEqual((c.beats_per_bar, c.beat_unit, c.subdivision), (6, 8, 1))
        m.set_rhythm_bars(1)
        self.assertEqual(m.active_rhythm.bars, 1)
        self.assertEqual(len(m.active_rhythm.steps), 6)

    def test_step_edit_previews_while_stopped(self):
        from ui.core_bridge import RhythmStep
        m = self.model
        m.update_rhythm_step(0, RhythmStep(kick=1.0), preview_kind="kick")
        self.settle()
        self.assertEqual(m.active_rhythm.steps[0].kick, 1.0)
        self.assertEqual(self.calls("rhythm_preview_hit")[-1]["kind"], "kick")
        m.update_rhythm_step(999, RhythmStep())                        # out of range: ignored

    def test_save_delete_undo_favourite_import_and_extract(self):
        from ui.core_bridge import BUILT_IN_RHYTHM_PRESETS, RhythmSource
        m = self.model
        m.set_rhythm_bpm(77)
        saved = m.save_active_rhythm(name="My groove")
        self.assertIsNotNone(saved)
        self.assertFalse(saved.is_built_in)
        self.assertEqual(saved.source, RhythmSource.CUSTOM)
        self.assertEqual((saved.name, saved.bpm), ("My groove", 77.0))
        self.assertFalse(m.rhythm_dirty)
        self.assertIn(saved.id, [p.id for p in m.rhythms])
        same = m.save_active_rhythm()
        self.assertEqual(same.id, saved.id)
        copy = m.save_active_rhythm(name="Copy", as_new=True)
        self.assertNotEqual(copy.id, saved.id)

        m.toggle_rhythm_favourite(saved.id)
        self.assertTrue(next(p for p in m.rhythms if p.id == saved.id).favourite)

        m.select_rhythm(saved.id)
        self.assertTrue(m.delete_rhythm(saved.id))
        self.assertEqual(m.last_deleted_rhythm_name, "My groove")
        self.assertNotIn(saved.id, [p.id for p in m.rhythms])
        self.assertEqual(m.active_rhythm.id, BUILT_IN_RHYTHM_PRESETS[0].id)
        self.assertEqual(self.notices[-1].action, "Undo")
        restored = m.undo_delete_rhythm()
        self.assertEqual(restored.id, saved.id)
        self.assertIsNone(m.last_deleted_rhythm_name)
        self.assertIn(saved.id, [p.id for p in m.rhythms])
        self.assertFalse(m.delete_rhythm(BUILT_IN_RHYTHM_PRESETS[0].id))   # built-ins stay
        self.assertIsNone(m.undo_delete_rhythm())

        imported = m.import_rhythm_presets([BUILT_IN_RHYTHM_PRESETS[1].copy_with(name="Imported")])
        self.assertEqual(len(imported), 1)
        self.assertEqual(m.active_rhythm.id, imported[0].id)
        self.assertEqual(m.import_rhythm_presets([]), [])

        self.assertIsNone(m.extract_rhythm_from_current_song())
        entry = add_audio_song(self.services.library, analysis=band_analysis(), duration=24)
        self.run_(m.open(entry.id))
        m.set_time_signature("3/4")
        got = m.extract_rhythm_from_current_song(open_page=False)
        self.assertIsNotNone(got)
        self.assertEqual(got.source_song_id, entry.id)
        self.assertEqual(got.time_signature_label, "3/4")
        self.assertEqual(m.active_rhythm.id, got.id)
        self.assertIsNone(m.extract_rhythm_from_song("missing"))

    def test_audition_toggles_and_dispose_stops(self):
        from ui.core_bridge import BUILT_IN_RHYTHM_PRESETS
        m = self.model
        ai = BUILT_IN_RHYTHM_PRESETS[2].copy_with(id="ai-groove", name="AI groove")
        self.run_(m.audition_rhythm_preset(ai))
        self.assertTrue(m.rhythm_playing)
        self.assertEqual(m.active_rhythm.id, "ai-groove")
        self.assertTrue(m.rhythm_dirty)
        self.run_(m.audition_rhythm_preset(ai))
        self.assertFalse(m.rhythm_playing)
        self.run_(m.start_rhythm())
        self.run_(m.stop_rhythm_session())
        self.assertFalse(m.rhythm_playing)
        self.run_(m.start_rhythm())
        heard = []
        m.add_rhythm_listener(lambda: heard.append(1))
        m.dispose()
        self.assertFalse(m.rhythm_playing)
        self.assertEqual(m.rhythm_listeners, ())


if __name__ == "__main__":
    unittest.main()
