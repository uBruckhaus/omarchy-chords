"""Port of main_chords_test.dart and the simplifier parts of review3_test.dart's round 3
(the PracticeState test lives with the library tests)."""

import unittest

from chords.simplifier import Simplifier
from chords.song import TimedChord
from chords.theory import MusicalKey

STAND_BY_ME = [(0.00, 4.19, 'A'), (4.19, 8.20, 'F#m'), (8.20, 10.19, 'Bm'), (10.19, 12.14, 'Em'), (12.14, 13.64, 'Am7'), (13.64, 14.14, 'Asus2'), (14.14, 16.16, 'Am'), (16.16, 20.16, 'A'), (20.16, 21.71, 'F#m'), (21.71, 22.25, 'Asus2'), (22.25, 23.84, 'F#m'), (23.84, 24.36, 'F#sus4'), (24.36, 26.41, 'Bm'), (26.41, 26.92, 'Asus2'), (26.92, 28.42, 'E'), (28.42, 36.39, 'A'), (36.39, 37.87, 'F#m'), (37.87, 38.39, 'E'), (38.39, 39.91, 'F#m'), (39.91, 40.40, 'Bm'), (40.40, 42.35, 'D'), (42.35, 44.41, 'E'), (44.41, 47.40, 'A'), (47.40, 48.40, 'E'), (48.40, 52.43, 'A'), (52.43, 53.93, 'F#m'), (53.93, 54.44, 'Esus2'), (54.44, 56.48, 'F#m'), (56.48, 58.47, 'D'), (58.47, 60.45, 'E'), (60.45, 62.46, 'Am7'), (62.46, 68.50, 'A'), (68.50, 72.50, 'F#m'), (72.50, 74.54, 'D'), (74.54, 76.56, 'E'), (76.56, 84.61, 'A'), (84.61, 86.15, 'F#m'), (86.15, 86.63, 'E'), (86.63, 88.54, 'F#m'), (88.54, 90.59, 'D'), (90.59, 92.66, 'E'), (92.66, 96.21, 'A'), (96.21, 96.70, 'E'), (96.70, 100.74, 'A'), (100.74, 102.21, 'F#m'), (102.21, 102.74, 'Esus2'), (102.74, 104.75, 'F#m'), (104.75, 106.75, 'D'), (106.75, 108.76, 'E'), (108.76, 116.82, 'A'), (116.82, 118.32, 'F#m'), (118.32, 118.84, 'C#m'), (118.84, 120.85, 'F#m'), (120.85, 122.83, 'D'), (122.83, 124.84, 'E'), (124.84, 132.90, 'A'), (132.90, 136.94, 'F#m'), (136.94, 138.91, 'D'), (138.91, 140.93, 'E'), (140.93, 142.93, 'A'), (142.93, 144.95, 'Amaj7'), (144.95, 148.96, 'A'), (148.96, 152.99, 'F#m'), (152.99, 154.97, 'D'), (154.97, 156.97, 'E'), (156.97, 160.45, 'A'), (160.45, 160.95, 'E'), (160.95, 163.93, 'A'), (163.93, 168.94, 'F#m'), (168.94, 170.92, 'D'), (170.92, 172.94, 'E'), (172.94, 175.96, 'A'), (175.96, 177.52, 'N')]


def timeline(rows):
    return [TimedChord(start=a, end=b, label=l) for a, b, l in rows]


class MainChordsTest(unittest.TestCase):
    def test_real_detection(self):
        t = timeline(STAND_BY_ME)
        self.assertGreater(len({x.label for x in t}), 8)
        bar = 1.9960
        key = MusicalKey.parse("A")
        self.assertEqual([str(c) for c in Simplifier.main_chords(t, bar_seconds=bar, key=key)], ["A", "F#m", "D", "E"])
        clean = Simplifier.clean_timeline(t, bar_seconds=bar, key=key)
        self.assertEqual(clean[0].start, t[0].start)
        self.assertEqual(clean[-1].end, t[-1].end)
        for i in range(1, len(clean)):
            self.assertAlmostEqual(clean[i].start, clean[i - 1].end, delta=1e-6)
            self.assertFalse(clean[i].chord == clean[i - 1].chord and clean[i].chord is not None)

    def test_folding_rules(self):
        rows = [(0, 8, 'G'), (8, 9, 'Gsus4'), (9, 16, 'G'), (16, 24, 'C'), (24, 25, 'Bm'), (25, 32, 'D'),
                (32, 34, 'Am7'), (34, 42, 'Em'), (42, 50, 'C'), (50, 58, 'D')]
        clean = Simplifier.clean_timeline(timeline(rows), bar_seconds=2, key=MusicalKey.parse("G"))
        self.assertEqual([f"{t.label}@{t.start:.0f}" for t in clean],
                         ['G@0', 'C@16', 'D@24', 'C@32', 'Em@34', 'C@42', 'D@50'])

    def test_two_bars_in_a_row_stays_and_no_chords_unchanged(self):
        rows = [(0, 40, 'A'), (40, 44, 'Bb'), (44, 100, 'D')]
        self.assertEqual([str(c) for c in Simplifier.main_chords(timeline(rows), bar_seconds=2)], ['A', 'Bb', 'D'])
        none = timeline([(0, 2, 'N'), (2, 4, 'N')])
        self.assertEqual([t.label for t in Simplifier.clean_timeline(none, bar_seconds=2)], ['N', 'N'])
        self.assertEqual(Simplifier.bar_seconds([0, .5, 1, 1.5, 2]), 2.0)
        self.assertEqual(Simplifier.bar_seconds([], tempo=120), 2.0)
        self.assertEqual(Simplifier.bar_seconds([]), 2.0)

    # review3 round 3
    def test_stray_chord_between_silences_judged_by_tones(self):
        clean = Simplifier.clean_timeline(timeline([(0, 20, 'A'), (20, 30, 'N'), (30, 31, 'E7'), (31, 40, 'N'),
                                                    (40, 60, 'A'), (60, 80, 'E')]),
                                          bar_seconds=2, key=MusicalKey.parse("A"))
        self.assertEqual(next(t for t in clean if t.start == 30).label, 'E')

    def test_no_chord_never_joined_and_gap_breaks_run(self):
        clean = Simplifier.clean_timeline(timeline([(0, 20, 'G'), (20, 22, 'N'), (22, 24, 'N')]), bar_seconds=2)
        self.assertEqual([t.label for t in clean], ['G', 'N', 'N'])
        gapped = Simplifier.main_chords(timeline([(0, 2, 'Bb'), (10, 12, 'Bb'), (12, 112, 'A')]), bar_seconds=2)
        self.assertEqual([str(c) for c in gapped], ['A'])


if __name__ == "__main__":
    unittest.main()
