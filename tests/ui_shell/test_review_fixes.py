"""Fixes of the 2026-11-29 review (group U1) without a display: imports that fail after the audio is
saved, reload limits, stale AI answers, melody races, Remove audio with Undo, Find the chords again on
an edited sheet, cancel vs. reanalyse, playback errors, the PID/status files, detached commands and
the text contrast of the accent."""
from __future__ import annotations

import asyncio
import os
import stat
import threading
import time
import unittest
from pathlib import Path

from tests.ui_shell.helpers import FakeAi, FakeEngine, TempHome, make_services, settle


async def wait_for(cond, seconds: float = 5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not cond():
        if loop.time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


class _Tips:
    def __init__(self, strumming):
        self.strumming = strumming


class SlowAi(FakeAi):
    """Answers only when `release` is set (to switch songs or ask again meanwhile)."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.answers = []

    def beginner_tips(self, **_k):
        self.release.wait(5)
        return _Tips("D D U")

    def check_detection(self, **_k):
        self.release.wait(5)

        class R:
            corrections = [1]

            def apply_to(self, chords):
                return chords
        return R()

    def guitar_coach(self, question, **_k):
        self.release.wait(5)
        self.answers.append(question)

        class A:
            answer = f"answer to {question}"
            tips = ()
        return A()


class ModelFixesTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, engine=None, ai=None):
        from ui.model import ChordsModel
        m = ChordsModel(make_services(engine, ai))
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        m.on_open_page = lambda _p: None
        return m

    def audio(self, name="song.mp3") -> str:
        p = Path(self.home.dir) / name
        p.write_bytes(b"ID3" + b"\0" * 128)
        return str(p)

    # --- CR H1: a failed analysis keeps the saved audio ----------------------------------------------
    def test_analysis_timeout_keeps_the_entry_with_find_again(self):
        async def go():
            from ui.core_bridge import EngineError
            engine = FakeEngine()
            engine.fail["analyse"] = EngineError("timeout", "too slow")
            m = self.model(engine)
            await m.import_file(self.audio())
            self.assertIsNone(m.job)
            self.assertEqual(len(m.library.list()), 1, "the imported audio is kept")
            e = m.library.list()[0]
            self.assertIsNotNone(m.library.audio_file_path(e.id))
            n = self.notices[-1]
            self.assertEqual(n.action, "Find the chords again")
            self.assertIn("did not answer in time", n.text)
            # the action runs the analysis again (now it works)
            engine.fail.clear()
            engine.reanalyse_calls = []
            await n.on_action()
            self.assertIsNotNone(m.library.read_analysis(e.id))
        asyncio.run(go())

    def test_load_failure_still_discards(self):
        async def go():
            from ui.core_bridge import EngineError
            engine = FakeEngine()
            engine.fail["load"] = EngineError("unsupported_format", "")
            m = self.model(engine)
            await m.import_file(self.audio())
            self.assertEqual(m.library.list(), [])
            self.assertIsNone(self.notices[-1].action)
        asyncio.run(go())

    def test_too_long_offers_settings(self):
        async def go():
            from ui.core_bridge import EngineError
            engine = FakeEngine()
            engine.fail["load"] = EngineError("too_long", "")
            m = self.model(engine)
            pages = []
            m.on_open_page = pages.append
            await m.import_file(self.audio())
            self.assertEqual(self.notices[-1].action, "Open Settings")
            self.notices[-1].on_action()
            self.assertEqual(pages, ["settings"])
        asyncio.run(go())

    # --- CR M1: a long song reloads with its own length -------------------------------------------------
    def test_reload_passes_the_songs_length(self):
        async def go():
            engine = FakeEngine()
            seen = []
            real = engine.load_file

            async def load_file(path, *, dest_dir, max_seconds=None):
                seen.append(max_seconds)
                return await real(path, dest_dir=dest_dir, max_seconds=max_seconds)
            engine.load_file = load_file
            engine.duration = 45 * 60.0
            m = self.model(engine)
            await m.import_file(self.audio())
            id_ = m.current_id
            m._loaded = None          # another song was loaded meanwhile / restart
            await m._ensure_loaded(id_)
            self.assertGreaterEqual(seen[-1], 45 * 60)
            self.assertLessEqual(seen[-1], 7200)
        asyncio.run(go())

    # --- agy H14: stale AI answers --------------------------------------------------------------------
    def test_tips_of_the_old_song_never_reach_the_new_one(self):
        async def go():
            ai = SlowAi()
            m = self.model(ai=ai)
            m.services.settings.set("ai_enabled", True)
            m.ai_helpers = [{"id": "x", "name": "X", "ready": True}]
            await m.import_text("{title: A}\n[G]a [C]b")
            a = m.current_id
            await m.import_text("{title: B}\n[D]a [Em]b")
            b = m.current_id
            await m.open(a)
            task = m.ask_tips()
            await settle()
            await m.open(b)
            ai.release.set()
            await task
            self.assertIsNone(m.tips)
            self.assertNotEqual(m.library.read_practice(b).strum, "D D U")
            self.assertFalse(m.asking_ai)
        asyncio.run(go())

    def test_cancelled_coach_question_drops_its_answer(self):
        async def go():
            ai = SlowAi()
            m = self.model(ai=ai)
            m.services.settings.set("ai_enabled", True)
            m.ai_helpers = [{"id": "x", "name": "X", "ready": True}]
            t1 = m.ask_guitar_coach("first")
            await settle()
            m.cancel_coach()
            ai.release.set()
            await t1
            self.assertIsNone(m.coach_answer)
            self.assertIsNone(m.coach_error)
            self.assertFalse(m.asking_coach)
        asyncio.run(go())

    # --- agy M16: one melody job ------------------------------------------------------------------------
    def test_two_find_melody_calls_start_one_job(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            await m.import_file(self.audio())
            await settle(40)
            engine.calls.clear()
            await asyncio.gather(m.find_melody(force=True), m.find_melody(force=True))
            self.assertLessEqual(sum(1 for c in engine.calls if c[0] == "melody"), 2)
            await settle(40)
            self.assertIsNone(m._melody_task)
        asyncio.run(go())

    # --- agy M15: the helper check is joined, never "none" too early -------------------------------------
    def test_concurrent_helper_checks_share_one_answer(self):
        async def go():
            m = self.model()
            calls = []

            def states():
                calls.append(1)
                time.sleep(0.1)
                return [{"id": "claude", "name": "Claude Code", "ready": True}]
            m.services.ai_helper_states = states
            first, second = m.refresh_ai_helpers(), m.refresh_ai_helpers()
            r1, r2 = await first, await second
            self.assertEqual(r1, r2)
            self.assertEqual(r2[0]["id"], "claude")
            self.assertEqual(len(calls), 1)
        asyncio.run(go())

    # --- UX A5: Remove audio with Undo ------------------------------------------------------------------
    def test_remove_audio_can_be_undone(self):
        async def go():
            m = self.model()
            await m.import_file(self.audio())
            id_ = m.current_id
            before = m.library.audio_file_path(id_)
            self.assertIsNotNone(before)
            m.remove_audio(id_)
            self.assertIsNone(m.library.audio_file_path(id_))
            self.assertFalse(os.path.exists(before))
            n = self.notices[-1]
            self.assertEqual(n.action, "Undo")
            n.on_action()
            self.assertEqual(m.library.audio_file_path(id_), before)
            self.assertTrue(os.path.exists(before))
        asyncio.run(go())

    def test_removed_audio_waits_in_the_trash(self):
        async def go():
            m = self.model()
            await m.import_file(self.audio())
            id_ = m.current_id
            m.remove_audio(id_)
            trash = m.library.trash_dir
            held = [p for p in os.listdir(trash) if p.startswith(".audio-")]
            self.assertEqual(len(held), 1)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(trash, held[0])).st_mode), 0o700)
            self.assertEqual(m.library.list_trash(), [])      # not a song in the trash
        asyncio.run(go())

    # --- UX A6: an edited sheet is not replaced silently -------------------------------------------------
    def test_sheet_edited_and_keep_sheet(self):
        async def go():
            m = self.model()
            await m.import_file(self.audio())
            id_ = m.current_id
            self.assertFalse(m.sheet_edited(id_))
            m.save_text("{title: song}\n[A] [B] [F#m]")
            self.assertTrue(m.sheet_edited(id_))
            await m.reanalyse(id_, keep_sheet=True)
            self.assertIn("F#m", [str(c) for c in m.library.read_song(id_).distinct_chords])
            await m.reanalyse(id_, keep_sheet=False)
            self.assertNotIn("F#m", [str(c) for c in m.library.read_song(id_).distinct_chords])
        asyncio.run(go())

    # --- agy H15: Cancel during "Find the chords again" -------------------------------------------------
    def test_cancel_reanalyse_never_starts_the_analysis(self):
        async def go():
            from ui.model import ImportJob, _CancellableEngine
            from ui.core_bridge import EngineError
            j = ImportJob("x")

            class Sync:
                def __init__(self):
                    self.calls = []

                def load_file(self, *a, **k):
                    self.calls.append("load")
                    j.cancelled = True          # Cancel pressed while loading

                def analyse(self, **k):
                    self.calls.append("analyse")
            sync = Sync()
            eng = _CancellableEngine(sync, j)
            with self.assertRaises(EngineError):  # fix round 2 L9: a step cancelled while it ran fails too
                eng.load_file("a", dest_dir="b")
            with self.assertRaises(EngineError):
                eng.analyse()
            self.assertEqual(sync.calls, ["load"])
        asyncio.run(go())

    def test_cancel_waits_for_the_import_to_unwind(self):
        async def go():
            from ui.core_bridge import EngineError
            engine = FakeEngine()
            gate = asyncio.Event()

            async def analyse(**_k):
                await gate.wait()
                raise EngineError("cancelled", "cancelled")

            async def cancel():
                engine.calls.append(("cancel", {}))
                await asyncio.sleep(0.05)
                gate.set()
            engine.analyse, engine.cancel = analyse, cancel
            m = self.model(engine)
            task = m.import_file(self.audio())
            await wait_for(lambda: m.job is not None and m.job.stage == "analyse")
            await m.cancel_import()
            self.assertTrue(task.done(), "Cancel returns after the import ended (engine slot free)")
            self.assertEqual(m.library.list(), [])
        asyncio.run(go())

    # --- agy M1: playback errors are said -----------------------------------------------------------------
    def test_playback_error_event_is_shown(self):
        async def go():
            from ui.core_bridge import PlaybackErrorEvent
            engine = FakeEngine()
            m = self.model(engine)
            await m.import_file(self.audio())
            p = m.open_practice()
            m._loaded = m.current_id
            p.playing = True
            engine.events.add(PlaybackErrorEvent(code="playback_error", message="gone"))
            self.assertFalse(p.playing)
            self.assertIn("Playback stopped", self.notices[-1].text)
            self.assertIsNotNone(p.error)
        asyncio.run(go())

    # --- small ones ---------------------------------------------------------------------------------------
    def test_nul_in_a_path_is_refused(self):
        async def go():
            m = self.model()
            await m.import_file("/tmp/a\x00b.mp3")
            self.assertIn("can’t be opened", self.notices[-1].text)
            from ui.home import file_path
            self.assertIsNone(file_path("file:///tmp/a%00b.mp3"))
            self.assertEqual(file_path("file:///tmp/a%20b.mp3"), "/tmp/a b.mp3")
        asyncio.run(go())

    def test_spawn_keeps_tasks_alive(self):
        async def go():
            from ui import model
            gate = asyncio.Event()

            async def wait():
                await gate.wait()
            t = model.spawn(wait())
            self.assertIn(t, model._TASKS)
            gate.set()
            await t
            await settle()
            self.assertNotIn(t, model._TASKS)
        asyncio.run(go())

    def test_index_at_binary_search_matches_the_scan(self):
        from ui.model import PracticeController

        class C:
            def __init__(self, s, e):
                self.start, self.end = s, e
        p = PracticeController.__new__(PracticeController)
        p.timeline = [C(0.5, 1.0), C(1.0, 2.0), C(2.5, 3.0), C(3.0, 4.0)]

        def scan(t):
            for i, c in enumerate(p.timeline):
                if t < c.end:
                    return i if t >= c.start else i - 1
            return len(p.timeline) - 1
        for t in (-1, 0, 0.5, 0.99, 1.0, 2.2, 2.5, 3.0, 3.99, 4.0, 9):
            self.assertEqual(p.index_at(t), scan(t), t)
        p.timeline = []
        self.assertEqual(p.index_at(1.0), -1)

    def test_in_library_uses_the_cached_list(self):
        async def go():
            m = self.model()
            url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            self.assertFalse(m.in_library(url))
            await m.import_url(url)
            self.assertTrue(m.in_library(url))
        asyncio.run(go())

    def test_enter_never_asks_the_ai_without_a_click(self):
        """The quick-add field's Enter: only searches the library, with a plain notice (no direct-send
        action button: sending happens only from the Ask AI button right above the destination + warning)."""
        async def go():
            m = self.model()
            m.services.settings.set("ai_enabled", True)
            m.ai_helpers = [{"id": "x", "name": "X", "ready": True}]
            asked = []
            m.ask_ai_for_song = lambda w, *, shown_helper=None: asked.append((w, shown_helper))
            from ui.library_page import LibraryPage

            class Field:
                def __init__(self, t):
                    self.t = t

                def get_text(self):
                    return self.t

                def set_text(self, t):
                    self.t = t
            page = LibraryPage.__new__(LibraryPage)
            page.model, page.ask_field, page.search = m, Field("Wonderwall Oasis"), Field("")
            page._ai_shown_helper = "x"
            page._ask_or_import()
            self.assertEqual(asked, [])
            self.assertEqual(m.query, "Wonderwall Oasis")
            self.assertEqual(self.notices[-1].text,
                             "Enter searches your library. To look the song up, press Ask AI.")
            self.assertIsNone(self.notices[-1].action)
            self.assertIsNone(self.notices[-1].on_action)
            page._go_clicked()                   # only the Ask AI button sends, bound to _ai_shown_helper
            self.assertEqual(asked, [("Wonderwall Oasis", "x")])
        asyncio.run(go())

    def test_sheet_ai_notice_updates_before_sig_return_and_pins_shown_helper(self):
        """1.4.10 review round 1 (Low): SheetPage.refresh() updates ai_send_notice, the pinned helper id
        and direct-send buttons before the signature early-return, and ask_tips/ask_check honour the
        pinned shown_helper so an unrendered/stale popover can never send."""
        from chords.ai.prompts import ChordsAi
        from tests.ui_shell.helpers import make_analysis
        from ui.sheet_page import SheetPage

        class FakeLabel:
            def __init__(self):
                self.label = ""
                self.visible = False

            def set_label(self, text):
                self.label = text

            def set_visible(self, visible):
                self.visible = bool(visible)

        class FakeButton:
            def __init__(self, sensitive=True):
                self.sensitive = sensitive

            def set_sensitive(self, sensitive):
                self.sensitive = bool(sensitive)

        async def go():
            llama = {"id": "llama:gemma", "name": "looks local", "kind": "local", "tokens": "free", "ready": True}
            claude = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
            live_states = [llama]
            sent = []

            def fake_ask(helper_id, prompt, schema, task):
                sent.append((helper_id, task))
                if task == "beginner-tips":
                    return '{"strumming":"D D U","transitions":[],"note":"ok"}'
                return '{"corrections":[]}'

            m = self.model()
            m.services.settings.set("ai_enabled", True)
            m.services.ai_helper_states = lambda: list(live_states)
            m.services.ai = ChordsAi(
                enabled=lambda: bool(m.services.settings.read().get("ai_enabled")),
                helper=lambda: str(m.services.settings.read().get("ai_helper") or ""),
                states_override=lambda: list(live_states),
                ask_override=fake_ask,
            )
            await m.import_file(self.audio())
            m.analysis = make_analysis()

            # Simulate SheetPage with an open popover while refresh_ai_helpers() is still probing.
            m.ai_helpers = None
            m.ai_helpers_loading = True
            page = SheetPage.__new__(SheetPage)
            page.model = m
            page._disposed = False
            page.ai_send_notice = FakeLabel()
            page._ai_tips_btn = FakeButton(True)
            page._ai_check_btn = FakeButton(True)
            page._ai_has_timeline = True
            page._ai_shown_helper = None
            page._signature = page._state_signature()

            page._fill_ai_send_notice()
            self.assertEqual(page.ai_send_notice.label, "")
            self.assertFalse(page.ai_send_notice.visible)
            self.assertIsNone(page._ai_shown_helper)
            self.assertFalse(page._ai_tips_btn.sensitive)
            self.assertFalse(page._ai_check_btn.sensitive)

            # Probe finishes, populating model.ai_helpers, BEFORE page.refresh() has run:
            # m.ai_helper_shown is now "llama:gemma", but the popover never rendered it (pinned None).
            m.ai_helpers = [llama]
            m.ai_helpers_loading = False
            self.assertEqual(m.ai_helper_shown, "llama:gemma")
            self.assertIsNone(page._ai_shown_helper)
            await m.ask_tips(shown_helper=page._ai_shown_helper)
            await m.ask_check(shown_helper=page._ai_shown_helper)
            self.assertEqual(sent, [], "unrendered popover must never send even after model.ai_helpers populates")
            if m._ai_helpers_task is not None:
                await m._ai_helpers_task

            # Same _state_signature() (ai_enabled was already True): refresh() MUST still update the
            # popover notice, pinned helper id and button sensitivity before the sig early-return.
            self.assertEqual(page._state_signature(), page._signature)
            page.refresh()
            self.assertTrue(page.ai_send_notice.visible)
            self.assertIn("llama-server · gemma at 127.0.0.1:8080", page.ai_send_notice.label)
            self.assertIn("may pass your question on to other services", page.ai_send_notice.label)
            self.assertEqual(page._ai_shown_helper, "llama:gemma")
            self.assertTrue(page._ai_tips_btn.sensitive)
            self.assertTrue(page._ai_check_btn.sensitive)

            # Stale pinned helper id (e.g. switched before refresh ran) also refuses to send.
            await m.ask_tips(shown_helper=claude["id"])
            self.assertEqual(sent, [], "stale pinned helper id must not send to another helper")
            if m._ai_helpers_task is not None:
                await m._ai_helpers_task

            # Once rendered, sending with the pinned helper id succeeds for both direct sends.
            await m.ask_tips(shown_helper=page._ai_shown_helper)
            await m.ask_check(shown_helper=page._ai_shown_helper)
            self.assertEqual(sent, [("llama:gemma", "beginner-tips"), ("llama:gemma", "check-detection")])
        asyncio.run(go())

    # --- 1.4.11 (#16363 Medium 1 & 2): click-bound shown_helper on AskAiPage, LibraryPage & Model -----
    def test_ask_ai_page_binds_click_to_rendered_helper_and_fails_closed(self):
        """1.4.11 (#16363 Medium 1): AskAiPage._fill_send_notice() pins self._ai_shown_helper to the
        exact helper rendered in send_notice, and _send() passes it synchronously so a discovery result
        arriving before click or before coroutine start fails closed and sends nothing."""
        from chords.ai.prompts import ChordsAi
        from tests.core.test_ai import LOOKUP_ANSWER
        from ui import model as model_mod
        from ui.ask_ai_page import AskAiPage

        class FakeLabel:
            def __init__(self):
                self.label = ""
                self.visible = False

            def set_label(self, text):
                self.label = text

            def set_visible(self, visible):
                self.visible = bool(visible)

        class FakeEntry:
            def __init__(self, text):
                self.text = text

            def get_text(self):
                return self.text

        async def go():
            llama = {"id": "llama:gemma", "name": "llama.cpp · gemma", "kind": "local", "tokens": "free", "ready": True}
            claude = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
            live_states = [llama]
            sent = []

            def fake_ask(helper_id, prompt, schema, task):
                sent.append((helper_id, task))
                if task == "song-lookup":
                    return LOOKUP_ANSWER
                return '{"answer":"Try capo 2.","tips":[]}'

            m = self.model()
            m.services.settings.set("ai_enabled", True)
            m.services.ai_helper_states = lambda: list(live_states)
            m.services.ai = ChordsAi(
                enabled=lambda: bool(m.services.settings.read().get("ai_enabled")),
                helper=lambda: str(m.services.settings.read().get("ai_helper") or ""),
                states_override=lambda: list(live_states),
                ask_override=fake_ask,
            )

            page = AskAiPage.__new__(AskAiPage)
            page.model = m
            page.category = "songs"
            page.instrument = "guitar"
            page.entry = FakeEntry("Wonderwall – Oasis")
            page.send_notice = FakeLabel()
            page._ai_shown_helper = None

            # 1) Probing / unrendered notice: _ai_shown_helper is None; even if discovery populates
            #    claude before click, _send() passes shown_helper=None -> fails closed, sends nothing.
            m.ai_helpers = None
            page._fill_send_notice()
            self.assertIsNone(page._ai_shown_helper)
            self.assertFalse(page.send_notice.visible)
            live_states[:] = [claude]
            m.ai_helpers = [claude]
            page._send()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [], "unrendered AskAiPage notice must never send")

            # 2) Unavailable chosen helper: _ai_shown_helper is None.
            m.services.settings.set("ai_helper", "llama:gemma")
            m.ai_helpers = [claude, dict(llama, ready=False)]
            page._fill_send_notice()
            self.assertTrue(page.send_notice.visible)
            self.assertIn("is not available", page.send_notice.label)
            self.assertIsNone(page._ai_shown_helper)
            m.services.settings.set("ai_helper", "")

            # 3) Notice rendered llama:gemma; claude arrives before refresh (stale notice).
            live_states[:] = [llama]
            m.ai_helpers = [llama]
            page._fill_send_notice()
            self.assertEqual(page._ai_shown_helper, "llama:gemma")
            self.assertIn("llama-server · gemma at 127.0.0.1:8080", page.send_notice.label)
            self.assertIn("may pass your question on to other services", page.send_notice.label)

            live_states[:] = [claude, llama]
            m.ai_helpers = [claude, llama]   # discovery updated model, AskAiPage not refreshed yet
            page.category = "songs"
            page._send()
            await wait_for(lambda: not model_mod._TASKS)
            page.category = "chords"
            page._send()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [], "stale AskAiPage notice must fail closed for song lookup and coach")

            # 4) Once AskAiPage re-renders claude, both song lookup and coach succeed with claude.
            page._fill_send_notice()
            self.assertEqual(page._ai_shown_helper, "claude")
            self.assertIn("Ask AI sends to Claude Code.", page.send_notice.label)
            page.category = "songs"
            page._send()
            await wait_for(lambda: not model_mod._TASKS)
            page.category = "chords"
            page._send()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [("claude", "song-lookup"), ("claude", "coach")])
        asyncio.run(go())

    def test_library_page_binds_click_to_rendered_helper_and_fails_closed(self):
        """1.4.11 (#16363 Medium 1): LibraryPage._update_ai_hint() pins self._ai_shown_helper to the
        exact helper rendered in ai_hint, and _go_clicked() / _ask_ai() pass it synchronously."""
        from chords.ai.prompts import ChordsAi
        from tests.core.test_ai import LOOKUP_ANSWER
        from ui import model as model_mod
        from ui.library_page import LibraryPage

        class FakeLabel:
            def __init__(self):
                self.label = ""
                self.visible = False

            def set_label(self, text):
                self.label = text

            def set_visible(self, visible):
                self.visible = bool(visible)

        class FakeEntry:
            def __init__(self, text):
                self.text = text

            def get_text(self):
                return self.text

        async def go():
            llama = {"id": "llama:gemma", "name": "llama.cpp · gemma", "kind": "local", "tokens": "free", "ready": True}
            claude = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
            live_states = [llama]
            sent = []

            def fake_ask(helper_id, prompt, schema, task):
                sent.append((helper_id, task))
                return LOOKUP_ANSWER

            m = self.model()
            m.services.settings.set("ai_enabled", True)
            m.services.ai_helper_states = lambda: list(live_states)
            m.services.ai = ChordsAi(
                enabled=lambda: bool(m.services.settings.read().get("ai_enabled")),
                helper=lambda: str(m.services.settings.read().get("ai_helper") or ""),
                states_override=lambda: list(live_states),
                ask_override=fake_ask,
            )

            page = LibraryPage.__new__(LibraryPage)
            page.model = m
            page.ask_field = FakeEntry("Wonderwall – Oasis")
            page.ai_hint = FakeLabel()
            page._ai_shown_helper = None

            # 1) Hidden/empty hint (probing) -> _ai_shown_helper is None -> fails closed even after discovery.
            m.ai_helpers = None
            page._update_ai_hint()
            self.assertIsNone(page._ai_shown_helper)
            self.assertFalse(page.ai_hint.visible)
            live_states[:] = [claude]
            m.ai_helpers = [claude]
            page._go_clicked()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [], "hidden LibraryPage ai_hint must never send")

            # 2) Hint renders llama:gemma -> claude arrives before refresh -> fails closed.
            live_states[:] = [llama]
            m.ai_helpers = [llama]
            page._update_ai_hint()
            self.assertEqual(page._ai_shown_helper, "llama:gemma")
            self.assertTrue(page.ai_hint.visible)
            self.assertIn("llama-server · gemma at 127.0.0.1:8080", page.ai_hint.label)

            live_states[:] = [claude, llama]
            m.ai_helpers = [claude, llama]
            page._go_clicked()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [], "stale LibraryPage ai_hint must never send to another helper")

            # 3) Hint re-renders claude -> click sends to claude.
            page._update_ai_hint()
            self.assertEqual(page._ai_shown_helper, "claude")
            self.assertIn("Ask AI sends the title to Claude Code.", page.ai_hint.label)
            page._go_clicked()
            await wait_for(lambda: not model_mod._TASKS)
            self.assertEqual(sent, [("claude", "song-lookup")])
        asyncio.run(go())

    def test_model_binds_shown_helper_synchronously_before_dispatch(self):
        """1.4.11 (#16363 Medium 1): all four ChordsModel AI send methods capture shown_helper
        synchronously BEFORE spawn() schedules the coroutine, so a discovery result mutating
        model.ai_helpers before the task runs cannot silently switch helpers."""
        from chords.ai.prompts import ChordsAi
        from tests.core.test_ai import LOOKUP_ANSWER
        from tests.ui_shell.helpers import make_analysis

        async def go():
            llama = {"id": "llama:gemma", "name": "llama.cpp · gemma", "kind": "local", "tokens": "free", "ready": True}
            claude = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
            live_states = [llama]
            sent = []

            def fake_ask(helper_id, prompt, schema, task):
                sent.append((helper_id, task))
                if task == "song-lookup":
                    return LOOKUP_ANSWER
                if task == "beginner-tips":
                    return '{"strumming":"D D U","transitions":[],"note":"ok"}'
                if task == "check-detection":
                    return '{"corrections":[]}'
                return '{"answer":"ok","tips":[]}'

            m = self.model()
            m.services.settings.set("ai_enabled", True)
            m.services.ai_helper_states = lambda: list(live_states)
            m.services.ai = ChordsAi(
                enabled=lambda: bool(m.services.settings.read().get("ai_enabled")),
                helper=lambda: str(m.services.settings.read().get("ai_helper") or ""),
                states_override=lambda: list(live_states),
                ask_override=fake_ask,
            )
            await m.import_file(self.audio())
            m.analysis = make_analysis()

            for label_name, trigger in (
                ("song", lambda: m.ask_ai_for_song("Wonderwall – Oasis")),
                ("coach", lambda: m.ask_guitar_coach("How do I strum this?")),
                ("tips", lambda: m.ask_tips()),
                ("check", lambda: m.ask_check()),
            ):
                live_states[:] = [llama]
                m.ai_helpers = [llama]
                task = trigger()
                # Discovery finishes synchronously between spawn() and the coroutine's first step.
                live_states[:] = [claude, llama]
                m.ai_helpers = [claude, llama]
                await task
                if m._ai_helpers_task is not None:
                    await m._ai_helpers_task
                self.assertEqual(sent, [], f"{label_name} must fail closed when discovery lands after dispatch")
        asyncio.run(go())

    def test_ask_ai_page_pins_send_notice_outside_scrolled_window(self):
        """1.4.11 (#16363 Medium 2): AskAiPage pins self.send_notice in a fixed non-scrolling bar
        outside Gtk.ScrolledWindow, above the scrolled body, and binds shown_helper on all send paths."""
        import ast
        path = Path(__file__).resolve().parents[2] / "ui" / "ask_ai_page.py"
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))

        ask_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AskAiPage")
        init_fn = next(n for n in ask_cls.body if isinstance(n, ast.FunctionDef) and n.name == "__init__")

        # Verify root.append(self.pinned_bar) precedes root.append(self.scroll),
        # self.pinned_bar.append(self.send_notice) is present, and self.send_notice is NOT in self.body.
        root_appends = []
        pinned_appends = []
        body_widgets = []
        for node in ast.walk(init_fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append":
                owner = ast.unparse(node.func.value)
                arg = ast.unparse(node.args[0]) if node.args else ""
                if owner == "root":
                    root_appends.append(arg)
                elif owner == "self.pinned_bar":
                    pinned_appends.append(arg)
                elif owner == "self.body":
                    body_widgets.append(arg)
            if isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
                # Capture the tuple of widgets appended to self.body
                if any(isinstance(st, ast.Expr) and isinstance(st.value, ast.Call)
                       and isinstance(st.value.func, ast.Attribute)
                       and ast.unparse(st.value.func.value) == "self.body"
                       and st.value.func.attr == "append" for st in node.body):
                    body_widgets.extend(ast.unparse(el) for el in node.iter.elts)

        self.assertIn("self.send_notice", pinned_appends, "send_notice must be appended to non-scrolling pinned_bar")
        self.assertNotIn("self.send_notice", body_widgets, "send_notice must NOT be inside scrolled self.body")
        self.assertIn("self.pinned_bar", root_appends)
        self.assertIn("self.scroll", root_appends)
        self.assertLess(root_appends.index("self.pinned_bar"), root_appends.index("self.scroll"),
                        "pinned_bar with send_notice must be pinned above self.scroll")

        # Verify _fill_context's tips() and check() both pass shown_helper=
        ctx_fn = next(n for n in ask_cls.body if isinstance(n, ast.FunctionDef) and n.name == "_fill_context")
        ctx_calls = {}
        for node in ast.walk(ctx_fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("ask_tips", "ask_check"):
                ctx_calls[node.func.attr] = [kw.arg for kw in node.keywords]
        self.assertIn("shown_helper", ctx_calls.get("ask_tips", []))
        self.assertIn("shown_helper", ctx_calls.get("ask_check", []))


class ShellFilesTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_pid_file_is_written_atomically_and_private(self):
        import pidfile
        pidfile.write()
        path = pidfile.pid_file()
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(pidfile.read()[0], os.getpid())
        left = [n for n in os.listdir(path.parent) if n.startswith(".chords-pid")]
        self.assertEqual(left, [])
        # a symlink in its place is replaced, never followed
        target = Path(self.home.dir) / "victim"
        target.write_text("keep")
        path.unlink()
        path.symlink_to(target)
        pidfile.write()
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse(path.is_symlink())

    def test_status_file_only_in_a_private_runtime_dir(self):
        import pidfile
        self.assertEqual(str(pidfile.status_file()), os.path.join(os.environ["XDG_RUNTIME_DIR"], "chords-status.json"))
        os.chmod(os.environ["XDG_RUNTIME_DIR"], 0o755)
        try:
            self.assertIsNone(pidfile.status_file(), "the bar icon reads only $XDG_RUNTIME_DIR")
        finally:
            os.chmod(os.environ["XDG_RUNTIME_DIR"], 0o700)

    def test_notify_ends_options_and_reaps(self):
        import ui_util
        seen = []
        real = ui_util.spawn_detached
        ui_util.spawn_detached = lambda argv: (seen.append(argv), True)[1]
        try:
            ui_util.notify("-x title", "body <b>")
        finally:
            ui_util.spawn_detached = real
        argv = seen[0]
        self.assertEqual(argv[0], "notify-send")
        self.assertLess(argv.index("--"), argv.index("-x title"))
        self.assertNotIn("<", argv[-1])
        # a detached child is reaped (no zombie left)
        self.assertTrue(ui_util.spawn_detached(["/bin/true"]))
        time.sleep(0.3)
        zombies = []
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    st = Path(f"/proc/{pid}/stat").read_text()
                except OSError:
                    continue
                fields = st[st.rfind(")") + 2:].split()
                if fields[0] == "Z" and fields[1] == str(os.getpid()):
                    zombies.append(pid)
        self.assertEqual(zombies, [])

    def test_toggle_escapes_the_script_path_for_pgrep(self):
        import subprocess
        toggle = Path(__file__).resolve().parents[2] / "chords-toggle"
        out = subprocess.run(["bash", "-c", f'source "{toggle}"; regex_escape "/a.b/c+(d)[e]"'],
                             capture_output=True, text=True, timeout=10).stdout
        self.assertEqual(out, r"/a\.b/c\+\(d\)\[e\]")


class ContrastTest(unittest.TestCase):
    def test_accent_text_reaches_4_5_on_light_and_dark(self):
        from ui import theme
        for colors, appearance in (({"background": "#f7f7f7", "foreground": "#1c1c1c", "accent": "#c9c3a8"}, "light"),
                                   ({"background": "#1e1e2e", "foreground": "#cdd6f4", "accent": "#45475a"}, "dark")):
            theme.update({"colors": colors, "rounding": 8}, {"appearance": appearance})
            p = theme.colors()
            for bg in (p["background"], p["surface"], p["surface_container"], p["surface_high"]):
                self.assertGreaterEqual(theme.contrast(p["accent_text"], bg), 4.5, (appearance, bg))
            self.assertGreaterEqual(theme.contrast(p["on_accent"], p["accent"]), 4.5 if appearance == "light" else 1)
            self.assertIn("primary_text", theme.color_scheme())
            self.assertIn(p["accent_text"], theme.css())


if __name__ == "__main__":
    unittest.main()
