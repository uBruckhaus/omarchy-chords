"""Fix round 2 (docs/review/agy-recheck-r1.md), Sheet/Practice/Notes PDF part: one test per fix."""
import math
import time
import unittest
from types import SimpleNamespace as N

from tests.ui_sheet.helpers import (HAS_DISPLAY, GLibLoop, TempHome, add_audio_song, add_sheet, band_analysis, find,
                                    make_model, window_with)
from tests.ui_sheet.test_notes_pdf import BEATS, _source

from ui.notes_quantise import MAX_BAR_COUNT, MAX_EXTRA_BEATS, BeatGrid, bars_of, chord_marks, quantise


def _notes(*spec):
    return [N(start=a, end=b, midi=m) for a, b, m in spec]


class NotesGuardsTest(unittest.TestCase):
    """NH2: no endless loop, no huge grid, no crash on broken times."""

    def _quick(self, fn):
        t0 = time.monotonic()
        out = fn()
        self.assertLess(time.monotonic() - t0, 5.0)
        return out

    def test_nh2_non_finite_and_far_times_keep_the_grid_bounded(self):
        for start, end in ((-math.inf, 10.0), (0.0, math.inf), (math.nan, math.nan), (-1e8, 1e8), (0.0, 1e300)):
            g = self._quick(lambda: BeatGrid(BEATS, 4, first_downbeat=0.0, start=start, end=end))
            self.assertLessEqual(len(g.beats), len(BEATS) + 2 * MAX_EXTRA_BEATS + 8)
            self.assertTrue(all(math.isfinite(b) for b in g.beats))
        self.assertTrue(math.isfinite(g.time_to_slot(math.inf)))
        self.assertTrue(math.isfinite(g.time_to_slot(math.nan)))

    def test_nh2_unsorted_beats_are_sorted_not_dropped(self):
        g = BeatGrid([2.0, 0.0, 1.5, 0.5, 1.0, 0.5], 4, first_downbeat=0.0, end=2.0)
        self.assertEqual(g.beats[:5], [0.0, 0.5, 1.0, 1.5, 2.0])

    def test_nh2_chord_marks_skip_broken_starts(self):
        from chords.theory import Chord
        g = BeatGrid(BEATS, 4, first_downbeat=0.0)
        tl = [N(start=math.nan, chord=Chord.parse("G")), N(start=math.inf, chord=Chord.parse("C")),
              N(start="x", chord=Chord.parse("D")), N(start=2.0, chord=Chord.parse("Em"))]
        marks = chord_marks(tl, g, 8)
        self.assertEqual([(b, s, f"{c}") for b, s, c in marks], [(1, 0, "Em")])

    def test_nh2_quantise_and_bars_are_capped(self):
        g = BeatGrid(BEATS, 4, first_downbeat=0.0)
        line = quantise(_notes((0, .5, 60), (1e8, 1e8 + 1, 62), (math.nan, 1, 64), (0.5, math.inf, 65)), g)
        self.assertEqual([x.midi for x in line], [60])
        self.assertLessEqual(len(bars_of(line, g, 10 ** 9)), MAX_BAR_COUNT)

    def test_nh2_layout_and_source_survive_broken_notes(self):
        from ui.notes_pdf import NotesLayout, _Note, build_notes_pdf
        src = _source(8)
        src.notes = src.notes + [_Note(-math.inf, 1.0, 60), _Note(1.0, math.inf, 62), _Note(1e9, 1e9 + 1, 64),
                                 _Note(math.nan, math.nan, 65)]
        src.duration = math.inf
        lay = self._quick(lambda: NotesLayout(src))
        self.assertLess(len(lay.bars), 50)
        self.assertTrue(self._quick(lambda: build_notes_pdf(src)).startswith(b"%PDF"))

    def test_nh2_notes_source_filters_non_finite_values(self):
        from ui.notes_pdf import notes_source
        good = N(start=0.0, end=.5, midi=60)
        melody = N(notes=[good, N(start=math.nan, end=1.0, midi=62), N(start=0.0, end=math.inf, midi=64),
                          N(start=1.0, end=1.5, midi=math.nan)], instruments=None, by_instrument=None)
        a = N(melody=melody, beats=list(BEATS), downbeats=[0.0], tempo_bpm=120.0, band=None,
              chords=[N(start=math.nan, chord=None), N(start=0.0, chord=None)])
        model = N(analysis=a, sheet=N(capo=0, played=N(title="t", artist=None), sounding_key=None, map=None),
                  options=N(transpose=0), beats=list(BEATS), tempo_factor=1.0, base=None,
                  current=N(title="t", duration_seconds=math.inf), shown_tempo=120.0, practice=None)
        src = notes_source(model, "lead")
        self.assertEqual([(n.start, n.end, n.midi) for n in src.notes], [(0.0, .5, 60)])
        self.assertEqual(len(src.timeline), 1)
        self.assertEqual(src.duration, 0.0)


