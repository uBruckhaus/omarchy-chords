"""ChordsModel / PracticeController logic without a display (port of the parts of
flutter_app/test/model_test.dart that apply): imports, cancel, delete + undo, filters, sheet
options, practice clock, Listen, YouTube."""
from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path

from tests.ui_shell.helpers import FakeEngine, TempHome, make_analysis, make_services, settle


async def wait_for(cond, seconds: float = 5.0):
    """Await real time (worker threads) until `cond()` holds, at most `seconds`."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, engine=None, ai=None):
        from ui.model import ChordsModel
        services = make_services(engine, ai)
        m = ChordsModel(services)
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        self.pages = []
        m.on_open_page = self.pages.append
        return m

    def audio(self, name="song.mp3") -> str:
        p = Path(self.home.dir) / name
        p.write_bytes(b"ID3" + b"\0" * 128)
        return str(p)

    def test_import_file_analyses_and_opens_the_sheet(self):
        async def go():
            m = self.model()
            await m.import_file(self.audio())
            self.assertIsNone(m.job)
            self.assertEqual(len(m.entries), 1)
            self.assertTrue(m.has_song)
            self.assertEqual(self.pages, ["sheet"])
            self.assertEqual(m.current.title, "song")
            self.assertTrue(m.current.has_audio)
            self.assertTrue(m.has_detection)
            self.assertTrue(m.main_chords_only)
            self.assertIn("G", [str(c) for c in m.sheet.played.distinct_chords])
            await settle()
            m.dispose()
        asyncio.run(go())

    def test_not_audio_and_busy_are_refused(self):
        async def go():
            m = self.model()
            p = Path(self.home.dir) / "notes.pdf"
            p.write_bytes(b"%PDF")
            await m.import_file(str(p))
            self.assertIn("is no audio file", self.notices[-1].text)
            from ui.model import ImportJob
            m.job = ImportJob("x")
            await m.import_file(self.audio())
            self.assertIn("An import is running", self.notices[-1].text)
        asyncio.run(go())

    def test_sheet_file_opens_in_the_editor(self):
        async def go():
            m = self.model()
            p = Path(self.home.dir) / "tune.cho"
            p.write_text("{title: Tune}\n[C]Hello [G]world\n")
            await m.import_file(str(p))
            self.assertTrue(m.editing)
            self.assertEqual(m.current.title, "Tune")
            self.assertEqual(self.pages, ["sheet"])
        asyncio.run(go())

    def test_text_without_chords(self):
        async def go():
            m = self.model()
            ok = await m.import_text("just some words")
            self.assertFalse(ok)
            self.assertIn("no chords", self.notices[-1].text)
        asyncio.run(go())

    def test_cancel_during_analysis_discards_the_entry(self):
        async def go():
            engine = FakeEngine()
            gate = asyncio.Event()
            real = engine.analyse

            async def slow(**k):
                await gate.wait()
                if engine.cancelled:
                    from ui.core_bridge import EngineError
                    raise EngineError("cancelled", "cancelled")     # as the real engine answers
                return await real(**k)
            engine.analyse = slow
            engine.cancelled = False
            real_cancel = engine.cancel

            async def cancel():
                engine.cancelled = True
                gate.set()
                await real_cancel()
            engine.cancel = cancel
            m = self.model(engine)
            task = m.import_file(self.audio())
            # the audio copy runs on a worker thread now: wait (bounded) until the analysis is running
            await wait_for(lambda: m.job is not None and m.job.stage == "analyse")
            self.assertEqual(m.job.stage, "analyse")
            await m.cancel_import()
            await task
            self.assertIsNone(m.job)
            self.assertEqual(m.entries, [])
            self.assertEqual(m.library.list(), [])
            self.assertEqual(self.notices[-1].text, "Import cancelled.")
            self.assertIn(("cancel", {}), engine.calls)
        asyncio.run(go())

    def test_delete_and_undo(self):
        async def go():
            m = self.model()
            await m.import_text("{title: A}\n[G]x [C]y")
            id_ = m.current_id
            m.delete(id_)
            self.assertFalse(m.has_song)
            self.assertEqual(m.entries, [])
            n = self.notices[-1]
            self.assertEqual(n.action, "Undo")
            n.on_action()
            self.assertEqual([e.id for e in m.entries], [id_])
        asyncio.run(go())

    def test_filters_sort_and_favourites(self):
        async def go():
            m = self.model()
            await m.import_text("{title: Beta}\n[G]x [C]y")
            await m.import_text("{title: Alpha}\n[G]x [C]y")
            from chords.library import LibrarySort, SourceKind
            m.set_sort(LibrarySort.title_asc)
            self.assertEqual([e.title for e in m.entries], ["Alpha", "Beta"])
            self.assertEqual(m.settings["library_sort"], "title")
            m.toggle_favourite(m.entries[1].id)
            m.set_filter(favourites=True)
            self.assertEqual([e.title for e in m.entries], ["Beta"])
            m.set_filter(favourites=False, source=SourceKind.youtube)
            self.assertEqual(m.entries, [])
            m.set_filter(clear_source=True)
            m.set_query("alp")
            self.assertEqual([e.title for e in m.entries], ["Alpha"])
            m.set_tags(m.entries[0].id, ["campfire", " "])
            self.assertEqual(m.all_tags, {"campfire"})
        asyncio.run(go())

    def test_sheet_options_saved_per_song(self):
        async def go():
            m = self.model()
            await m.import_text("{title: A}\n[G]x [C]y [D]z")
            from ui.model import SheetOptions
            m.set_options(SheetOptions(transpose=2))
            self.assertEqual([str(c) for c in m.sheet.played.distinct_chords], ["A", "D", "E"])
            id_ = m.current_id
            m.close_song()
            await m.open(id_)
            self.assertEqual(m.options.transpose, 2)
        asyncio.run(go())

    def test_practice_clock_without_audio(self):
        async def go():
            m = self.model()
            await m.import_text("{title: A}\n{tempo: 240}\n[G]x [C]y")
            c = m.open_practice()
            self.assertFalse(c.has_audio)
            self.assertEqual(len(c.timeline), 2)
            self.assertAlmostEqual(c.duration, 2.0)
            await c.play()
            self.assertTrue(c.playing)
            await asyncio.sleep(0.12)
            self.assertGreater(c.position.value, 0.05)
            await c.pause()
            self.assertFalse(c.playing)
            await c.mark_loop()
            await c.step(1)
            await c.mark_loop()
            self.assertEqual((c.loop_a, c.loop_b), (0.0, 2.0))
            self.assertEqual(m.practice_state.loop_end, 2.0)
            await c.clear_loop()
            self.assertIsNone(c.loop_a)
            m.dispose()
        asyncio.run(go())

    def test_practice_with_audio_uses_the_engine(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            await m.import_file(self.audio())
            await settle(40)
            c = m.open_practice()
            self.assertTrue(c.has_audio)
            await c.play()
            cmds = [x[0] for x in engine.calls]
            self.assertIn("play", cmds)
            self.assertIn("speed", cmds)
            self.assertTrue(c.playing)
            from ui.core_bridge import PositionEvent
            engine.events.add(PositionEvent(t=3.5, playing=True))
            self.assertEqual(c.position.value, 3.5)
            await c.pause()
            self.assertEqual(engine.calls[-1][0], "pause")
            m.dispose()
        asyncio.run(go())

    def test_listen_records_and_analyses(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            await m.start_listening()
            self.assertTrue(m.job.listening)
            self.assertTrue(m.job.started)
            from ui.core_bridge import CaptureEvent, CaptureStoppedEvent
            engine.events.add(CaptureEvent(seconds=4.0, level=0.3, silent=False))
            self.assertEqual(m.job.seconds, 4.0)
            engine.events.add(CaptureStoppedEvent(reason="silence", seconds=30.0))
            await settle(80)
            self.assertIsNone(m.job)
            self.assertTrue(m.has_song)
            self.assertTrue(m.current.has_audio)
            m.dispose()
        asyncio.run(go())

    def test_engine_exit_while_listening(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            await m.start_listening()
            from ui.core_bridge import EngineExitedEvent
            engine.events.add(EngineExitedEvent(code=1))
            self.assertIsNone(m.job)
            self.assertEqual(m.library.list(), [])
            self.assertEqual(self.notices[-1].text, "The audio engine stopped.")
        asyncio.run(go())

    def test_youtube_import_and_duplicate(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            await m.import_url(url)
            await settle(40)
            self.assertEqual(m.current.title, "A Video Title")
            self.assertTrue(m.current.has_audio)
            await m.import_url("https://youtu.be/dQw4w9WgXcQ")
            self.assertEqual(self.notices[-1].text, "This video is already in your library.")
            self.assertEqual(len(m.library.list()), 1)
            await m.import_url("https://www.youtube.com/watch?v=bad")
            self.assertIn("no valid video ID", self.notices[-1].text)
            m.dispose()
        asyncio.run(go())

    def test_youtube_unavailable_offers_listen_instead(self):
        async def go():
            from ui.core_bridge import EngineError
            engine = FakeEngine()
            engine.fail["load"] = EngineError("youtube_unavailable", "")
            m = self.model(engine)
            await m.import_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
            n = self.notices[-1]
            self.assertEqual(n.action, "Listen instead")
            await n.on_action()
            await settle(20)
            self.assertEqual(m.services.opened, ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"])
            self.assertTrue(m.job is not None and m.job.listening)
        asyncio.run(go())

    def test_ask_ai_is_off_by_default(self):
        async def go():
            m = self.model()
            await m.ask_ai_for_song("Song – Artist")
            self.assertIn("Ask AI is off", self.notices[-1].text)
            m.services.settings.set("ai_enabled", True)
            await m.ask_ai_for_song("Song – Artist")
            await settle(40)
            self.assertEqual(m.services.ai.calls[0], ("lookup", "Song", "Artist"))
            self.assertEqual(m.current.title, "Song")
            self.assertEqual(self.pages[-1], "sheet")
        asyncio.run(go())

    def test_split_request(self):
        from ui.model import ChordsModel
        self.assertEqual(ChordsModel.split_request("Wonderwall – Oasis"), ("Wonderwall", "Oasis"))
        self.assertEqual(ChordsModel.split_request("Hey Jude"), ("Hey Jude", ""))

    def test_export_writes_pdf_and_cho(self):
        async def go():
            m = self.model()
            await m.import_text("{title: My/Song}\n[G]x [C]y")
            path = m.export(b"%PDF-1.4 fake")
            self.assertTrue(path.endswith("My Song.pdf"))
            self.assertTrue(os.path.exists(path[:-4] + ".cho"))
            self.assertTrue(m.export(b"%PDF").endswith("My Song (2).pdf"))
        asyncio.run(go())

    def test_reanalyse_through_the_sync_engine(self):
        async def go():
            m = self.model()
            await m.import_file(self.audio())
            await settle(40)
            await m.reanalyse(m.current_id)
            self.assertEqual(self.notices[-1].text, "Song reanalysed.")
            m.dispose()
        asyncio.run(go())

    def test_lanes_and_instruments(self):
        async def go():
            m = self.model()
            m.toggle_lane("bass")
            self.assertFalse(m.show_bass_lane)
            self.assertFalse(m.settings["timeline_bass"])
            m.set_solo_instrument("bass")
            self.assertTrue(m.show_bass_lane)
            m.toggle_selected_instrument("violin", available=["bass", "violin", "keys"])
            self.assertEqual(m.solo_instrument, "all")
            self.assertEqual(m.effective_notation_instrument, "all")
            m.toggle_selected_instrument("bass", available=["bass", "violin", "keys"])
            self.assertEqual(m.effective_notation_instrument, "violin")
            m.reorder_lanes("drums", "chords", ["chords", "solo", "drums"])
            self.assertEqual(m.lane_order, ["drums", "chords", "solo"])
            m.set_timeline_seconds(4)
            self.assertEqual(m.settings["timeline_seconds"], 4)
        asyncio.run(go())


class PureTest(unittest.TestCase):
    def test_scale_beats(self):
        from ui.model import scale_beats
        self.assertEqual(scale_beats([0, 1, 2, 3], .5), [0, 2])
        self.assertEqual(scale_beats([0, 1, 2], 2), [0, .5, 1, 1.5, 2])
        self.assertEqual(scale_beats([0, 1], 1), [0, 1])

    def test_labels(self):
        from chords import i18n
        i18n.configure_language("en")
        from ui.labels import duration_label, error_text, size_label, stage_label
        from ui.core_bridge import EngineError
        self.assertEqual(duration_label(125.4), "2:05")
        self.assertEqual(size_label(512), "512 B")
        self.assertEqual(size_label(3 * 1024 * 1024), "3.0 MB")
        self.assertEqual(stage_label("analyse"), "Finding the chords…")
        self.assertEqual(error_text(EngineError("timeout", "x")), "The audio engine did not answer in time.")

    def test_appearance_derived_palette(self):
        from ui.appearance import appearance_palette, toggled_appearance
        dark = {"background": "#101010", "foreground": "#eeeeee", "accent": "#3584e4"}
        p, is_dark = appearance_palette(dark, "light")
        self.assertFalse(is_dark)
        self.assertEqual(p["accent"], "#3584e4")
        p, is_dark = appearance_palette(dark, "desktop", "zen")
        self.assertTrue(is_dark)
        self.assertEqual(p["accent"], "#52b798")
        self.assertEqual(toggled_appearance(True), "light")


if __name__ == "__main__":
    unittest.main()
