"""Timeline geometry, the clock, lane heights and the lane painters (timeline_test.dart parts)."""
import unittest

from tests.ui_sheet.helpers import (SCHEME, FakeClock, FakePlayer, close_to, count_color, pixel, surface,
                                    timeline_of)

from chords.band import BassTabNote, DrumHit, DrumKind, ViolinNote
from chords.melody import MelodyNote, MelodySection, MelodySectionKind
from chords.tab import TabMapper
from ui.band_lanes import (BassLanePainter, DrumsLanePainter, KeysLanePainter, ViolinLanePainter, roman_position,
                           spell_midi)
from ui.timeline_view import (PLAY_LINE_AT, ChordsLanePainter, SoloLanePainter, TimelineClock, TimelineGeometry,
                              TimelineView, first_note_from)


def melody_player(t=0.0):
    p = FakePlayer(timeline_of(["G", "Em", "C", "D"] * 4), beats=[i * .5 for i in range(64)], t=t)
    notes = [MelodyNote(start=2.0, end=2.4, midi=64), MelodyNote(start=8.0, end=8.5, midi=64),
             MelodyNote(start=8.5, end=9.0, midi=67), MelodyNote(start=9.0, end=10.5, midi=69),
             MelodyNote(start=10.5, end=11.0, midi=71), MelodyNote(start=21.0, end=21.5, midi=60)]
    p.tab = list(TabMapper.map(notes, drop_out_of_range=True))
    p.talks = [MelodySection(start=20, end=24, kind=MelodySectionKind.speech)]
    p.in_talk = [any(s.contains_time(n.start) for s in p.talks) for n in p.tab]
    p.solos = [MelodySection(start=8, end=12, kind=MelodySectionKind.solo)]
    return p


class GeometryTest(unittest.TestCase):
    def test_time_and_x(self):
        g = TimelineGeometry(1000, 8, 10)
        self.assertEqual(g.play_x, 1000 * PLAY_LINE_AT)
        self.assertEqual(g.x_of(10), g.play_x)
        self.assertAlmostEqual(g.time_at(g.x_of(13.25)), 13.25)
        self.assertAlmostEqual(g.pixels_per_second, 125)
        self.assertLess(g.from_, 10 - 8 * PLAY_LINE_AT)
        self.assertGreater(g.to, 10 + 8 * (1 - PLAY_LINE_AT))

    def test_first_note_from(self):
        p = melody_player()
        self.assertEqual(first_note_from(p.tab, 0), 0)
        self.assertEqual(first_note_from(p.tab, 8.2), 2)
        self.assertEqual(first_note_from(p.tab, 99), len(p.tab))

    def test_lanes_never_ask_for_more_height_than_there_is(self):
        for scale in (1.0, 1.5, 2.0, 3.0):
            h = 100.0
            while h <= 1000:
                chords, solo, fits = TimelineView.lane_heights(h, scale)
                self.assertGreaterEqual(solo, SoloLanePainter.min_height(scale) - 1e-9)
                if fits:
                    self.assertLessEqual(chords + solo + 14 * scale * 1.6 * 2 + 8, h + 1e-9, f"{h} × {scale}")
                h += 0.5

    def test_uniform_lane_height(self):
        h, fits = TimelineView.uniform_lane_height(800, 1.0, max_cards_in_col=3, max_open_in_col=3, max_min_h=112)
        self.assertTrue(fits)
        self.assertLessEqual(3 * (h + TimelineView.header_height() + 3) + 2 * 8, 800 + 3)
        h, fits = TimelineView.uniform_lane_height(800, 1.0, max_cards_in_col=1, max_open_in_col=1, max_min_h=100)
        self.assertEqual(h, 340, "one open card at most 340")
        h, fits = TimelineView.uniform_lane_height(200, 1.0, max_cards_in_col=4, max_open_in_col=4, max_min_h=112)
        self.assertFalse(fits)
        self.assertGreaterEqual(h, 155)


class ClockTest(unittest.TestCase):
    def test_runs_on_between_reports_never_past_b_and_snaps_in_reduced_motion(self):
        p = melody_player(t=4.0)
        clock = TimelineClock(p)
        seen = []
        clock.add_listener(lambda: seen.append(clock.t))
        self.assertEqual(clock.t, 4.0)
        p.playing = True
        clock._state()
        self.assertTrue(clock.running)
        clock.tick(0.1)
        self.assertAlmostEqual(clock.t, 4.1)
        clock.tick(1.0)
        self.assertAlmostEqual(clock.t, 4.25, msg="never more than a quarter second ahead")
        # a report: anchored there
        p.position.value = 5.0
        clock._reported()
        self.assertEqual(clock.t, 5.0)
        p.loop_a, p.loop_b = 2.0, 5.1
        clock.tick(1.2)
        self.assertLessEqual(clock.t, 5.1)
        p.playing = False
        clock._state()
        self.assertFalse(clock.running)
        self.assertEqual(clock.t, 5.0)
        # reduced motion: shown at the beat
        p.position.value = 5.3
        clock.reduced = True
        self.assertEqual(clock.t, 5.0)
        self.assertEqual(clock.highlight, 5.3, "what is lit follows the player")
        self.assertTrue(seen)
        clock.dispose()

    def test_slower_speed_runs_on_from_where_the_lanes_are(self):
        p = melody_player(t=1.0)
        clock = TimelineClock(p)
        p.playing = True
        clock._state()
        clock.tick(0.2)
        self.assertAlmostEqual(clock.t, 1.2)
        p.speed = .5
        clock._state()
        clock.tick(0.4)
        self.assertAlmostEqual(clock.t, 1.3, msg="no jump back: 1.2 + 0.2 s × 0.5")
        clock.dispose()


