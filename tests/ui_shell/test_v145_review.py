"""1.4.5 (marketplace review #16363, HANCORE 2026-12-03):

1. A helper chosen in Settings › AI that is not available is never replaced by another one (a local
   LLM that is down must not send the question to a signed-in cloud agent): Ask AI stops with
   "<helper> is not available" and the window says so where Ask AI is pressed.
2. YouTube is searched only on an explicit click (the videos card's Search YouTube / Retry / refresh,
   each saying that it searches YouTube online), never while Ask AI writes out a song or when such a
   song is opened, so "the question never leaves this computer" stays true for a local helper.
3. agy r1 Low 1: the helper a question goes to is the one the window showed (Automatic: an agent that
   signed in since the last check is not used under a "runs on this PC" banner; nothing is sent, the
   window checks again and says "The AI helper changed to …"); the Ask AI page checks on showing.
4. agy r1 Low 2: a legacy "shared" helper setting shows as Automatic in both drop-downs.

Model and core parts run without a display; the card and the hints run offscreen on a private
gtk4-broadwayd (never the user's desktop; skipped without broadway)."""
from __future__ import annotations

import asyncio
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, broadway_display, make_services, settle
from tests.core.test_ai import LOOKUP_ANSWER
from tests.ui_shell import test_ask_ai_helper_selector as selector

CLOUD = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True,
         "signed_in": True}
LOCAL_DOWN = {"id": "llama:gemma", "name": "llama.cpp · gemma", "kind": "local", "tokens": "free",
              "ready": False, "signed_in": False}
LOCAL_UP = {"id": "ollama:qwen3", "name": "Ollama · qwen3", "kind": "local", "tokens": "free", "ready": True,
            "signed_in": True}

DISPLAY = broadway_display()


