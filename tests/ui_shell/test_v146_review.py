"""1.4.6 (leftover agy Lows of 1.4.5, and Maprisma Chords 1.7.5's "agents are never local" rule):

1. Only llama:/lmstudio: servers count as local (1.4.8: Ollama no longer); an agent never does (pi or Hermes with a local
   default model, pi:<provider>/<model>), so the helper id the window showed also fixes "local".
2. ChordsAi.resolve_helper probes the helpers once, also when it names a changed helper.
3. A click before the first helper check finished sends nothing (no helper was shown yet).
4. HelperUnavailable makes the window check the helpers again, like HelperChanged.
5. The YouTube search cache keeps at most VIDEO_CACHE_MAX searches.
6. Clipboard and drop offers get a deadline (offer_deadline) before their stream arrives.

Runs without a display."""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from tests.core.test_ai import LOOKUP_ANSWER
from tests.ui_shell.helpers import FakeEngine, TempHome, make_services, settle

CLOUD = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True,
         "signed_in": True}


class AgentsAreNeverLocalTest(unittest.TestCase):
    def test_only_model_servers_are_local(self):
        import plugin_ai
        from chords.ai import ask_ai
        found = [plugin_ai.Helper("pi", "pi · qwen3", "agent", "free", True, "Its model runs on this PC."),
                 plugin_ai.Helper("hermes", "Hermes · qwen3", "agent", "free", True, ""),
                 plugin_ai.Helper("pi:ollama/qwen3", "pi · qwen3", "local", "free", True, ""),
                 plugin_ai.Helper("ollama:qwen3", "Ollama · qwen3", "local", "free", True, ""),
                 plugin_ai.Helper("llama:gemma", "llama.cpp · gemma", "local", "free", True, ""),
                 plugin_ai.Helper("lmstudio:", "LM Studio", "local", "free", False, "")]
        with mock.patch.object(plugin_ai, "helpers", lambda **_kw: found), \
                mock.patch.object(ask_ai, "ollama_cloud_models", lambda: set()):   # 1.4.7: Ollama's list read
            states = {s["id"]: s for s in ask_ai.helper_states()}
        # 1.4.10: no state carries "local" at all; kind/tokens are the id's tier and cost only
        for hid in ("pi", "hermes", "pi:ollama/qwen3"):
            self.assertEqual(("local" in states[hid], states[hid]["kind"], states[hid]["tokens"]),
                             (False, "agent", "plan"), hid)
        self.assertEqual(("local" in states["ollama:qwen3"], states["ollama:qwen3"]["kind"],
                          states["ollama:qwen3"]["tokens"]), (False, "ollama", "plan"))
        for hid in ("llama:gemma", "lmstudio:"):
            self.assertEqual(("local" in states[hid], states[hid]["kind"], states[hid]["tokens"]),
                             (False, "local", "free"), hid)
        self.assertFalse(ask_ai.is_first_tier_id("pi:llama/x"))
        self.assertFalse(ask_ai.is_first_tier_id(None))