class NotesAccidentalTest(unittest.TestCase):
    def test_nm12_tied_accidental_does_not_cover_the_new_bar(self):
        from chords.theory import MusicalKey
        from ui.notes_pdf import NotesLayout, NotesSource, _Note
        # C major: F# tied over the bar line (no sign on the tied part), then a fresh F# in the
        # same bar needs its sharp again
        ns = [_Note(1.5, 2.5, 66), _Note(3.0, 3.5, 66)]
        src = NotesSource(title="t", artist=None, instrument="violin", instrument_name="Violin", notes=ns,
                          beats=BEATS, first_downbeat=0.0, tempo=120, key=MusicalKey.parse("C"))
        lay = NotesLayout(src)
        bar1 = [(p.event.tied, p.acc) for p in lay.placed[1] if not p.event.is_rest]
        self.assertEqual(bar1[0], (True, None))
        self.assertEqual(bar1[-1], (False, 1))


class NotesEmptyLineTest(unittest.TestCase):
    def test_l10_no_notes_line_has_its_own_room(self):
        import cairo
        from ui.notes_pdf import EMPTY_NOTE_HEIGHT, NotesLayout, paginate
        cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
        full, empty = NotesLayout(_source(12)), NotesLayout(_source(0))
        top_full = paginate(cr, full)[0][0][0]
        top_empty = paginate(cr, empty)[0][0][0]
        self.assertAlmostEqual(top_empty - top_full, EMPTY_NOTE_HEIGHT)


CLOCK_SONG = "{title: Clock}\n{tempo: 120}\n[G]a [C]b [D]c [Em]d\n"


class SeekTest(unittest.TestCase):
    def test_l11_an_old_players_seek_leaves_the_new_one_alone(self):
        import asyncio
        from types import MethodType
        from ui.timeline_view import TimelineView
        with GLibLoop() as gl:
            futures = []

            def seek(_t):
                f = gl.loop.create_future()
                futures.append(f)
                return f
            old = N(duration=100.0, seek=seek)
            view = N(p=old, _seeking=False, _pending_seek=None, _disposed=False)
            view._next_seek = MethodType(TimelineView._next_seek, view)
            TimelineView.seek(view, 3.0)
            # another song: set_controller reset the state, the new player seeks now
            view.p = N(duration=100.0, seek=seek)
            view._seeking, view._pending_seek = True, 7.0
            futures[0].set_result(None)
            gl.loop.run_until_complete(asyncio.sleep(0))
            gl.loop.run_until_complete(asyncio.sleep(0))
            self.assertTrue(view._seeking)
            self.assertEqual(view._pending_seek, 7.0)