class NoCloudFallbackTest(unittest.TestCase):
    """Finding 1 in chords/ai/prompts.py → ChordsAi.resolve_helper()."""

    def ai(self, chosen, states, used):
        from chords.ai.prompts import ChordsAi
        return ChordsAi(helper=lambda: chosen, enabled=lambda: True, states_override=lambda: states,
                        ask_override=lambda h, *a: used.append(h) or LOOKUP_ANSWER)

    def test_local_helper_down_never_goes_to_the_signed_in_cloud_agent(self):
        from chords.ai.ask_ai import AskError, HelperUnavailable
        used = []
        ai = self.ai("llama:gemma", [CLOUD, LOCAL_DOWN], used)
        with self.assertRaises(HelperUnavailable) as caught:
            ai.lookup_song(title="Song", artist="Artist")
        self.assertIsInstance(caught.exception, AskError)
        self.assertEqual(caught.exception.unavailable_helper, "llama.cpp · gemma")
        self.assertEqual(str(caught.exception), "llama.cpp · gemma is not available")
        for call in (lambda: ai.check_detection([]), lambda: ai.beginner_tips(["G"]),
                     lambda: ai.guitar_coach("How?")):
            with self.assertRaises(HelperUnavailable):
                call()
        self.assertEqual(used, [], "nothing was asked")

    def test_a_chosen_helper_that_is_gone_names_its_id(self):
        from chords.ai.ask_ai import HelperUnavailable
        used = []
        with self.assertRaisesRegex(HelperUnavailable, "^lmstudio:mistral is not available$"):
            self.ai("lmstudio:mistral", [CLOUD], used).lookup_song(title="x")
        self.assertEqual(used, [])

    def test_the_chosen_helper_and_automatic_still_work(self):
        used = []
        self.ai("ollama:qwen3", [CLOUD, LOCAL_UP], used).lookup_song(title="x")
        self.ai("", [CLOUD, LOCAL_UP], used).lookup_song(title="x")
        self.ai("shared", [LOCAL_DOWN, LOCAL_UP], used).lookup_song(title="x")
        self.assertEqual(used, ["ollama:qwen3", "claude", "ollama:qwen3"])

    def test_automatic_sends_only_to_the_helper_the_window_showed(self):
        from chords.ai.ask_ai import HelperChanged
        used = []
        ai = self.ai("", [CLOUD, LOCAL_UP], used)      # an agent signed in after the window showed the local LLM
        for call in (lambda: ai.lookup_song(title="x", shown_helper="ollama:qwen3"),
                     lambda: ai.check_detection([], shown_helper="ollama:qwen3"),
                     lambda: ai.beginner_tips(["G"], shown_helper="ollama:qwen3"),
                     lambda: ai.guitar_coach("How?", shown_helper="ollama:qwen3")):
            with self.assertRaises(HelperChanged) as caught:
                call()
            self.assertEqual(caught.exception.changed_helper, "Claude Code")
        with self.assertRaises(HelperChanged):
            ai.lookup_song(title="x", shown_helper=None)          # the window showed no helper at all
        self.assertEqual(used, [], "nothing was sent")
        ai.lookup_song(title="x", shown_helper="claude")
        ai.lookup_song(title="x")                                # no window (chords-core): as before
        self.assertEqual(used, ["claude", "claude"])

    def test_choose_helper_has_no_fallback_either(self):
        from chords.ai.ask_ai import choose_helper
        self.assertIsNone(choose_helper("llama:gemma", [CLOUD, LOCAL_DOWN]))
        self.assertEqual(choose_helper("", [CLOUD, LOCAL_DOWN]), "claude")

    def test_error_text_tells_the_user_what_to_do(self):
        from chords import i18n
        from chords.ai.ask_ai import HelperUnavailable
        from ui.labels import error_text
        i18n.configure_language("en")
        self.assertEqual(error_text(HelperUnavailable("llama.cpp · gemma")),
                         "llama.cpp · gemma is not available. Start it or choose another helper in Settings › AI.")
        from chords.ai.ask_ai import HelperChanged
        self.assertEqual(error_text(HelperChanged("Claude Code")),
                         "The AI helper changed to Claude Code. Ask again to use it.")
        i18n.configure_language("de")
        try:
            self.assertTrue(error_text(HelperUnavailable("X")).startswith("X ist nicht verfügbar."))
            self.assertTrue(error_text(HelperChanged("X")).startswith("Der KI-Helfer hat zu X gewechselt."))
        finally:
            i18n.configure_language("en")


