"""Port of the BoundedLineSplitter group of review3_test.dart."""

import unittest

from chords.line_splitter import BoundedLineSplitter


class BoundedLineSplitterTest(unittest.TestCase):
    def test_never_holds_more_than_max_line_chars(self):
        lines = []
        sp = BoundedLineSplitter(max_line_chars=256, on_line=lines.append)
        sp.add("a" * 200)
        self.assertEqual((sp.buffered_length, sp.is_discarding), (200, False))
        sp.add("b" * 56)
        self.assertEqual((sp.buffered_length, sp.is_discarding), (256, False))
        sp.add("c")
        self.assertEqual((sp.buffered_length, sp.is_discarding), (0, True))
        for _ in range(1000):
            sp.add("d" * 1024)
            self.assertLessEqual(sp.buffered_length, 256)
        sp.add("\nok line\n")
        self.assertEqual((sp.buffered_length, sp.is_discarding), (0, False))
        self.assertEqual(lines, ["ok line"])

    def test_line_ends_and_exact_limit(self):
        lines = []
        sp = BoundedLineSplitter(max_line_chars=8, on_line=lines.append)
        sp.add("12345678\r")
        sp.add("\nabc\rdef\n")
        sp.add("123456789\n")
        sp.add("tail")
        sp.close()
        self.assertEqual(lines, ["12345678", "abc", "def", "tail"])
        dropped = []
        sp2 = BoundedLineSplitter(max_line_chars=4, on_line=dropped.append)
        sp2.add("toolong")
        sp2.close()
        self.assertEqual(dropped, [], "a too-long last line is not given out on close")

    def test_crlf_in_one_chunk_and_empty_lines(self):
        lines = []
        sp = BoundedLineSplitter(max_line_chars=16, on_line=lines.append)
        sp.add("a\r\nb\n\nc")
        sp.close()
        self.assertEqual(lines, ["a", "b", "", "c"])


if __name__ == "__main__":
    unittest.main()
