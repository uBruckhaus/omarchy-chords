"""The Timeline view on the real model (timeline_test.dart, notation_and_help_test.dart widget parts)."""
import unittest

from tests.ui_sheet.helpers import (HAS_DISPLAY, GLibLoop, TempHome, add_audio_song, add_sheet, band_analysis, click,
                                    find, find_all, make_model, texts, window_with)


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class TimelineViewTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()
        self.win = None

    def tearDown(self):
        if self.win is not None:
            self.win.destroy()
            self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open(self, entry, width=1280, height=900):
        from ui.practice_page import PracticePage
        self.loop.run(self.model.open(entry.id))
        self.page = PracticePage(self.model)
        self.win = window_with(self.page.widget, width, height)
        self.page.shown()
        self.loop.pump(.4)
        return self.page.timeline

    def band(self):
        return self.open(add_audio_song(self.services.library, analysis=band_analysis(), duration=24))

    def test_one_lane_per_instrument_with_bass_drums_and_the_band_badge(self):
        tv = self.band()
        p = self.model.practice
        self.assertEqual(list(p.solo_instruments)[:3], ["guitar1", "violin", "keys"])
        for name in ("timeline-chords", "timeline-solo", "timeline-inst-violin", "timeline-inst-keys",
                     "timeline-notation", "timeline-bass", "timeline-drums"):
            self.assertIn(name, tv.lanes, name)
        self.assertIsNotNone(find(tv, "band-badge"))
        self.assertIsNotNone(find(tv, "timeline-instrument-filter"))
        self.assertIsNotNone(find(tv, "timeline-audio-channels"))

    def test_instrument_filter_shows_its_lanes_and_prev_next_phrase(self):
        from gi.repository import Gdk
        tv = self.band()
        click(find(tv, "filter-inst-violin"))
        self.loop.pump(.3)
        tv = self.page.timeline
        self.assertEqual(self.model.solo_instrument, "violin")
        self.assertIn("timeline-solo", tv.lanes)
        self.assertNotIn("timeline-inst-keys", tv.lanes)
        # P / N jump between the violin's phrases (2–5 s); from 12 s back to it
        self.model.practice.seek(12.0)
        self.loop.pump(.2)
        self.assertTrue(self.page.on_key(Gdk.KEY_p, 0))
        self.loop.pump(.2)
        self.assertEqual(self.model.practice.position.value, 2.0)
        row = find(tv, "instrument-jump-row")
        self.assertIsNotNone(row)
        click(find(tv, "filter-inst-all"))
        self.loop.pump(.3)
        self.assertEqual(self.model.solo_instrument, "all")

    def test_scrub_by_drag_and_jump_by_click(self):
        tv = self.band()
        p = self.model.practice
        lane = tv.lanes["timeline-chords"]
        w = lane.get_width()
        self.assertGreater(w, 100)
        lane._begin(None, 100, 10)
        lane._update(None, -w / 8, 0)  # an eighth of 8 s to the left: one second on
        lane._end(None, -w / 8, 0)
        self.loop.pump(.1)
        self.assertAlmostEqual(p.position.value, 1.0, delta=.05)
        lane._begin(None, w * .3 + w / 4, 10)  # a click a quarter of the lane right of the play line
        lane._end(None, 0, 0)
        self.loop.pump(.1)
        self.assertAlmostEqual(p.position.value, 3.0, delta=.05)

    def test_zoom_layout_and_lane_toggles_persist(self):
        tv = self.band()
        zoom = find(tv, "timeline-zoom")
        zoom.buttons[16.0].set_active(True)
        self.loop.pump(.2)
        self.assertEqual(self.model.timeline_seconds, 16.0)
        zoom = find(self.page.timeline, "timeline-zoom")
        zoom.buttons[0.0].set_active(True)
        self.loop.pump(.2)
        self.assertEqual(self.page.timeline.seconds, 1.0, "Live shows one second")
        click(find(self.page.timeline, "toggle-lane-notation"))
        self.loop.pump(.3)
        self.assertFalse(self.model.show_notation_lane)
        self.assertIs(self.services.settings.read()["timeline_notation"], False)
        self.assertNotIn("timeline-notation", self.page.timeline.lanes)
        find(self.page.timeline, "timeline-layout").buttons[True].set_active(True)
        self.loop.pump(.3)
        self.assertTrue(self.model.timeline_split)

    def test_lane_order_from_the_model(self):
        tv = self.band()
        self.model.reorder_lanes("drums", "chords", [s["id"] for s in tv._specs])
        self.loop.pump(.3)
        ids = [s["id"] for s in self.page.timeline._specs]
        self.assertEqual(ids[0], "drums")

    def test_dock_follows_the_position_and_mutes(self):
        tv = self.band()
        self.model.practice.seek(4.5)
        self.loop.pump(.3)
        self.assertEqual(f"{getattr(self.page.timeline.dock.current.holder.get_first_child(), 'chord', '')}", "G")
        click(find(self.page.timeline, "mute-channel-violin"))
        self.loop.pump(.3)
        self.assertIn("violin", self.model.muted_channels)

    def test_clock_song_labels_the_sections_and_has_no_solo(self):
        tv = self.open(add_sheet(self.services.library, "{title: S}\n{tempo: 120}\n{start_of_chorus}\n[G]a [C]b\n{end_of_chorus}\n"))
        self.assertIsNotNone(find(tv, "no-solo"))
        self.assertEqual([s.label for s in self.model.practice.spans], ["Chorus"])

    def test_hiding_the_tooltips_is_a_setting(self):
        tv = self.band()
        self.model.on_setting = None
        click(find(tv, "filter-inst-violin"))
        self.loop.pump(.3)
        self.model.practice.seek(14.0)
        self.loop.pump(.3)
        overlay = find(self.page.timeline, "solo-window-jump")
        self.assertIsNotNone(overlay)
        self.assertTrue(overlay.get_visible())
        self.assertTrue(any("not playing here" in t for t in texts(overlay)))
        click(find(overlay, "solo-window-hide"))
        self.loop.pump(.3)
        self.assertIs(self.services.settings.read()["timeline_tooltips"], False)
        self.assertIsNone(find(self.page.timeline, "solo-window-jump"))

    def test_narrow_window_compact_dock(self):
        tv = self.open(add_audio_song(self.services.library, analysis=band_analysis(), duration=24), width=640,
                       height=700)
        for _ in range(20):
            self.loop.pump(.1)
            if not self.page.timeline.dock.vertical:
                break
        tv = self.page.timeline
        self.assertFalse(tv.dock.vertical)
        self.assertGreater(len(find_all(tv, "filter-inst-all")), 0)


if __name__ == "__main__":
    unittest.main()