class ChordsLaneTest(unittest.TestCase):
    def test_current_block_in_the_accent_and_the_next_pulses_in_the_last_beat(self):
        p = melody_player()
        clock = FakeClock(p, 1.0)
        names = [f"{c.chord}" for c in p.timeline]
        painter = ChordsLanePainter(clock, 8.0, SCHEME, names)
        self.assertEqual(painter.current, 0)
        self.assertIsNone(painter.pulse)
        clock.t = 1.75
        idx, amount = painter.pulse
        self.assertEqual(idx, 1)
        self.assertTrue(0 <= amount <= 1)
        clock.reduced = True
        self.assertEqual(painter.pulse, (1, 1.0))
        clock.reduced = False
        s, cr = surface(800, 160)
        painter.paint(cr, 800, 160)
        # just right of the play line, inside the current block: the accent
        self.assertTrue(close_to(pixel(s, int(800 * PLAY_LINE_AT) + 20, 150), SCHEME["primary"], 50))

    def test_piano_and_bass_modes_and_compact_blocks(self):
        p = melody_player()
        names = [f"{c.chord}" for c in p.timeline]
        for mode in ("guitar", "piano", "bass"):
            for h in (60, 200):
                s, cr = surface(700, h)
                ChordsLanePainter(FakeClock(p, 3.0), 4.0, SCHEME, names, chord_mode=mode).paint(cr, 700, h)
                self.assertGreater(count_color(s, SCHEME["primary"], 40), 10, f"{mode} {h}")


class SoloLaneTest(unittest.TestCase):
    def test_the_note_under_the_play_line_is_lit_talking_never(self):
        p = melody_player()
        clock = FakeClock(p, 9.5)
        painter = SoloLanePainter(clock, 8.0, SCHEME)
        self.assertEqual(painter.current, 3, "the sustained A4")
        clock.t = 21.2
        self.assertEqual(painter.current, -1, "a note while someone talks is never lit")
        clock.t = 9.5
        s, cr = surface(800, 140)
        painter.paint(cr, 800, 140)
        self.assertGreater(count_color(s, SCHEME["primary"], 40), 5)

    def test_chips_on_the_top_and_bottom_strings_stay_inside(self):
        p = melody_player()
        painter = SoloLanePainter(FakeClock(p, 0), 8.0, SCHEME)
        for h in (SoloLanePainter.min_height(), 140, 300):
            chip = painter.chip_height(h)
            self.assertGreaterEqual(painter.string_y(5, h) - chip / 2, -1e-9)
            self.assertLessEqual(painter.string_y(0, h) + chip / 2, h + 1e-9)


class BandLanesTest(unittest.TestCase):
    def test_bass_drums_violin_keys_paint_and_light(self):
        p = melody_player()
        p.bass_tab = [BassTabNote(start=1.0, end=2.0, string=0, fret=3, midi=31, velocity=.8),
                      BassTabNote(start=2.0, end=3.0, string=1, fret=2, midi=35, velocity=.8)]
        p.drums = [DrumHit(time=1.0, kind=DrumKind.kick, velocity=.9), DrumHit(time=1.5, kind=DrumKind.snare, velocity=.5),
                   DrumHit(time=1.25, kind=DrumKind.hat, velocity=.3)]
        p.drums.sort(key=lambda h: h.time)
        p.violin_notes = [ViolinNote(start=1.0, end=2.0, string=2, semitones=0, midi=69, velocity=.8)]
        p.violin_in_talk = [False]
        p.melody["keys"] = [MelodyNote(start=1.0, end=2.0, midi=60), MelodyNote(start=2.0, end=2.5, midi=67)]
        clock = FakeClock(p, 1.5)
        lanes = [BassLanePainter(clock, 4.0, SCHEME), DrumsLanePainter(clock, 4.0, SCHEME),
                 ViolinLanePainter(clock, 4.0, SCHEME), KeysLanePainter(clock, 4.0, SCHEME)]
        self.assertEqual(lanes[0].current, 0)
        self.assertEqual(lanes[2].current, 0)
        self.assertEqual(lanes[3].current, 0)
        for lane in lanes:
            s, cr = surface(600, 120)
            lane.paint(cr, 600, 120)
            self.assertGreater(count_color(s, SCHEME["primary"], 40), 3, type(lane).__name__)
        self.assertEqual(DrumsLanePainter.row_of(DrumKind.hat), 0)
        self.assertEqual(DrumsLanePainter.row_of(DrumKind.kick), 2)

    def test_spelling(self):
        self.assertEqual(spell_midi(69), "A4")
        self.assertEqual(spell_midi(66), "F#4")
        self.assertEqual(spell_midi(70, prefer_flat=True), "Bb4")
        self.assertEqual(roman_position(5), "V")
        self.assertEqual(roman_position(2), "")


if __name__ == "__main__":
    unittest.main()
