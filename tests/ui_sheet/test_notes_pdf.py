"""Notes PDF: the quantiser (ui/notes_quantise.py), the clefs, the pages and the export."""
import os
import unittest
from types import SimpleNamespace as N

from tests.ui_sheet.helpers import HAS_DISPLAY, GLibLoop, TempHome, add_audio_song, band_analysis, make_model

from ui.notes_quantise import (BeatGrid, GridNote, bars_of, beam_groups, chord_marks, quantise, split_value)

BEATS = [i * .5 for i in range(33)]  # 120 BPM, 8 bars of 4/4


def grid(beats=BEATS, **kw):
    return BeatGrid(beats, 4, first_downbeat=kw.pop("first_downbeat", 0.0), **kw)


def notes(*spec):
    return [N(start=a, end=b, midi=m) for a, b, m in spec]


def events(bar):
    return [(e.slot, e.value, e.midi, e.tie, e.tied) for e in bar.events]


class QuantiseTest(unittest.TestCase):
    def test_on_grid_notes_keep_their_slots(self):
        g = grid()
        line = quantise(notes((0, .5, 60), (.5, .75, 62), (.75, 1.0, 64), (1.0, 2.0, 65)), g)
        self.assertEqual([(x.onset, x.end, x.midi) for x in line], [(0, 4, 60), (4, 6, 62), (6, 8, 64), (8, 16, 65)])
        bar = bars_of(line, g)[0]
        self.assertEqual(events(bar), [(0, 4, 60, False, False), (4, 2, 62, False, False), (6, 2, 64, False, False),
                                       (8, 8, 65, False, False)])
        self.assertEqual(beam_groups(bar), [[1, 2]])

    def test_slightly_early_and_late_onsets_snap(self):
        g = grid()
        line = quantise(notes((.97, 1.46, 60), (1.53, 2.04, 62), (2.02, 2.49, 64)), g)
        self.assertEqual([(x.onset, x.end) for x in line], [(8, 12), (12, 16), (16, 20)])

    def test_tie_across_the_bar_line(self):
        g = grid()
        line = quantise(notes((1.5, 2.5, 67)), g)  # beat 4 of bar 1 into beat 1 of bar 2
        bars = bars_of(line, g)
        self.assertEqual(events(bars[0])[-1], (12, 4, 67, True, False))
        self.assertEqual(events(bars[1])[0], (0, 4, 67, False, True))

    def test_rests_fill_the_gaps_and_an_empty_bar_is_one_rest(self):
        g = grid()
        line = quantise(notes((.25, .5, 60), (4.0, 4.5, 62)), g)
        bars = bars_of(line, g)
        self.assertEqual(events(bars[0])[:3], [(0, 2, None, False, False), (2, 2, 60, False, False),
                                               (4, 4, None, False, False)])
        self.assertEqual(events(bars[0])[3:], [(8, 8, None, False, False)])
        self.assertTrue(bars[1].events[0].bar_rest)
        self.assertEqual(len(bars[1].events), 1)
        self.assertEqual(events(bars[2])[0], (0, 4, 62, False, False))

    def test_overlaps_become_one_line_the_top_note_wins(self):
        g = grid()
        line = quantise(notes((0, 1.0, 60), (0, .5, 67), (.5, 1.5, 64)), g)
        self.assertEqual([(x.onset, x.end, x.midi) for x in line], [(0, 4, 67), (4, 12, 64)])

    def test_too_short_notes_are_dropped_small_gaps_closed(self):
        g = grid()
        line = quantise(notes((0, .03, 60), (.5, .69, 62), (.75, 1.0, 64)), g)
        self.assertEqual([(x.onset, x.end, x.midi) for x in line], [(4, 6, 62), (6, 8, 64)])

    def test_written_values_show_the_beat(self):
        self.assertEqual(split_value(0, 16), [16])
        self.assertEqual(split_value(0, 12), [12])  # dotted half from beat 1
        self.assertEqual(split_value(4, 8), [4, 4])  # never a half across the middle
        self.assertEqual(split_value(1, 7), [3, 4])  # dotted 8th to the beat, then a quarter
        self.assertEqual(split_value(2, 14), [2, 4, 8])
        self.assertEqual(split_value(0, 6), [6])
        self.assertEqual(split_value(1, 3, rest=True), [1, 2])  # rests never dotted, on their grid
        self.assertEqual(split_value(0, 12, rest=True), [8, 4])
        self.assertEqual(split_value(0, 12, beats_per_bar=3), [12])

    def test_grid_pads_a_pickup_and_extends(self):
        g = BeatGrid([1.0 + i * .5 for i in range(10)], 4, first_downbeat=2.0, end=9.0)
        self.assertAlmostEqual(g.time_to_slot(2.0), 4 * 4)  # bar 1 starts at the first downbeat
        self.assertAlmostEqual(g.slot_to_time(0), 0.0)
        self.assertGreaterEqual(g.beats[-1], 9.0)
        self.assertEqual((len(g.beats) - 1) % 4, 0)
        none = BeatGrid([], 4, tempo_bpm=60)
        self.assertAlmostEqual(none.time_to_slot(1.0), 4)

    def test_chord_marks_at_their_beat_without_repeats(self):
        from chords.theory import Chord
        g = grid()
        tl = [N(start=0.02, chord=Chord.parse("G")), N(start=1.0, chord=Chord.parse("G")),
              N(start=2.48, chord=Chord.parse("D")), N(start=3.0, chord=None)]
        marks = [(b, s, f"{c}") for b, s, c in chord_marks(tl, g, 8)]
        self.assertEqual(marks, [(0, 0, "G"), (1, 4, "D")])

    def test_grid_note_length(self):
        self.assertEqual(GridNote(2, 7, 60).length, 5)


