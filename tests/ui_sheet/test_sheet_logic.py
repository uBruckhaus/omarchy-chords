"""The sheet's logic (lead_sheet_test.dart, sheet_test.dart's pure parts) and the PDF export."""
import os
import re
import tempfile
import zlib
import unittest

from tests.ui_sheet.helpers import SHEET_TEXT, TempHome

from chords.formats import ChordPro
from chords.simplifier import Simplifier
from chords.song import TimedChord
from chords.theory import Chord
from ui.model import SheetOptions, SoloTab, compute_sheet
from ui.pdf_export import (PAPER, build_sheet_pdf, chord_line_for, home_short, lead_sheet_rows, pdf_facts,
                           tab_staves)
from ui.sheet_page import bars_per_row, diagram_width, line_pieces, sheet_blocks


def strays():
    names = ["G", "G", "C", "C", "D", "D", "Em", "Em"]
    out = []
    for i in range(24):
        out.append(TimedChord(start=i * 2.0, end=i * 2.0 + 2, chord=Chord.parse(names[i % 8])))
    return out, [i * .5 for i in range(96)], [i * 2.0 for i in range(24)]


def _expanded(pdf: bytes) -> bytes:
    """The PDF with its compressed (object) streams inflated, so page objects can be read."""
    out = [pdf]
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", pdf, re.S):
        try:
            out.append(zlib.decompress(m.group(1)))
        except zlib.error:
            pass
    return b"\n".join(out)


def page_boxes(pdf: bytes):
    """The MediaBox of every page."""
    data = _expanded(pdf)
    return [tuple(float(x) for x in m.groups()) for m in
            re.finditer(rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\]", data)]


def page_count(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b", _expanded(pdf)))


class BlocksTest(unittest.TestCase):
    def test_grid_section_is_one_bar_per_line_elsewhere_three_plus_chords_a_bar_each(self):
        chords, beats, downbeats = strays()
        grid = Simplifier.from_timeline(chords, beats, downbeats=downbeats).sections
        self.assertEqual(len(grid), 1)
        blocks = sheet_blocks(grid[0])
        self.assertEqual(len(blocks), 1)
        self.assertIsInstance(blocks[0], list)
        self.assertEqual(len(blocks[0]), 24)
        mixed = ChordPro.parse("[G] [D] [Em] [C]\n[G]Words [C]here\n[A] [E]").sections[0]
        b = sheet_blocks(mixed)
        self.assertEqual(len(b), 3)
        self.assertEqual(len(b[0]), 4, "four chords, four bars")
        self.assertFalse(isinstance(b[1], list))
        self.assertEqual(len(b[2]), 1)
        self.assertEqual(len(b[2][0]), 2, "two chords, one bar")
        self.assertEqual([bars_per_row(400), bars_per_row(900)], [2, 4])

    def test_diagram_width(self):
        self.assertEqual([diagram_width(300), diagram_width(2000)], [96, 140])
        self.assertGreaterEqual(diagram_width(1180), 110)

    def test_line_pieces_put_each_chord_over_its_word(self):
        line = ChordPro.parse("Oh [G]hello [Em]big world").sections[0].lines[0]
        pieces = line_pieces(line)
        self.assertEqual("".join(w for _c, w in pieces), line.lyrics)
        self.assertEqual(pieces[0], (None, "Oh "))
        self.assertEqual((f"{pieces[1][0]}", pieces[1][1]), ("G", "hello "))
        self.assertEqual(f"{pieces[2][0]}", "Em")
        self.assertIsNone(pieces[3][0])
        # a chord at the very end of the words still shows
        end = ChordPro.parse("la la[D]").sections[0].lines[0]
        self.assertEqual(f"{line_pieces(end)[-1][0]}", "D")


class PdfLogicTest(unittest.TestCase):
    def test_rows_four_bars_with_bar_lines(self):
        bars = [[Chord.parse(c)] for c in ["A", "A", "F#m", "F#m", "D", "E"]]
        rows = lead_sheet_rows(bars, lambda c: f"{c}")
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0].startswith("| A "))
        self.assertEqual(rows[0].count("|"), 5)
        self.assertTrue(rows[-1].strip().endswith("|"))

    def test_chord_line_keeps_every_chord_over_its_word(self):
        line = ChordPro.parse("[G]Hi [Cmaj7][D]there").sections[0].lines[0]
        top, lyric = chord_line_for(line, lambda c: f"{c}")
        self.assertTrue(top.startswith("G"))
        self.assertGreater(top.index("D"), top.index("Cmaj7") + 4)
        self.assertTrue(lyric.strip().startswith("Hi"))

    def test_tab_staves_and_facts(self):
        self.assertEqual(tab_staves(["e|--", "B|--", "", "", "e|-3", "B|--", ""]), [["e|--", "B|--"], ["e|-3", "B|--"]])
        song = ChordPro.parse("{key: A}\n{capo: 2}\n{tempo: 100}\n[G]a [C]b")
        facts = pdf_facts(compute_sheet(song, SheetOptions()), song, tempo=50)
        self.assertEqual(facts, ["Key A", "Capo 2", "50 BPM"])
        self.assertEqual(home_short(os.path.join(os.path.expanduser("~"), "x.pdf")), "~/x.pdf")