class ResolveOnceTest(unittest.TestCase):
    def test_changed_helper_is_named_from_the_same_probe(self):
        from chords.ai.ask_ai import HelperChanged
        from chords.ai.prompts import ChordsAi
        probes = []

        def states():
            probes.append(1)
            return [CLOUD]
        ai = ChordsAi(helper=lambda: "", enabled=lambda: True, states_override=states,
                      ask_override=lambda *a: LOOKUP_ANSWER)
        with self.assertRaises(HelperChanged) as caught:
            ai.resolve_helper("ollama:qwen3")
        self.assertEqual(caught.exception.changed_helper, "Claude Code")
        self.assertEqual(len(probes), 1)


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_click_before_the_first_check_sends_nothing(self):
        async def go():
            from chords.ai.prompts import ChordsAi
            from ui.model import ChordsModel
            used = []
            ai = ChordsAi(helper=lambda: "", enabled=lambda: True, states_override=lambda: [CLOUD],
                          ask_override=lambda h, *a: used.append(h) or LOOKUP_ANSWER)
            services = make_services(ai=ai)
            services.ai_helper_states = lambda: [CLOUD]
            m = ChordsModel(services)
            notices = []
            m.notices.listen(lambda n: notices.append(getattr(n, "text", n)))
            m.on_open_page = lambda _p: None
            self.assertIsNone(m.ai_helpers)                    # the start check has not finished
            await m.ask_ai_for_song("Wonderwall – Oasis")
            await settle(40)
            self.assertEqual(used, [], "no helper was shown yet: nothing sent")
            self.assertIn("The AI helper changed to Claude Code. Ask again to use it.", notices)
            self.assertEqual(m.ai_helper_shown, "claude")
            await m.ask_ai_for_song("Wonderwall – Oasis")
            await settle(40)
            self.assertEqual(used, ["claude"])
            m.dispose()
        asyncio.run(go())

    def test_unavailable_helper_checks_the_helpers_again(self):
        from chords.ai.ask_ai import AskError, HelperUnavailable
        from ui.model import ChordsModel
        m = ChordsModel(make_services())
        calls = []
        m.refresh_ai_helpers = lambda: calls.append(1)
        self.assertTrue(m.ai_error_text(HelperUnavailable("llama.cpp · gemma")).startswith(
            "llama.cpp · gemma is not available."))
        self.assertEqual(calls, [1])
        m.ai_error_text(AskError("timeout"))
        self.assertEqual(calls, [1])
        m.dispose()

    def test_video_cache_is_capped(self):
        async def go():
            from ui import model as model_mod
            from ui.model import ChordsModel
            m = ChordsModel(make_services(FakeEngine()))
            for i in range(model_mod.VIDEO_CACHE_MAX + 6):
                await m.search_videos_for_song(f"Song {i}")
            self.assertEqual(len(m._video_cache), model_mod.VIDEO_CACHE_MAX)
            self.assertNotIn("song 0", m._video_cache)       # the oldest went first
            self.assertIn(f"song {model_mod.VIDEO_CACHE_MAX + 5}", m._video_cache)
            m.dispose()
        asyncio.run(go())


class OfferDeadlineTest(unittest.TestCase):
    def _spin(self, until, seconds=2.0):
        import time
        from gi.repository import GLib
        ctx = GLib.MainContext.default()
        end = time.monotonic() + seconds
        while not until() and time.monotonic() < end:
            ctx.iteration(False)
            time.sleep(0.005)

    def test_cancels_after_the_deadline_unless_stopped(self):
        from ui.app_look import offer_deadline
        cancel, _stop = offer_deadline(0.02)
        self._spin(cancel.is_cancelled)
        self.assertTrue(cancel.is_cancelled())
        cancel, stop = offer_deadline(0.02)
        stop()
        self._spin(lambda: False, 0.1)
        self.assertFalse(cancel.is_cancelled())



class AgentNotesTest(unittest.TestCase):
    def test_agent_notes_never_say_on_this_pc(self):
        """1.4.9: plugin_ai no longer words pi/Hermes as local and has no pi:<provider>/<model> ids, so
        Chords passes agent notes on as they are. 1.4.10: server notes too (plugin_ai d4d39b8 names the
        server and its address and ends with the forwarding warning; Chords' OLLAMA_NOTE is gone)."""
        from unittest import mock
        import plugin_ai
        from chords.ai import ask_ai

        class H:
            def __init__(self, hid, note):
                self.id, self.ready, self._note = hid, True, note

            def as_dict(self):
                return {"id": self.id, "note": self._note}

        for facts in plugin_ai.HELPERS.values():
            self.assertNotIn("this PC", facts.note)
        warning = plugin_ai.FORWARDING_WARNING.format(helper="Ollama", app="Chords")
        found = [H("pi", "No tools, MCP servers, extensions or project files."),
                 H("ollama:q", f"Ollama at 127.0.0.1:11434. {warning}")]
        with mock.patch.object(ask_ai.plugin_ai, "helpers", return_value=found), \
                mock.patch.object(ask_ai, "ollama_cloud_models", lambda: set()):   # 1.4.7: Ollama's list read
            notes = {s["id"]: s["note"] for s in ask_ai.helper_states()}
        self.assertEqual(notes["pi"], "No tools, MCP servers, extensions or project files.")
        self.assertEqual(notes["ollama:q"], f"Ollama at 127.0.0.1:11434. {warning}")


if __name__ == "__main__":
    unittest.main()
