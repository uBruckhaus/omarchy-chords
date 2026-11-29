"""Practice on the real model (practice_test.dart, timeline_test.dart, tempo_test.dart parts)."""
import unittest

from tests.ui_sheet.helpers import (HAS_DISPLAY, SCHEME, FakePlayer, GLibLoop, TempHome, add_audio_song, add_sheet,
                                    click, count_color, find, make_model, surface, texts, timeline_of, window_with)

from ui.practice_page import (ActivityStripPainter, ChordLanePainter, CountdownRingPainter, beats_and_strum_state,
                              nearest_speed)

CLOCK_SONG = "{title: Clock}\n{tempo: 120}\n[G]a [C]b [D]c [Em]d\n"


class PaintersTest(unittest.TestCase):
    def test_ring_and_lane_repaint_only_when_something_moved(self):
        ring = CountdownRingPainter(.5, "#0000ff", "#808080")
        self.assertFalse(ring.should_repaint(CountdownRingPainter(.5, "#0000ff", "#808080")))
        self.assertTrue(ring.should_repaint(CountdownRingPainter(.6, "#0000ff", "#808080")))
        tl = timeline_of(["G", "C"])
        lane = ChordLanePainter(tl, [0, .5], 1.0, ["G", "C"], SCHEME)
        self.assertFalse(lane.should_repaint(ChordLanePainter(tl, [0, .5], 1.0, ["G", "C"], SCHEME)))
        self.assertTrue(lane.should_repaint(ChordLanePainter(tl, [0, .5], 1.2, ["G", "C"], SCHEME)))

    def test_lane_current_block_in_the_accent_loop_shaded(self):
        tl = timeline_of(["G", "C", "D"])
        s, cr = surface(600, 96)
        ChordLanePainter(tl, [i * .5 for i in range(12)], 1.0, ["G", "C", "D"], SCHEME, loop_a=2.0, loop_b=4.0).paint(cr, 600, 96)
        self.assertGreater(count_color(s, SCHEME["primary"], 40, (200, 0, 300, 78)), 20)
        self.assertGreater(count_color(s, SCHEME["tertiary"], 40), 5)

    def test_ring_urgent_colour_and_activity_strip(self):
        s, cr = surface(80, 80)
        CountdownRingPainter(.75, SCHEME["primary"], SCHEME["outline_variant"], SCHEME["fresh"]).paint(cr, 80, 80)
        self.assertGreater(count_color(s, SCHEME["fresh"], 40), 10)
        self.assertEqual(count_color(s, SCHEME["primary"], 20), 0)
        s, cr = surface(200, 4)
        ActivityStripPainter(10, [(0, 5)], [(2, 3)], SCHEME["primary"], SCHEME["outline_variant"]).paint(cr, 200, 4)
        self.assertGreater(count_color(s, SCHEME["primary"], 30, (0, 0, 200, 4)), 3)

    def test_beats_strum_slots_and_speeds(self):
        p = FakePlayer(timeline_of(["G"]), beats=[0, .5, 1.0, 1.5, 2.0])
        self.assertEqual(beats_and_strum_state(p, -1), (-1, -1))
        self.assertEqual(beats_and_strum_state(p, .1), (0, 0))
        self.assertEqual(beats_and_strum_state(p, .8), (1, 3))
        self.assertEqual(beats_and_strum_state(p, 2.1), (0, 0))
        self.assertEqual([nearest_speed(x) for x in (.4, .6, .7, .9, 1.4)], [.5, .5, .75, 1.0, 1.0])


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class PracticePageTest(unittest.TestCase):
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

    def open(self, entry, big: bool = False):
        from chords.library import PracticeView
        from ui.practice_page import PracticePage
        self.loop.run(self.model.open(entry.id))
        if big:
            self.model.set_practice_view(PracticeView.big)
        self.page = PracticePage(self.model)
        self.win = window_with(self.page.widget)
        self.page.shown()
        self.loop.pump(.3)
        return self.page

    def key(self, keyval):
        self.assertTrue(self.page.on_key(keyval, 0))

    def current(self):
        d = getattr(self.page, "current_diagram", None)
        return None if d is None else f"{d.chord}"

    def test_timeline_is_the_default_view(self):
        page = self.open(add_audio_song(self.services.library))
        self.assertIsNotNone(find(page.widget, "timeline-view"))
        self.assertIsNotNone(find(page.widget, "timeline-chords"))
        self.assertIsNotNone(find(page.widget, "timeline-notation"))
        self.assertIsNotNone(find(page.widget, "timeline-guitar-dock"))
        find(page.widget, "timeline-zoom").buttons[4.0].set_active(True)
        self.loop.pump(.2)
        self.assertEqual(self.model.timeline_seconds, 4.0)

    def test_clock_plays_the_chords_big_chord_next_with_countdown(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        self.assertIsNotNone(find(page.widget, "chord-lane"))
        self.assertIsNotNone(find(page.widget, "beat-dots"))
        self.assertEqual(self.current(), "G")
        self.assertEqual(page.beats_left.get_text(), "in 4 beats")
        self.assertTrue(any("No audio: a clock plays the chords at 120 BPM" in t for t in texts(page.widget)))
        self.key(Gdk.KEY_space)
        self.loop.pump(1.1)
        self.assertEqual(page.beats_left.get_text(), "in 2 beats")
        self.loop.pump(1.05)
        self.assertEqual(self.current(), "C")
        self.assertLess(page.current_diagram.pop, 1, "the dots pop in after a change")
        self.loop.pump(.8)
        self.assertEqual(page.current_diagram.pop, 1)
        self.key(Gdk.KEY_space)
        self.loop.pump(.1)
        self.assertFalse(self.model.practice.playing)

    def test_steps_speed_and_loop_are_kept_for_the_song(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        p = self.model.practice
        self.key(Gdk.KEY_Right)
        self.loop.pump(.1)
        self.assertEqual(p.position.value, 2.0)
        self.assertEqual(self.current(), "C")
        self.key(Gdk.KEY_Right)
        self.loop.pump(.1)
        self.assertEqual(p.position.value, 4.0)
        self.key(Gdk.KEY_Left)
        self.loop.pump(.1)
        self.assertEqual(p.position.value, 2.0)
        speed = find(page.widget, "practice-speed")
        speed.buttons[.5].set_active(True)
        self.loop.pump(.1)
        self.assertEqual(p.speed, .5)
        self.assertEqual(self.services.library.read_practice(self.model.current_id).speed, .5)
        # A at C, B at the end of D
        click(find(page.widget, "practice-loop"))
        self.loop.pump(.1)
        self.key(Gdk.KEY_Right)
        self.loop.pump(.1)
        click(find(page.widget, "practice-loop"))
        self.loop.pump(.1)
        self.assertEqual((p.loop_a, p.loop_b), (2.0, 6.0))
        st = self.services.library.read_practice(self.model.current_id)
        self.assertEqual((st.loop_start, st.loop_end), (2.0, 6.0))
        click(find(page.widget, "practice-play"))
        self.loop.pump(5.0)
        self.assertTrue(2.0 <= p.position.value <= 6.0)
        click(find(page.widget, "practice-play"))
        self.loop.pump(.1)
        click(find(page.widget, "practice-loop-clear"))
        self.loop.pump(.1)
        self.assertIsNone(p.loop_a)

    def test_speed_range_normal_presets_steps_and_keys(self):
        """The normal range (default): presets 50 / 75 / 100 %, 5 % steps kept in 50–100 %."""
        from gi.repository import Gdk
        from ui.practice_page import speed_limits, speed_presets
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        p = self.model.practice
        self.assertEqual(self.model.practice_speed_range, "normal")
        self.assertEqual(speed_limits(p), (.5, 1.0))
        self.assertEqual(sorted(find(page.widget, "practice-speed").buttons), [.5, .75, 1.0])
        self.key(Gdk.KEY_plus)
        self.loop.pump(.05)
        self.assertEqual(p.speed, 1.0)
        self.assertFalse(find(page.widget, "practice-faster").get_sensitive())
        find(page.widget, "practice-speed").buttons[.5].set_active(True)
        self.loop.pump(.1)
        self.key(Gdk.KEY_minus)
        self.loop.pump(.05)
        self.assertEqual(p.speed, .5)
        self.assertFalse(find(page.widget, "practice-slower").get_sensitive())
        self.assertEqual(speed_presets(p), (.5, .75, 1.0))

    def test_speed_range_wide_presets_steps_label_and_back_to_normal(self):
        """Wide: presets 40 / 50 / 75 / 100 / 120 %, steps up to 120 % and down to 40 % (also the
        model's clock), the BPM label at 120 %; back to normal the open speed comes into 50–100 %."""
        from gi.repository import Gdk
        from ui.practice_page import speed_limits, speed_presets
        self.services.settings.set("practice_speed_range", "wide")
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        p = self.model.practice
        self.assertEqual(speed_limits(p), (.4, 1.2))
        self.assertEqual(speed_presets(p), (.4, .5, .75, 1.0, 1.2))
        self.assertEqual(sorted(find(page.widget, "practice-speed").buttons), [.4, .5, .75, 1.0, 1.2])
        for _ in range(3):
            self.key(Gdk.KEY_bracketright)
            self.loop.pump(.05)
        self.assertAlmostEqual(p.speed, 1.15)
        self.key(Gdk.KEY_bracketright)
        self.key(Gdk.KEY_bracketright)
        self.loop.pump(.1)
        self.assertAlmostEqual(p.speed, 1.2, msg="never past 120 %")
        self.assertIn("120 % · 144 BPM", find(page.widget, "practice-speed-label").get_text())
        self.assertFalse(find(page.widget, "practice-faster").get_sensitive())
        self.assertTrue(find(page.widget, "practice-speed").buttons[1.2].get_active())
        self.assertEqual(self.services.library.read_practice(self.model.current_id).speed, 1.2)
        find(page.widget, "practice-speed").buttons[.4].set_active(True)
        self.loop.pump(.1)
        self.assertEqual(p.speed, .4)
        self.key(Gdk.KEY_bracketleft)
        self.loop.pump(.05)
        self.assertEqual(p.speed, .4, "never below 40 %")
        self.assertAlmostEqual(page.count_in_interval(), .5 / .4)
        # back to normal: 40 % plays at 50 %, practice.json keeps 40 %; presets and limits follow
        self.services.settings.set("practice_speed_range", "normal")
        self.loop.run(self.model.on_practice_speed_range_changed("normal"))
        self.loop.pump(.2)
        self.assertEqual(p.speed, .5)
        self.assertEqual(p.saved_speed, .4)
        self.assertEqual(self.services.library.read_practice(self.model.current_id).speed, .4)
        self.assertEqual(sorted(find(page.widget, "practice-speed").buttons), [.5, .75, 1.0])
        self.assertIn("50 %", find(page.widget, "practice-speed-label").get_text())
        self.assertFalse(find(page.widget, "practice-slower").get_sensitive())
        # wide again: the song's 40 % comes back
        self.loop.run(self.model.on_practice_speed_range_changed("wide"))
        self.loop.pump(.1)
        self.assertEqual((p.speed, p.saved_speed), (.4, .4))
        # the controller never takes more than the range, and only 5 % steps
        self.loop.run(p.set_speed_range("normal"))
        self.loop.run(p.set_speed(1.2))
        self.assertEqual((p.speed, p.saved_speed), (1.0, 1.0))
        self.loop.run(p.set_speed(.731))
        self.assertEqual(p.speed, .75)

    def test_saved_wide_speed_plays_clamped_under_normal_without_rewriting(self):
        import os
        from chords.library import PracticeState, PracticeView
        e = add_sheet(self.services.library, CLOCK_SONG)
        self.services.library.write_practice(e.id, PracticeState(speed=.45, view=PracticeView.big))
        path = os.path.join(self.services.library.entry_dir(e.id), "practice.json")
        with open(path, "rb") as f:
            before = f.read()
        mtime = os.stat(path).st_mtime_ns
        self.open(e, big=True)
        self.assertEqual(self.model.practice.speed, .5)
        self.loop.pump(.2)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before, "only clamped for playback")
        self.assertEqual(os.stat(path).st_mtime_ns, mtime)
        # switching the view keeps the saved 0.45 (the player's 0.5 is only the clamp)
        self.model.set_practice_view(PracticeView.timeline)
        self.assertEqual(self.services.library.read_practice(e.id).speed, .45)
        # under wide the same song plays at 45 %
        self.model.dispose()
        self.win.destroy()
        self.win = None
        self.model, self.services = make_model()
        self.services.settings.set("practice_speed_range", "wide")
        self.open(e)
        self.assertEqual(self.model.practice.speed, .45)

    def test_default_speed_follows_the_range(self):
        self.services.settings.set("practice_speed_range", "wide")
        self.services.settings.set("default_speed", 120)
        self.open(add_sheet(self.services.library, CLOCK_SONG, title="A"))
        self.assertEqual(self.model.practice.speed, 1.2)
        # a 120 % from the wide range starts at 100 % under normal (the setting keeps 120)
        self.services.settings.set("practice_speed_range", "normal")
        self.assertEqual(self.services.settings.read()["default_speed"], 120)
        self.model.dispose()
        self.win.destroy()
        self.win = None
        self.model, self.services = make_model()
        self.open(add_sheet(self.services.library, "{title: B}\n{tempo: 120}\n[G]a [C]b\n"))
        self.assertEqual(self.model.practice.speed, 1.0)

    def test_with_audio_the_engine_plays_and_hiding_pauses(self):
        page = self.open(add_audio_song(self.services.library), big=True)
        p = self.model.practice
        self.assertTrue(p.has_audio)
        click(find(page.widget, "practice-play"))
        self.loop.pump(.3)
        cmds = [c for c, _ in self.services.fake_engine.calls]
        for cmd in ("load", "speed", "loop", "seek", "play"):
            self.assertIn(cmd, cmds)
        self.assertLess(cmds.index("load"), cmds.index("play"))
        page.hidden()
        self.loop.pump(.2)
        self.assertIn("pause", [c for c, _ in self.services.fake_engine.calls])

    def test_transposed_note_and_half_time(self):
        from ui.model import SheetOptions
        page = self.open(add_audio_song(self.services.library), big=True)
        self.model.set_options(self.model.options.copy_with(transpose=2))
        self.loop.pump(.2)
        self.assertTrue(any("Transposed: the recording still sounds in its own key" in t for t in texts(page.widget)))
        n = len(self.model.practice.beats)
        self.model.set_tempo_factor(.5)
        self.loop.pump(.2)
        self.assertEqual(len(self.model.practice.beats), (n + 1) // 2)
        self.assertIsInstance(SheetOptions(), SheetOptions)

    def test_reduced_motion_no_pop(self):
        from gi.repository import Gdk, Gtk
        Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
        try:
            page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
            self.key(Gdk.KEY_Right)
            self.loop.pump(.1)
            self.assertEqual(self.current(), "C")
            self.assertEqual(page.current_diagram.pop, 1)
        finally:
            Gtk.Settings.get_default().set_property("gtk-enable-animations", True)

    def test_switch_views_and_empty_song(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG))
        view = find(page.widget, "practice-view")
        view.buttons["big"].set_active(True)
        self.loop.pump(.2)
        self.assertIsNotNone(find(page.widget, "chord-lane"))
        self.assertIsNone(find(page.widget, "timeline-view"))
        self.assertEqual(self.services.library.read_practice(self.model.current_id).view.name, "big")


if __name__ == "__main__":
    unittest.main()