class CacheTest(unittest.TestCase):
    def test_l12_sprites_follow_the_font_and_the_theme_clears_them(self):
        import ui.chord_diagram as cd
        from ui import theme
        real = cd._family_now
        drawn = []
        try:
            cd._family_now = lambda: "Font A"
            a = cd.sprite(("r2-test",), 10, 10, lambda c, w, h: drawn.append(1))
            self.assertIs(cd.sprite(("r2-test",), 10, 10, lambda c, w, h: drawn.append(1)), a)
            cd._family_now = lambda: "Font B"
            b = cd.sprite(("r2-test",), 10, 10, lambda c, w, h: drawn.append(1))
            self.assertIsNot(a, b)
            self.assertEqual(len(drawn), 2)
        finally:
            cd._family_now = real
        self.assertIn(cd._theme_changed, theme._listeners)
        cd._theme_changed()
        self.assertEqual(cd._SPRITES, {})


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class PracticeRoundTwoTest(unittest.TestCase):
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

    def test_nm11_another_song_while_practice_shows(self):
        a = add_sheet(self.services.library, CLOCK_SONG, title="A")
        b = add_sheet(self.services.library, CLOCK_SONG.replace("Clock", "Other"), title="B")
        page = self.open(a)
        first = self.model.practice
        self.assertIs(page.c, first)
        self.loop.run(self.model.open(b.id))
        self.loop.pump(.3)
        self.assertIsNotNone(self.model.practice)
        self.assertIsNot(self.model.practice, first)
        self.assertIs(page.c, self.model.practice)
        self.assertIsNotNone(find(page.widget, "practice-play"), "the page is built again, not blank")

    def test_nm13_saved_setting_stays_in_charge(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG))
        self.model.on_setting = None
        page._on_setting = None
        page.hide_timeline_tooltips()
        self.assertFalse(page._tooltips_hidden_locally)
        self.assertFalse(page.show_timeline_tooltips)
        self.services.settings.set("timeline_tooltips", True)
        self.assertTrue(page.show_timeline_tooltips, "Settings turns them back on")

    def test_nm14_count_in_cancelled_by_hiding_shows_play_again(self):
        self.services.settings.set("practice_count_in", True)
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        page.toggle_play()
        self.assertEqual(page.counting(), 1)
        self.assertIn("count-in", find(page.widget, "practice-play").get_tooltip_text())
        page.reset_for_close()
        self.loop.pump(.05)
        self.assertIsNone(page.counting())
        self.assertTrue(find(page.widget, "practice-play").get_tooltip_text().startswith("Play"))

    def test_nm15_no_ghost_loop_after_cancel_or_rebuild(self):
        page = self.open(add_audio_song(self.services.library, analysis=band_analysis()))
        tv = page.timeline
        lane = tv.lanes["timeline-chords"]
        w = lane.get_width()
        lane.begin_loop(w * .3)
        lane._update(None, w / 4, 0)
        self.assertIsNotNone(tv.clock.loop_preview)
        lane.drag.emit("cancel", None)           # the desktop took the drag away
        self.assertIsNone(tv.clock.loop_preview)
        lane._end(None, w / 4, 0)                  # a drag-end after the cancel sets no loop
        self.assertIsNone(self.model.practice.loop_b)
        lane.begin_loop(w * .3)
        lane._update(None, w / 4, 0)
        tv.rebuild()
        self.assertIsNone(tv.clock.loop_preview, "a rebuild mid-drag leaves no preview")

    def test_nm15_big_chord_lane_drag_cleared(self):
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        page._lane_drag_begin(None, 20, 0)
        page._lane_drag_update(None, 80, 0)
        self.assertIsNotNone(page._stage_preview)
        page.rebuild(force=True)
        self.assertIsNone(page._stage_preview)
        self.assertIsNone(page._stage_drag)
        page._lane_drag_begin(None, 20, 0)
        page._lane_drag_update(None, 80, 0)
        page._clear_stage_drag(redraw=True)       # what the gesture's "cancel" does
        self.assertIsNone(page._stage_preview)

    def test_nm16_missed_release_never_locks_the_key(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        toggles = []
        page.toggle_play = lambda: toggles.append(1)
        now = [100.0]
        page._now = lambda: now[0]

        def press(t):
            now[0] = 100.0 + t
            page.on_key(Gdk.KEY_space)
        press(0)
        press(.05)                    # auto-repeat of a held key: swallowed
        self.assertEqual(len(toggles), 1)
        # the release was missed (focus elsewhere): taps without releases lose at most
        # REPEAT_IDLE from the press each time, never all of them (the old code: all of them)
        for t in (.3, .6, .95):
            press(t)
        self.assertEqual(len(toggles), 2, toggles)
        # releases seen again: every tap counts
        for t in (1.1, 1.3, 1.5):
            page._key_released(None, Gdk.KEY_space, 0, 0)
            press(t)
        self.assertEqual(len(toggles), 5, toggles)
        # focus loss forgets held keys: the next press counts at once
        page._keys_down.add("space")
        page._first_key["space"] = now[0]
        page._active_changed(N(is_active=lambda: False))
        self.assertEqual(page._keys_down, set())
        n = len(toggles)
        press(1.55)
        self.assertEqual(len(toggles), n + 1)
        page.reset_for_close()
        self.assertEqual(page._keys_down, set())
        press(1.6)
        self.assertEqual(len(toggles), n + 2)

    def test_nm16_release_watch_is_retried_on_a_key(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        page._unwatch_releases()
        self.assertIsNone(page._release_ctl)
        page.toggle_play = lambda: None
        page.on_key(Gdk.KEY_space)
        self.assertIsNotNone(page._release_ctl)
        self.assertIsNotNone(page._active_hook)

    def test_l12_release_stops_the_pulse_and_pop_end_timer(self):
        from gi.repository import GLib
        page = self.open(add_sheet(self.services.library, CLOCK_SONG), big=True)
        page._pulse_id = GLib.timeout_add(60000, lambda: True)
        self.model.close_song()
        self.loop.pump(.1)
        self.assertIsNone(page._pulse_id)
        end = GLib.timeout_add(60000, lambda: False)
        page._pop_timer = (object(), 0, end)
        page._pop_start = None
        page._pop_frame(object(), None)
        self.assertIsNone(page._pop_timer)
        self.assertIsNone(GLib.MainContext.default().find_source_by_id(end))

    def test_l8_sheet_ai_tooltip_follows_the_found_helpers(self):
        from ui.sheet_page import SheetPage
        self.loop.run(self.model.open(add_sheet(self.services.library, CLOCK_SONG).id))
        sheet = SheetPage(self.model, on_back=lambda: None, on_practice=lambda: None, on_ask_ai=lambda *a, **k: None)
        try:
            self.model.ai_helpers = []
            before = sheet._state_signature()
            self.model.ai_helpers = [{"id": "claude", "name": "Claude Code", "ready": True, "kind": "agent"}]
            self.assertTrue(self.model.ai_enabled)
            self.assertNotEqual(sheet._state_signature(), before, "helpers found: the AI button is built again")
        finally:
            sheet.dispose()

    def test_l12_glow_frame_drops_its_end_timer(self):
        from ui.timeline_view import GlowFrame
        g = GlowFrame()
        g.flash()
        self.assertIsNotNone(g._end)
        g._start = -1e9                 # the glow is over
        g._frame()
        self.assertIsNone(g._end)


if __name__ == "__main__":
    unittest.main()
