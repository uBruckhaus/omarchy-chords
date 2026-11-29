"""Unit tests for `engine.analysis.chords`."""

from __future__ import annotations

import unittest

from engine.analysis.chords import (
    N_STATE,
    N_STATES,
    Key,
    Segment,
    decode,
    find_key,
    label,
    scores,
)


class TestChords(unittest.TestCase):
    def _seg(self, pcs: list[int], bass: int) -> Segment:
        treble = [0.0] * 12
        for p in pcs:
            treble[p] = 1.0
        b = [0.0] * 12
        b[bass] = 1.0
        return Segment(start=0.0, end=1.0, treble=treble, bass=b, energy=1.0)

    def _best(self, s: Segment) -> str:
        sc = scores([s], None)
        st = max(range(N_STATES), key=lambda i: sc[0][i])
        return label(st, False)

    def test_templates_pick_qualities(self) -> None:
        self.assertEqual(self._best(self._seg([0, 4, 7], 0)), "C")
        self.assertEqual(self._best(self._seg([9, 0, 4], 9)), "Am")
        self.assertEqual(self._best(self._seg([2, 6, 9, 0], 2)), "D7")
        self.assertEqual(self._best(self._seg([9, 0, 4, 7], 9)), "Am7")
        self.assertEqual(self._best(self._seg([5, 9, 0, 4], 5)), "Fmaj7")
        self.assertEqual(self._best(self._seg([2, 7, 9], 2)), "Dsus4")
        self.assertEqual(self._best(self._seg([2, 4, 9], 2)), "Dsus2")

    def test_viterbi_suppresses_single_flicker(self) -> None:
        c = self._seg([0, 4, 7], 0)
        segs = []
        for i in range(9):
            tr = list(c.treble)
            if i == 4:
                tr[2] = 0.9
                tr[0] = 0.6
            segs.append(Segment(start=float(i), end=float(i + 1), treble=tr, bass=list(c.bass), energy=1.0))
        spans, _ = decode(segs, None, None)
        self.assertEqual(len(spans), 1, f"{spans}")
        self.assertEqual(label(spans[0].state, False), "C")

    def test_key_of_scales(self) -> None:
        c = [0.0] * 12
        for pc, w in ((7, 3.0), (9, 1.0), (11, 2.0), (0, 1.0), (2, 2.5), (4, 1.0), (6, 1.0)):
            c[pc] = w
        k = find_key(c)
        self.assertIsNotNone(k)
        assert k is not None
        self.assertEqual((k.root, k.minor), (7, False))
        self.assertEqual(k.root_name(), "G")

        c = [0.0] * 12
        for pc, w in ((9, 3.0), (11, 1.0), (0, 2.5), (2, 1.0), (4, 2.5), (5, 1.0), (8, 1.0)):
            c[pc] = w
        k = find_key(c)
        self.assertIsNotNone(k)
        assert k is not None
        self.assertEqual((k.root, k.minor), (9, True))

    def test_key_spelling(self) -> None:
        self.assertEqual(Key(root=10, minor=False, confidence=1.0).root_name(), "Bb")
        self.assertEqual(Key(root=6, minor=False, confidence=1.0).root_name(), "F#")
        self.assertEqual(Key(root=1, minor=True, confidence=1.0).root_name(), "C#")
        self.assertEqual(label(10, True), "Bb")
        self.assertEqual(label(N_STATE, True), "N")


if __name__ == "__main__":
    unittest.main()
