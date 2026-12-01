"""The Sheet page on the real model (sheet_test.dart, lead_sheet_test.dart, tempo_test.dart parts)."""
import os
import unittest

from tests.ui_sheet.helpers import (HAS_DISPLAY, SHEET_TEXT, FakeTipsAi, GLibLoop, TempHome, add_audio_song,
                                    add_sheet, click, find, find_all, make_model, texts, window_with)


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class SheetPageTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()
        self.model.services.ai = FakeTipsAi()
        self.win = None

    def tearDown(self):
        if self.win is not None:
            self.win.destroy()
            self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def open(self, entry):
        from ui.sheet_page import SheetPage
        self.loop.run(self.model.open(entry.id))
        self.page = SheetPage(self.model)
        self.win = window_with(self.page.widget)
        self.loop.pump(.3)
        return self.page

    def test_chords_over_the_lyrics_one_diagram_per_chord_and_the_key_line(self):
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        for c in ["G", "Em", "C", "D"]:
            self.assertIsNotNone(find(page.widget, f"diagram-{c}"), c)
        all_text = texts(page.widget)
        self.assertTrue(any("Hello" in t for t in all_text))
        self.assertIn("Verse", all_text)
        self.assertTrue(any("Key G" in t for t in all_text))
        self.assertTrue(any("120 BPM" in t for t in all_text))

    def test_easy_capo_and_transpose_move_the_shapes(self):
        page = self.open(add_sheet(self.services.library, "{title: Hard}\n{key: Bb}\n[Bb]One [Gm]two [Eb]three [F]four\n"))
        m = self.model
        self.assertIsNotNone(find(page.widget, "diagram-Bb"))
        click(find(page.widget, "sheet-easy"))
        self.loop.pump(.2)
        self.assertGreater(m.sheet.capo, 0)
        self.assertIsNone(find(page.widget, "diagram-Bb"))
        self.assertEqual(f"{m.sheet.sounding_key}", "Bb")
        click(find(page.widget, "transpose-up"))
        self.loop.pump(.2)
        self.assertEqual(f"{m.sheet.sounding_key}", "B")
        self.assertEqual(m.options.transpose, 1)
        capo = m.sheet.capo
        click(find(page.widget, "capo-up"))
        self.loop.pump(.2)
        self.assertFalse(m.options.easy, "a capo by hand ends Easy")
        self.assertEqual(m.sheet.capo, capo + 1)
        self.assertEqual(self.services.library.read_practice(m.current_id).transpose, 1)

    def test_reduce_chords(self):
        page = self.open(add_sheet(self.services.library, "{title: Jazz}\n[Cmaj7]Words [Gsus4]and [D/F#]more [Em7]words\n"))
        click(find(page.widget, "sheet-reduce"))
        self.loop.pump(.2)
        self.assertEqual([f"{c}" for c in self.model.sheet.played.distinct_chords], ["C", "G", "D", "Em"])
        self.assertIsNotNone(find(page.widget, "diagram-Em"))

    def test_edit_live_preview_and_done_saves(self):
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        click(find(page.widget, "sheet-edit"))
        self.loop.pump(.2)
        editor = find(page.widget, "chordpro-editor")
        self.assertIsNotNone(editor)
        self.assertIn("[G]Hello", editor.get_buffer().get_text(*editor.get_buffer().get_bounds(), True))
        editor.get_buffer().set_text("{title: Easy Song}\n[A]New [E]words\n")
        self.loop.pump(.4)
        self.assertIsNotNone(find(find(page.widget, "chordpro-preview"), "diagram-A"))
        click(find(page.widget, "sheet-edit"))  # Done
        self.loop.pump(.2)
        self.assertIsNone(find(page.widget, "chordpro-editor"))
        song = self.services.library.read_song(self.model.current_id)
        self.assertEqual([f"{c}" for c in song.distinct_chords], ["A", "E"])

    def test_esc_closes_the_preview_then_the_editor(self):
        from gi.repository import Gdk
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        pill = find_all(page.widget, "chord-pill")[1]
        self.assertEqual(f"{pill.chord}", "Em")
        click(pill)
        self.loop.pump(.2)
        self.assertIsNotNone(find(page.widget, "chord-preview-panel"))
        self.assertEqual(f"{self.model.preview_chord}", "Em")
        self.assertIsNotNone(find(page.widget, "chord-preview-diagram"))
        self.assertTrue(any("1 Index" in t for t in texts(find(page.widget, "chord-preview-guide"))))
        self.assertTrue(page.on_key(Gdk.KEY_Escape, 0))
        self.loop.pump(.2)
        self.assertIsNone(find(page.widget, "chord-preview-panel"))
        self.model.set_editing(True)
        self.loop.pump(.3)
        editor = find(page.widget, "chordpro-editor")
        editor.grab_focus()
        self.loop.pump(.1)
        if editor.has_focus():
            self.assertTrue(page.on_key(Gdk.KEY_Escape, 0))
            self.loop.pump(.1)
            self.assertTrue(self.model.editing, "the first Esc leaves the field")
            self.assertFalse(editor.has_focus())
        self.assertTrue(page.on_key(Gdk.KEY_Escape, 0))
        self.loop.pump(.1)
        self.assertFalse(self.model.editing)
        self.assertFalse(page.on_key(Gdk.KEY_Escape, 0), "nothing left: ui-shell goes back")

    def test_cards_collapse_and_persist_and_the_mode_switches_live(self):
        page = self.open(add_audio_song(self.services.library))
        self.assertIsNotNone(find(page.widget, "lead-sheet"))
        click(find(page.widget, "toggle-sheet-chords"))
        self.loop.pump(.2)
        self.assertIsNone(find(page.widget, "lead-sheet"))
        self.assertIs(self.services.settings.read()["sheet_chords"], False)
        self.model.set_chord_diagram_mode("piano")
        self.loop.pump(.2)
        from ui.piano_diagram import PianoChordDiagram
        self.assertIsInstance(find(page.widget, "diagram-G"), PianoChordDiagram)
        click(find(page.widget, "toggle-sheet-diagrams"))
        self.loop.pump(.2)
        self.assertIsNone(find(page.widget, "diagram-row"))
        self.assertIs(self.services.settings.read()["sheet_diagrams"], False)

    def test_lead_sheet_four_bars_a_row_and_tempo_factor(self):
        page = self.open(add_audio_song(self.services.library))
        bars = [w for w in find_all(page.widget, "lead-sheet")]
        self.assertTrue(bars)
        self.assertIsNotNone(find(page.widget, "bar-0"))
        self.assertIsNotNone(find(page.widget, "tempo-factor"))
        self.assertTrue(any("120 BPM" in t for t in texts(page.widget)))
        self.model.set_tempo_factor(.5)
        self.loop.pump(.2)
        self.assertTrue(any("60 BPM" in t for t in texts(page.widget)))
        self.assertEqual(self.services.library.read_practice(self.model.current_id).tempo_factor, .5)

    def test_ask_ai_tips_and_check_apply_only_by_a_click(self):
        self.services.settings.set("ai_enabled", True)
        page = self.open(add_audio_song(self.services.library))
        self.assertIsNone(find(page.widget, "sheet-ai").get_tooltip_text())
        click(find(page.ai_menu, "ai-tips"))
        self.loop.pump(.3)
        self.assertIsNotNone(find(page.widget, "tips-card"))
        self.assertTrue(any("lift two fingers" in t for t in texts(page.widget)))
        self.assertEqual(self.services.library.read_practice(self.model.current_id).strum, "D D U U D")
        before = f"{self.services.library.read_analysis(self.model.current_id).chords[1].chord}"
        click(find(page.ai_menu, "ai-check"))
        self.loop.pump(.3)
        self.assertIsNotNone(find(page.widget, "corrections-card"))
        self.assertEqual(f"{self.services.library.read_analysis(self.model.current_id).chords[1].chord}", before)
        click(find(page.widget, "corrections-apply"))
        self.loop.pump(.3)
        self.assertEqual(f"{self.services.library.read_analysis(self.model.current_id).chords[1].chord}", "Am")
        self.assertIsNone(find(page.widget, "corrections-card"))

    def test_ask_ai_is_off_by_default(self):
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        notices = []
        self.model.notices.listen(lambda n: notices.append(getattr(n, "text", n)))
        self.assertIn("Settings › AI", find(page.widget, "sheet-ai").get_tooltip_text())
        click(find(page.ai_menu, "ai-tips"))
        self.loop.pump(.2)
        self.assertEqual(self.model.services.ai.calls, [], "nothing asked")
        self.assertTrue(any("Settings › AI" in f"{t}" for t in notices), notices)

    def test_export_button_writes_into_the_temporary_documents(self):
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        click(find(page.widget, "sheet-export"))
        self.loop.pump(.1)
        self.assertEqual(sorted(os.listdir(self.services.export_dir)), ["Easy Song.cho", "Easy Song.pdf"])
        self.assertTrue(self.services.export_dir.startswith(self.home.dir))

    def test_chord_preview_hear_button_and_freqs_respect_capo_voicing_a4_and_mode(self):
        from chords.theory import Chord
        from ui.chord_diagram import shape_for
        from ui.sheet_page import chord_preview_freqs

        em = Chord.parse("Em")
        open_freqs = chord_preview_freqs(em, mode="guitar", shape=shape_for(em, prefer_open=True), capo=0, a4_hz=440.0)
        capo2_freqs = chord_preview_freqs(em, mode="guitar", shape=shape_for(em, prefer_open=True), capo=2, a4_hz=440.0)
        self.assertEqual(len(open_freqs), 6)
        # Capo +2 raises every string by 2 semitones (factor 2^(2/12)).
        self.assertAlmostEqual(capo2_freqs[0] / open_freqs[0], 2.0 ** (2 / 12), places=3)
        # A4 = 442 scales frequencies proportionally.
        a442 = chord_preview_freqs(em, mode="guitar", shape=shape_for(em, prefer_open=True), capo=0, a4_hz=442.0)
        self.assertAlmostEqual(a442[0] / open_freqs[0], 442.0 / 440.0, places=4)
        # Piano and Bass modes produce valid 1..6 frequencies in 25..2000 Hz.
        piano_f = chord_preview_freqs(em, mode="piano")
        bass_f = chord_preview_freqs(em, mode="bass")
        self.assertTrue(1 <= len(piano_f) <= 6 and all(25.0 <= f <= 2000.0 for f in piano_f))
        self.assertTrue(1 <= len(bass_f) <= 6 and all(25.0 <= f <= 2000.0 for f in bass_f))

        # Clicking "Hear this chord" in the chord preview triggers preview_chord_freqs.
        page = self.open(add_sheet(self.services.library, SHEET_TEXT))
        heard = []
        self.model.preview_chord_freqs = lambda freqs, **_kw: heard.append(list(freqs))
        click(find(page.widget, "chord-pill"))
        self.loop.pump(.1)
        hear_btn = find(page.widget, "chord-preview-hear")
        self.assertIsNotNone(hear_btn)
        click(hear_btn)
        self.loop.pump(.05)
        self.assertEqual(len(heard), 1)
        self.assertTrue(len(heard[0]) >= 3)

    def test_sheet_autoscroll_starts_ticks_and_stops_on_manual_scroll_or_esc(self):
        from gi.repository import Gdk
        tall_song = "{title: Tall Song}\n" + "\n".join(
            f"[G]Verse line {i} with [C]chords and [D]lyrics" for i in range(60)
        )
        page = self.open(add_sheet(self.services.library, tall_song))
        self.loop.pump(.05)
        as_btn = find(page.widget, "sheet-autoscroll")
        sp_dd = find(page.widget, "sheet-autoscroll-speed")
        self.assertIsNotNone(as_btn)
        self.assertIsNotNone(sp_dd)
        adj = page.sheet_scroller.get_vadjustment()
        self.assertGreater(adj.get_upper() - adj.get_page_size(), 50.0)
        page.set_autoscroll_speed("fast")
        page.start_autoscroll()
        self.assertTrue(page.autoscroll_active)
        self.loop.pump(.15)
        self.assertGreater(adj.get_value(), 0.0)
        # Esc stops auto-scroll.
        self.assertTrue(page.on_key(Gdk.KEY_Escape))
        self.assertFalse(page.autoscroll_active)
        # Manual scroll (external vadjustment change) stops auto-scroll.
        page.start_autoscroll()
        self.assertTrue(page.autoscroll_active)
        adj.set_value(adj.get_value() + 20.0)
        self.assertFalse(page.autoscroll_active)
        # Leaving the page stops auto-scroll.
        page.start_autoscroll()
        page.hidden()
        self.assertFalse(page.autoscroll_active)

    def test_practice_count_in_triggers_audible_clicks(self):
        from ui.practice_page import PracticePage
        self.services.settings.set("practice_count_in", True)
        self.open(add_audio_song(self.services.library))
        self.model.open_practice()
        clicks = []
        self.model.preview_count_in_click = lambda beat: clicks.append(beat)
        pp = PracticePage(self.model)
        try:
            pp._start_count_in()
            self.assertEqual(clicks, [1])
            pp._count_beat()
            self.assertEqual(clicks, [1, 2])
            pp._cancel_count_in()
        finally:
            pp.dispose()


if __name__ == "__main__":
    unittest.main()