class TranslationsTest(unittest.TestCase):
    def test_new_texts_are_in_all_languages(self):
        import json
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        about = next(k for k in json.loads((root / "translations" / "de.json").read_text(encoding="utf-8"))
                     if k.startswith("Songs: ~/.local/share/omarchy-chords/library (only you can read it); rhythm"))
        self.assertIn("when you press Search YouTube on a song’s videos card", about)
        self.assertNotIn("when Ask AI writes out a song", about)
        keys = ("Search YouTube", "Searches YouTube online: the song’s title and artist go to YouTube.",
                "{0} is not available. Start it or choose another helper in Settings › AI.",
                "The AI helper changed to {0}. Ask again to use it.", about)
        for code in ("de", "fr", "es", "it", "pt", "nl", "pl"):
            catalog = json.loads((root / "translations" / f"{code}.json").read_text(encoding="utf-8"))
            for key in keys:
                self.assertIn(key, catalog, code)
                self.assertNotEqual(catalog[key], key, code)
                self.assertIn("YouTube" if "YouTube" in key else "{0}", catalog[key], code)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, engine=None):
        from ui.model import ChordsModel
        m = ChordsModel(make_services(engine))
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        m.on_open_page = lambda _p: None
        return m

    def test_helper_in_use_is_none_while_the_chosen_one_is_down(self):
        m = self.model()
        m.ai_helpers = [CLOUD, LOCAL_DOWN]
        m.services.settings.set("ai_helper", "llama:gemma")
        self.assertIsNone(m.ai_helper_in_use)
        self.assertEqual(m.ai_helper_unavailable, "llama.cpp · gemma")
        self.assertFalse(m.show_token_hint)
        m.ai_helpers = [CLOUD, dict(LOCAL_DOWN, ready=True)]
        self.assertEqual(m.ai_helper_in_use["id"], "llama:gemma")
        self.assertIsNone(m.ai_helper_unavailable)
        m.services.settings.set("ai_helper", "")
        self.assertIsNone(m.ai_helper_unavailable)
        self.assertEqual(m.ai_helper_in_use["id"], "claude")
        m.dispose()

    def test_a_new_helper_is_not_used_under_the_old_banner(self):
        async def go():
            from chords.ai.prompts import ChordsAi
            live = [LOCAL_UP]
            used = []
            ai = ChordsAi(helper=lambda: "", enabled=lambda: True, states_override=lambda: list(live),
                          ask_override=lambda h, *a: used.append(h) or LOOKUP_ANSWER)
            from ui.model import ChordsModel
            services = make_services(ai=ai)
            services.ai_helper_states = lambda: list(live)
            m = ChordsModel(services)
            notices = []
            m.notices.listen(lambda n: notices.append(n))
            m.on_open_page = lambda _p: None
            await m.refresh_ai_helpers()
            self.assertEqual(m.ai_helper_shown, "ollama:qwen3")     # "Runs on this PC with Ollama · qwen3"
            live.insert(0, CLOUD)                                     # Claude Code signs in meanwhile
            await m.ask_ai_for_song("Wonderwall – Oasis")
            await settle(40)
            self.assertEqual(used, [], "nothing was sent")
            self.assertIn("The AI helper changed to Claude Code. Ask again to use it.",
                          [getattr(n, "text", n) for n in notices])
            for _ in range(100):                                      # the window checked again
                if m.ai_helper_shown == "claude":
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(m.ai_helper_shown, "claude")
            await m.ask_ai_for_song("Wonderwall – Oasis")           # asked again: under the new banner
            await settle(40)
            self.assertEqual(used, ["claude"])
            m.dispose()
        asyncio.run(go())

    def test_legacy_shared_setting_is_automatic(self):
        from ui.ask_ai_page import helper_choices
        m = self.model()
        m.ai_helpers = [CLOUD, LOCAL_UP]
        m.services.settings.set("ai_helper", "shared")
        self.assertEqual(m.ai_helper_choice, "")
        self.assertEqual([c[0] for c in helper_choices(m)], ["", "claude", "ollama:qwen3"])
        self.assertEqual(m.ai_helper_shown, "claude")
        m.dispose()

    def test_ask_ai_for_a_song_does_not_search_youtube(self):
        async def go():
            engine = FakeEngine()
            m = self.model(engine)
            m.services.settings.set("ai_enabled", True)
            m.ai_helpers = [LOCAL_UP]
            await m.ask_ai_for_song("Wonderwall – Oasis")
            await settle(40)
            self.assertEqual(m.services.ai.calls, [("lookup", "Wonderwall", "Oasis")])
            self.assertEqual(m.current.title, "Wonderwall")
            self.assertFalse(m.current.has_audio)
            # opening the AI song (no audio yet) again does not search either
            await m.open(m.current.id)
            await settle(40)
            self.assertNotIn("youtube_search", [c[0] for c in engine.calls])
            self.assertIsNone(m.suggested_videos_query)
            # only the explicit search sends the title and artist to YouTube
            await m.search_videos_for_song("Wonderwall Oasis", for_song_id=m.current.id, force=True)
            self.assertEqual([c for c in engine.calls if c[0] == "youtube_search"],
                             [("youtube_search", {"query": "Wonderwall Oasis"})])
            m.dispose()
        asyncio.run(go())


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WindowTest(unittest.TestCase):
    setUpClass = selector.AskAiHelperSelectorTest.setUpClass
    tearDownClass = selector.AskAiHelperSelectorTest.tearDownClass
    setUp = selector.AskAiHelperSelectorTest.setUp
    tearDown = selector.AskAiHelperSelectorTest.tearDown
    run_app = selector.AskAiHelperSelectorTest.run_app

    def test_videos_card_searches_only_on_its_search_youtube_button(self):
        async def check(app):
            from gi.repository import Gtk
            from ui.suggested_videos import SuggestedVideosCard
            m = app.model
            searched = []
            m.search_videos_for_song = lambda q, **kw: searched.append((q, kw))
            card = SuggestedVideosCard(m, query_fallback="Wonderwall Oasis", for_song_id=None)
            buttons, labels = [], []
            stack = [card.widget]
            while stack:
                w = stack.pop()
                if isinstance(w, Gtk.Button):
                    buttons.append(w)
                if isinstance(w, Gtk.Label):
                    labels.append(w.get_label())
                c = w.get_first_child()
                while c is not None:
                    stack.append(c)
                    c = c.get_next_sibling()
            search = next(b for b in buttons if b.get_name() == "search-youtube")
            self.assertIn("Search YouTube", labels)
            self.assertIn("YouTube online", search.get_tooltip_text())
            self.assertTrue(any("YouTube online" in (t or "") for t in labels), "the card says what it sends")
            self.assertEqual(searched, [], "building the card searches nothing")
            search.emit("clicked")
            self.assertEqual(searched, [("Wonderwall Oasis", {"for_song_id": None, "force": True})])
            for b in buttons:
                if b is not search and b.get_tooltip_text() and "videos" in b.get_tooltip_text().lower():
                    self.fail("a search button without the YouTube online hint")
        self.run_app(check, helpers=[selector.CLAUDE])

    def test_hints_name_the_unavailable_chosen_helper(self):
        async def check(app):
            m = app.model
            app.set_setting("ai_enabled", True)
            app.set_setting("ai_helper", "llama:gemma")
            app._test_helper_state["helpers"] = [CLOUD, LOCAL_DOWN]      # what the Ask AI page's check finds
            m.ai_helpers = [CLOUD, LOCAL_DOWN]
            lib = app.home.pages["library"]
            lib.ask_field.set_text("Wonderwall Oasis")
            lib._field_changed()
            self.assertTrue(lib.ai_hint.get_visible())
            self.assertEqual(lib.ai_hint.get_label(), "llama.cpp · gemma is not available. Start it or choose "
                                                      "another helper in Settings › AI.")
            app.home.open("askAi")
            await asyncio.sleep(0.05)
            page = app.home.pages["askAi"]
            page.refresh()
            self.assertTrue(page.helper_label.get_label().startswith("llama.cpp · gemma is not available."))
        self.run_app(check, helpers=[selector.CLAUDE])

    def test_ask_ai_page_checks_the_helpers_when_shown(self):
        async def check(app):
            m = app.model
            for _ in range(10):                                # the window's own start check ends
                await asyncio.sleep(0.02)
            self.assertEqual(m.ai_helper_shown, "ollama:qwen3")
            app._test_helper_state["helpers"] = [selector.CLAUDE, selector.OLLAMA]   # Claude signs in
            app.home.open("askAi")
            for _ in range(20):
                await asyncio.sleep(0.02)
            self.assertEqual(m.ai_helper_shown, "claude", "the banner follows what the next question uses")
            m.asking_coach = True                              # never while a question runs
            calls = []
            real = m.refresh_ai_helpers
            m.refresh_ai_helpers = lambda: calls.append(1) or real()
            app.home.open("library")
            app.home.open("askAi")
            self.assertEqual(calls, [])
            m.asking_coach = False
        self.run_app(check, helpers=[selector.OLLAMA])

    def test_settings_drop_down_shows_legacy_shared_as_automatic(self):
        async def check(app):
            app.set_setting("ai_helper", "shared")
            app.home.open("settings")
            await asyncio.sleep(0.05)
            dd = app.home.pages["settings"].ai_helper_dd
            self.assertNotIn("shared", dd.values)
            self.assertEqual(dd.values[dd.get_selected()], "")
        self.run_app(check, helpers=[selector.CLAUDE])


if __name__ == "__main__":
    unittest.main()
