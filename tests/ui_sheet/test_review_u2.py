"""The review fixes of group U2 (docs/review/fixes-U2.md): one test (or more) per finding."""
import math
import unittest
from types import MethodType, SimpleNamespace

from tests.ui_sheet.helpers import (HAS_DISPLAY, SCHEME, FakePlayer, GLibLoop, TempHome, add_audio_song, add_sheet,
                                    band_analysis, click, find, make_model, surface, timeline_of, walk, window_with)

CLOCK_SONG = "{title: Clock}\n{tempo: 120}\n[G]a [C]b [D]c [Em]d\n"


class LogicTest(unittest.TestCase):
    def test_m18_zero_width_and_duplicate_beats(self):
        from ui.practice_page import beats_and_strum_state
        from ui.timeline_view import TimelineGeometry
        g = TimelineGeometry(0, 8.0, 3.0)
        self.assertTrue(math.isfinite(g.time_at(10)))
        self.assertTrue(math.isfinite(TimelineGeometry(float("nan"), 8.0, float("inf")).x_of(1.0)))
        p = FakePlayer(timeline_of(["G", "C"]), beats=[1.0, 1.0, 1.0])
        self.assertEqual(p.beat_length, 0.0)
        beats_and_strum_state(p, 1.2)  # no ZeroDivisionError

    def test_m4_index_at_is_a_binary_search_with_the_scan_result(self):
        from ui.timeline_view import index_at, visible_range
        p = FakePlayer(timeline_of(["G", "C", None, "D", "Em"] * 20, seconds=1.5))
        for k in range(0, 1600):
            t = k * .1 - 3
            self.assertEqual(index_at(p, t), p.index_at(t), t)
        lo, hi = visible_range(p.timeline, 10.0, 20.0)
        self.assertEqual([i for i in range(len(p.timeline)) if p.timeline[i].end >= 10 and p.timeline[i].start <= 20],
                         list(range(lo, hi)))

    def test_m19_scrub_seeks_go_one_at_a_time_newest_wins(self):
        import asyncio
        from ui.timeline_view import TimelineView
        with GLibLoop() as gl:
            sent, futures = [], []

            def seek(t):
                sent.append(t)
                f = gl.loop.create_future()
                futures.append(f)
                return f
            p = SimpleNamespace(duration=100.0, seek=seek)
            view = SimpleNamespace(p=p, _seeking=False, _pending_seek=None, _disposed=False)
            view._next_seek = MethodType(TimelineView._next_seek, view)
            for t in (1.0, 2.0, 3.0, 4.0):
                TimelineView.seek(view, t)
            self.assertEqual(sent, [1.0])
            futures[0].set_result(None)
            gl.loop.run_until_complete(asyncio.sleep(0))
            gl.loop.run_until_complete(asyncio.sleep(0))
            self.assertEqual(sent, [1.0, 4.0])
            futures[1].set_result(None)
            gl.loop.run_until_complete(asyncio.sleep(0))
            self.assertFalse(view._seeking)

    def test_m21_piano_black_keys_in_a_narrow_lane(self):
        from ui.piano_diagram import PianoChordPainter
        _s, cr = surface(60, 40)
        for x, w, h in ((2, 2.5, 20), (10, .5, 1)):
            PianoChordPainter._black(cr, x, w, h, "#000000")
            x1, y1, x2, y2 = cr.path_extents()
            # the rounded corners stay inside the key (no arc wider than the key)
            self.assertGreaterEqual(x1, x - 1e-6)
            self.assertLessEqual(x2, x + w + 1e-6)
            self.assertLessEqual(y2, h + 1e-6)
            cr.new_path()

    def test_m21_pdf_long_lines_split_at_the_same_columns(self):
        from ui.pdf_export import split_columns
        top = "G" + " " * 40 + "C" + " " * 40 + "D"
        lyric = " ".join(["word"] * 20)
        pieces = split_columns([top, lyric], 40)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(a) <= 40 and len(b) <= 40 for a, b in pieces))
        self.assertEqual("".join(b + " " for _a, b in pieces).split(), lyric.split())
        self.assertEqual(split_columns(["short"], 40), [["short"]])

    def test_m21_heading_keeps_with_the_next_block_and_odd_titles(self):
        import cairo
        from ui.pdf_export import _Flow
        cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 10, 10))
        flow = _Flow(cr, 595, 842)
        flow.custom(flow.bottom - 44 - 30, lambda *_: None)
        flow.text_block("Chorus", 11, "#000000", keep_with_next=True)
        flow.custom(60, lambda *_: None)
        pages = flow.paginate()
        self.assertEqual(len(pages), 2)
        self.assertEqual(len([d for _y, d in pages[1] if d is not None]), 2, "the heading went with its block")

    def test_b2_speed_steps_and_label(self):
        from ui.practice_page import speed_label, step_speed
        self.assertEqual(step_speed(.75, 1, (.5, 1.0)), .8)
        self.assertEqual(step_speed(.77, -1, (.5, 1.0)), .7)
        self.assertEqual(step_speed(.5, -1, (.5, 1.0)), .5)
        self.assertEqual(step_speed(1.0, 1, (.4, 1.2)), 1.05)
        self.assertEqual(speed_label(.75, 120), "75 % · 90 BPM")
        self.assertEqual(speed_label(.5, None), "50 %")

    def test_b2_loop_snaps_to_whole_chords(self):
        from ui.timeline_view import snap_loop
        tl = timeline_of(["G", "C", "D", "Em"])
        self.assertEqual(snap_loop(tl, 2.5, 5.1), (2.0, 6.0))
        self.assertEqual(snap_loop(tl, 5.1, 2.5), (2.0, 6.0))
        self.assertEqual(snap_loop([], 1.0, 1.05), None)

    def test_l8_next_chord_fits_inside_the_ring(self):
        from ui.timeline_view import fit_in_ring, ring_room

        class D:
            def __init__(self, w):
                self.w = w

            def measure(self):
                return self.w, self.w * 1.3
        d = fit_in_ring(D, 60, 80, 5)
        self.assertLessEqual(math.hypot(*d.measure()), ring_room(80, 5))

    def test_l8_notation_notes_built_once(self):
        from tests.ui_sheet.helpers import FakeClock
        from chords.melody import MelodyNote
        from ui.notation_lane import NotationLanePainter
        p = FakePlayer(timeline_of(["G"] * 4), beats=[i * .5 for i in range(16)])
        p.melody = {"keys": [MelodyNote(start=i * .5, end=i * .5 + .4, midi=60 + i) for i in range(8)]}
        painter = NotationLanePainter(FakeClock(p, 1.0), 8.0, SCHEME, instrument="keys")
        a = painter._notes()
        self.assertIs(painter._notes(), a)
        p.melody = {"keys": list(p.melody["keys"][:3])}
        self.assertEqual(len(painter._notes()), 3)

    def test_a1_accent_text_colour(self):
        from ui.chord_diagram import text_accent
        self.assertEqual(text_accent(dict(SCHEME, primary_text="#7a4400")), "#7a4400")
        self.assertEqual(text_accent(SCHEME), SCHEME["primary"])


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class PracticeFixesTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()
        self.win = None
        self.page = None

    def tearDown(self):
        if self.page is not None:
            self.page.dispose()
        if self.win is not None:
            self.win.destroy()
            self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open(self, entry, big=False, width=1180, height=860, show=True):
        from chords.library import PracticeView
        from ui.practice_page import PracticePage
        self.loop.run(self.model.open(entry.id))
        if big:
            self.model.set_practice_view(PracticeView.big)
        self.page = PracticePage(self.model)
        self.win = window_with(self.page.widget, width, height)
        if show:
            self.page.shown()
        self.loop.pump(.3)
        return self.page

    def key(self, keyval, state=0):
        self.assertTrue(self.page.on_key(keyval, state))
        self.loop.pump(.05)

    def test_h10_big_chord_follows_transpose(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        self.assertEqual(f"{page.current_diagram.chord}", "G")
        self.model.set_options(self.model.options.copy_with(transpose=2))
        self.loop.pump(.3)
        self.assertEqual(f"{page.current_diagram.chord}", "A")
        # a rebuild (here: the view switched back and forth) fills the new cards again
        page.rebuild(force=True)
        self.loop.pump(.1)
        self.assertEqual(f"{page.current_diagram.chord}", "A")

    def test_h11_hidden_page_opens_no_player_and_lets_go_on_close(self):
        a = add_sheet(self.services.library, CLOCK_SONG)
        page = self.open(a, show=False)
        self.assertIsNone(self.model.practice)
        self.assertIsNone(self.services.library.get(a.id).last_played_at)
        page.shown()
        self.loop.pump(.2)
        self.assertIsNotNone(self.model.practice)
        click(find(page.widget, "practice-play"))
        self.loop.pump(.2)
        tv = page.timeline
        self.model.close_song()
        self.loop.pump(.2)
        self.assertIsNone(page.timeline)
        self.assertIsNone(page.c)
        if tv is not None:
            self.assertIsNone(tv.clock._ticker)

    def test_h12_lane_drags_carry_a_private_type(self):
        from gi.repository import Gdk, GObject
        from ui.timeline_view import LaneDrag
        prov = Gdk.ContentProvider.new_for_value(LaneDrag("bass"))
        formats = prov.ref_formats()
        self.assertFalse(formats.contain_gtype(GObject.TYPE_STRING))
        self.assertTrue(formats.contain_gtype(LaneDrag.__gtype__))
        self.assertEqual(LaneDrag("bass").lane_id, "bass")

    def test_m22_big_chord_follows_the_height(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        page._resized(1000, 900)
        big, stage = page.big_size(), page.stage
        page._resized(1000, 520)
        self.loop.pump(.1)
        self.assertLess(page.big_size(), big)
        self.assertIsNot(page.stage, stage, "the stage was built again at the new height")

    def test_a7_every_layout_fits_its_width(self):
        from gi.repository import Gtk
        e = add_audio_song(self.services.library, analysis=band_analysis())
        for w in (420, 560, 760, 1000):
            page = self.open(e, width=w, height=700)
            mn = page.widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
            self.assertLessEqual(mn, page.widget.get_width(), w)
            self.assertLessEqual(page.widget.get_width(), max(w, 420))
            page.dispose()
            self.page = None
            self.win.destroy()
            self.win = None

    def test_a8_seek_slider_in_theme_colours(self):
        from ui.chord_diagram import color_scheme, to_hex
        from ui.practice_page import _SEEK_CSS
        self.open(add_sheet(self.services.library, CLOCK_SONG))
        self.assertIn(to_hex(color_scheme()["primary"]), _SEEK_CSS["data"] or "")

    def test_b2_keys_speed_loop_restart_and_held_space(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        p = self.model.practice
        self.key(Gdk.KEY_bracketleft)
        self.assertAlmostEqual(p.speed, .95)
        self.assertIn("95 %", find(page.widget, "practice-speed-label").get_text())
        self.key(Gdk.KEY_bracketright)
        self.key(Gdk.KEY_bracketright)
        self.assertAlmostEqual(p.speed, 1.0, msg="never past the engine's 100 %")
        # L: A, then B, then a new loop is cleared
        self.key(Gdk.KEY_l)
        page._key_released(None, Gdk.KEY_l, 0, 0)
        self.assertEqual((p.loop_a, p.loop_b), (0.0, None))
        self.key(Gdk.KEY_Right)
        self.key(Gdk.KEY_l)
        page._key_released(None, Gdk.KEY_l, 0, 0)
        self.assertEqual((p.loop_a, p.loop_b), (0.0, 4.0))
        self.key(Gdk.KEY_L, Gdk.ModifierType.SHIFT_MASK)
        self.assertIsNone(p.loop_a)
        # Home: back to the start
        self.key(Gdk.KEY_Right)
        self.key(Gdk.KEY_Home)
        self.assertEqual(p.position.value, 0.0)
        # a held Space (repeats, no release) plays once; released and pressed again: pause
        self.key(Gdk.KEY_space)
        self.key(Gdk.KEY_space)
        self.key(Gdk.KEY_space)
        self.loop.pump(.1)
        self.assertTrue(p.playing)
        page._key_released(None, Gdk.KEY_space, 0, 0)
        self.key(Gdk.KEY_space)
        self.loop.pump(.1)
        self.assertFalse(p.playing)

    def test_b2_count_in_counts_a_bar_then_plays(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        self.model.on_setting = lambda k, v: self.services.settings.set(k, v)
        click(find(page.widget, "practice-count-in-toggle"))
        self.loop.pump(.05)
        self.assertTrue(page.count_in_on)
        page.toggle_play()
        self.assertEqual(page.counting(), 1)
        self.assertFalse(self.model.practice.playing)
        self.assertTrue(page.count_label.get_visible())
        self.loop.pump(page.count_in_interval() * 4 + .3)
        self.assertIsNone(page.counting())
        self.assertTrue(self.model.practice.playing)

    def test_b2_shift_drag_on_a_lane_sets_a_loop(self):
        page = self.open(add_audio_song(self.services.library, analysis=band_analysis()))
        tv = page.timeline
        lane = tv.lanes["timeline-chords"]
        w = lane.get_width()
        self.assertGreater(w, 100)
        lane.begin_loop(w * .3 + 2)
        lane._update(None, w / 4, 0)
        self.assertIsNotNone(tv.clock.loop_preview)
        lane._end(None, w / 4, 0)
        self.loop.pump(.2)
        p = self.model.practice
        self.assertIsNone(tv.clock.loop_preview)
        self.assertIsNotNone(p.loop_b)
        self.assertEqual(p.loop_a, 0.0)
        self.assertEqual(p.loop_b % 1.0, 0.0)  # chord edges (a chord a second)

    def test_b3_side_dock_chord_is_bigger(self):
        page = self.open(add_audio_song(self.services.library, analysis=band_analysis()), width=1180)
        dock = page.timeline.dock
        self.assertTrue(dock.vertical)
        self.assertGreater(dock.diagram_width(), 120)
        self.assertIsNotNone(find(page.widget, "practice-view"))

    def test_play_pause_is_an_icon_with_its_key(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG))
        play = find(page.widget, "practice-play")
        self.assertIsNone(play.get_label())
        self.assertEqual(play.get_tooltip_text(), "Play (Space)")
        self.assertEqual(find(page.widget, "practice-restart").get_tooltip_text(), "Restart (Home)")

    def test_m20_no_progress_timer_left(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG))
        page._pulse_id = None
        page.dispose()
        self.assertIsNone(page._pulse_id)
        self.assertIsNone(page._pop_timer)
        self.page = None


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class SheetFixesTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()

    def tearDown(self):
        self.page.dispose()
        self.win.destroy()
        self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open(self, entry):
        from ui.sheet_page import SheetPage
        self.loop.run(self.model.open(entry.id))
        self.page = SheetPage(self.model, on_back=lambda: None, on_practice=lambda: None, on_ask_ai=lambda *a, **k: None)
        self.win = window_with(self.page.widget)
        self.page.shown()
        self.loop.pump(.2)
        return self.page

    def type_into_editor(self, text):
        buf = self.page.editor_buffer
        buf.set_text(text, -1)
        self.loop.pump(.02)

    def test_b7_cancel_drops_the_changes_m20_done_stops_the_debounce(self):
        e = add_sheet(self.services.library, CLOCK_SONG)
        page = self.open(e)
        before = self.services.library.read_song(e.id)
        self.model.set_editing(True)
        self.loop.pump(.2)
        self.assertIsNotNone(find(page.widget, "sheet-edit-cancel"))
        self.type_into_editor("{title: Clock}\n[A]changed\n")
        page.cancel_edit()
        self.loop.pump(.4)
        self.assertFalse(self.model.editing)
        self.assertEqual(self.services.library.read_song(e.id).all_chords, before.all_chords)
        self.model.set_editing(True)
        self.loop.pump(.2)
        self.type_into_editor("{title: Clock}\n[A]kept\n")
        page.done()
        self.assertIsNone(page._debounce)
        self.loop.pump(.4)
        self.assertEqual([f"{c}" for c in self.services.library.read_song(e.id).all_chords], ["A"])

    def test_b8_no_star_for_ask_ai_or_easy(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG))
        from gi.repository import Gtk
        names = [w.get_icon_name() for w in walk(page.widget) if isinstance(w, Gtk.Image)]
        self.assertNotIn("starred-symbolic", names)


if __name__ == "__main__":
    unittest.main()