class PdfTest(unittest.TestCase):
    def test_a4_and_letter_with_title_chords_and_lyrics(self):
        song = ChordPro.parse(SHEET_TEXT)
        sheet = compute_sheet(song, SheetOptions())
        for paper in ("a4", "letter"):
            data = build_sheet_pdf(sheet, song, paper=paper)
            self.assertTrue(data.startswith(b"%PDF-"))
            self.assertGreater(len(data), 1000)
            boxes = page_boxes(data)
            self.assertTrue(boxes)
            w, h = PAPER[paper]
            for _x, _y, bw, bh in boxes:
                self.assertAlmostEqual(bw, w, delta=1)
                self.assertAlmostEqual(bh, h, delta=1)

    def test_long_song_with_solos_flows_onto_more_pages(self):
        text = "{title: Long}\n" + "\n".join(f"[G]line {i} [C]words [D]more" for i in range(150))
        song = ChordPro.parse(text)
        solos = [SoloTab(start=8, end=12, lines=["e|-0-3-|", "B|-----|", "G|-----|", "D|-----|", "A|-----|", "E|-----|"])]
        data = build_sheet_pdf(compute_sheet(song, SheetOptions()), song, solos=solos, left_handed=True)
        self.assertGreater(page_count(data), 1)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "Long.pdf")
            with open(path, "wb") as f:
                f.write(data)
            with open(path, "rb") as f:
                self.assertEqual(f.read(5), b"%PDF-")

    def test_export_writes_pdf_and_cho_into_the_export_folder(self):
        from tests.ui_sheet.helpers import GLibLoop, add_sheet, make_model
        from ui.pdf_export import export_sheet
        with TempHome() as home, GLibLoop() as loop:
            model, services = make_model()
            entry = add_sheet(services.library, SHEET_TEXT)
            loop.run(model.open(entry.id))
            notices = []
            model.notices.listen(lambda n: notices.append(getattr(n, "text", n)))
            path = loop.run(export_sheet(model))
            self.assertIsNotNone(path)
            self.assertTrue(path.startswith(home.dir), "never the real ~/Documents")
            folder = services.export_dir
            self.assertEqual(sorted(os.listdir(folder)), ["Easy Song.cho", "Easy Song.pdf"])
            with open(os.path.join(folder, "Easy Song.pdf"), "rb") as f:
                self.assertEqual(f.read(4), b"%PDF")
            with open(os.path.join(folder, "Easy Song.cho"), encoding="utf-8") as f:
                self.assertIn("[G]", f.read())
            loop.pump(.05)
            self.assertTrue(any("Easy Song.pdf" in f"{t}" for t in notices), notices)


if __name__ == "__main__":
    unittest.main()