class ClefTest(unittest.TestCase):
    def test_clef_per_instrument(self):
        from ui.notation_lane import NotationClef
        from ui.notes_pdf import clef_for_notes
        low, high = notes((0, 1, 50), (1, 2, 52)), notes((0, 1, 72), (1, 2, 74))
        for inst in ("guitar", "guitar1", "guitar2", "guitar3"):
            self.assertEqual(clef_for_notes(inst, high), NotationClef.treble8vb)
        for inst in ("violin", "saxophone", "trumpet", "flute", "keys"):
            self.assertEqual(clef_for_notes(inst, low), NotationClef.treble)
        self.assertEqual(clef_for_notes("bass", low), NotationClef.bass8vb)
        self.assertEqual(clef_for_notes("lead", low), NotationClef.treble8vb)
        self.assertEqual(clef_for_notes("lead", high), NotationClef.treble)


def _source(n_notes=400, inst="guitar1", **kw):
    from chords.theory import Chord, MusicalKey
    from ui.notes_pdf import NotesSource, _Note, instrument_label
    beats = [i * .5 for i in range(n_notes + 8)]
    pitches = [64, 66, 67, 69, 71, 72, 74, 76] if inst != "bass" else [40, 43, 45, 47]
    ns = [_Note(i * .5 + (.01 if i % 3 else -.01), i * .5 + (.24 if i % 2 else .45), pitches[i % len(pitches)])
          for i in range(n_notes)]
    tl = [N(start=i * 2.0, chord=Chord.parse(("G", "D", "Em", "C")[i % 4])) for i in range(n_notes // 4)]
    tab = "guitar" if inst.startswith("guitar") else ("bass" if inst == "bass" else None)
    return NotesSource(title="Long Song", artist="Band", instrument=inst, instrument_name=instrument_label(inst),
                       notes=ns, beats=beats, first_downbeat=0.0, tempo=120.0, key=MusicalKey.parse("G"),
                       timeline=tl, tab=tab, **kw)


def _pdf_pages(data: bytes) -> int:
    from tests.ui_sheet.test_sheet_logic import page_count
    return page_count(data)


def _media_box(data: bytes):
    from tests.ui_sheet.test_sheet_logic import page_boxes
    boxes = {b[2:] for b in page_boxes(data)}
    assert len(boxes) == 1, boxes
    return boxes.pop()


class NotesPdfTest(unittest.TestCase):
    def test_paper_size_and_page_count(self):
        import cairo
        from ui.notes_pdf import NotesLayout, build_notes_pdf, paginate
        src = _source(400)
        for paper, size in (("a4", (595.28, 841.89)), ("letter", (612.0, 792.0))):
            data = build_notes_pdf(src, paper)
            self.assertTrue(data.startswith(b"%PDF"))
            w, h = _media_box(data)
            self.assertAlmostEqual(w, size[0], delta=.5)
            self.assertAlmostEqual(h, size[1], delta=.5)
            lay = NotesLayout(src, paper)
            cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
            pages = paginate(cr, lay)
            self.assertGreater(len(pages), 2)
            self.assertEqual(_pdf_pages(data), len(pages))
            # 4 bars a system at most, every bar on a page once
            self.assertTrue(all(len(s.bars) <= 4 for s in lay.systems))
            self.assertEqual(sum(len(s.bars) for p in pages for _t, s in p), len(lay.bars))
        self.assertEqual(_pdf_pages(build_notes_pdf(_source(12), "a4")), 1)

    def test_every_instrument_renders(self):
        from ui.notes_pdf import build_notes_pdf
        for inst in ("guitar", "guitar1", "guitar2", "guitar3", "violin", "saxophone", "trumpet", "flute", "keys",
                     "bass", "lead"):
            for transpose in (0, 3):
                data = build_notes_pdf(_source(40, inst, transpose=transpose, capo=2), "letter")
                self.assertTrue(data.startswith(b"%PDF"), inst)
        # no notes at all still makes a page
        self.assertEqual(_pdf_pages(build_notes_pdf(_source(0), "a4")), 1)

    def test_notes_are_drawn(self):
        from ui.notes_pdf import render_notes_page
        img = render_notes_page(_source(40), "a4", 1)
        img.flush()
        data, stride = img.get_data(), img.get_stride()
        w, h = img.get_width(), img.get_height()

        def dark(y0, y1):
            n = 0
            for y in range(y0, y1):
                row = y * stride
                for x in range(60, w - 60, 2):
                    if data[row + x * 4 + 1] < 90:
                        n += 1
            return n
        # heads, stems, beams and tab numbers on the staves: far more ink than the staff lines of
        # a song without notes
        full = dark(150, 760)
        empty = render_notes_page(_source(0), "a4", 1)
        data, stride = empty.get_data(), empty.get_stride()
        self.assertGreater(full, 3 * max(1, dark(150, 760)))
        self.assertGreater(full, 800)

    def test_tab_frets_follow_the_capo(self):
        from ui.notes_pdf import NotesLayout
        lay0 = NotesLayout(_source(8, "guitar1"))
        lay2 = NotesLayout(_source(8, "guitar1", capo=2))
        f0 = [p.fret for row in lay0.placed for p in row if p.fret]
        f2 = [p.fret for row in lay2.placed for p in row if p.fret]
        self.assertTrue(f0 and f2)
        self.assertTrue(all(b[1] <= a[1] for a, b in zip(f0, f2)))
        self.assertTrue(any(b[1] == a[1] - 2 and b[0] == a[0] for a, b in zip(f0, f2)))
        self.assertEqual(NotesLayout(_source(8, "bass")).tab_lines, 4)
        self.assertEqual(NotesLayout(_source(8, "violin")).tab_lines, 0)

    def test_accidentals_per_bar(self):
        from chords.theory import MusicalKey
        from ui.notes_pdf import NotesLayout, NotesSource, _Note
        # G major: F# is in the key; F natural prints ♮ once a bar, again in the next bar
        ns = [_Note(0, .5, 66), _Note(.5, 1, 65), _Note(1, 1.5, 65), _Note(2, 2.5, 65)]
        src = NotesSource(title="t", artist=None, instrument="violin", instrument_name="Violin", notes=ns,
                          beats=BEATS, first_downbeat=0.0, tempo=120, key=MusicalKey.parse("G"))
        lay = NotesLayout(src)
        accs = [[p.acc for p in row if not p.event.is_rest] for row in lay.placed[:2]]
        self.assertEqual(accs, [[None, 0, None], [0]])


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class NotesExportTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()

    def tearDown(self):
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def test_instruments_offered_and_files_written(self):
        from ui.notes_pdf import export_notes_pdf, notes_instruments
        e = add_audio_song(self.services.library, analysis=band_analysis(), title="Demo Song")
        self.loop.run(self.model.open(e.id))
        ids = [i for i, _n in notes_instruments(self.model)]
        self.assertEqual(ids, ["guitar1", "violin", "keys", "bass", "lead"])
        paths = []
        for inst in ids:
            path = self.loop.run(export_notes_pdf(self.model, inst, {"paper": "letter"}))
            self.assertIsNotNone(path, inst)
            paths.append(path)
            with open(path, "rb") as f:
                data = f.read()
            self.assertEqual(_media_box(data), (612.0, 792.0))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.path.basename(paths[0]), "Demo Song – Guitar 1.pdf")
        self.assertEqual(os.path.dirname(paths[0]), self.services.export_dir)
        # again: a new file next to it, never over the old one
        again = self.loop.run(export_notes_pdf(self.model, "guitar1", {}))
        self.assertEqual(os.path.basename(again), "Demo Song – Guitar 1 (2).pdf")

    def test_transpose_moves_the_notes(self):
        from ui.notes_pdf import notes_source
        e = add_audio_song(self.services.library, analysis=band_analysis())
        self.loop.run(self.model.open(e.id))
        a = notes_source(self.model, "violin")
        self.model.set_options(self.model.options.copy_with(transpose=2))
        b = notes_source(self.model, "violin")
        self.assertEqual([n.midi + 2 for n in a.notes], [n.midi for n in b.notes])
        self.assertEqual(b.transpose, 2)

    def test_sheet_offers_the_notes_menu(self):
        from tests.ui_sheet.helpers import find, window_with
        from ui.sheet_page import SheetPage
        e = add_audio_song(self.services.library, analysis=band_analysis())
        self.loop.run(self.model.open(e.id))
        page = SheetPage(self.model, on_back=lambda: None, on_practice=lambda: None, on_ask_ai=lambda *a: None)
        win = window_with(page.widget)
        try:
            page.shown()
            self.loop.pump(.2)
            self.assertIsNotNone(find(page.widget, "sheet-export-notes"))
            path = self.loop.run(page.export_notes("violin"))
            self.assertTrue(path and path.endswith("– Violin.pdf"))
        finally:
            page.dispose()
            win.destroy()

    def test_no_melody_no_menu(self):
        from tests.ui_sheet.helpers import SHEET_TEXT, add_sheet
        from ui.notes_pdf import notes_instruments
        e = add_sheet(self.services.library, SHEET_TEXT)
        self.loop.run(self.model.open(e.id))
        self.assertEqual(notes_instruments(self.model), [])


if __name__ == "__main__":
    unittest.main()
