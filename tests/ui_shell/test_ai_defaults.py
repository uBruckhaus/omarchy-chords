"""Ask AI defaults (Uwe's rule for all plugins): on by itself while an agent or local LLM is ready,
the user's own switch always wins, and the token-use hint can be closed or switched off."""
from __future__ import annotations

import unittest

from tests.ui_shell.helpers import TempHome, make_services, run

AGENT = {"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan", "ready": True}
PI = {"id": "pi", "name": "pi", "kind": "agent", "tokens": "plan", "ready": True}
LOCAL = {"id": "ollama:qwen3", "name": "Ollama · qwen3", "kind": "local", "tokens": "free", "ready": True}
SLEEPING = {"id": "llama:gemma", "name": "llama.cpp · gemma", "kind": "local", "tokens": "free", "ready": False}


class AiDefaultsTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from ui.model import ChordsModel
        self.services = make_services()
        self.m = ChordsModel(self.services)

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def helpers(self, *hs):
        self.m.ai_helpers = list(hs)

    # --- settings file -----------------------------------------------------------------------------
    def test_setting_is_three_state_and_defaults_to_automatic(self):
        from chords.settings import SETTING_DEFAULTS, SettingsStore, ai_effective
        self.assertIsNone(SETTING_DEFAULTS["ai_enabled"])
        self.assertTrue(SettingsStore.valid("ai_enabled", None))
        self.assertTrue(SettingsStore.valid("ai_enabled", False))
        self.assertFalse(SettingsStore.valid("ai_enabled", "yes"))
        self.assertTrue(SETTING_DEFAULTS["ai_token_hint"])
        self.assertTrue(ai_effective(None, [AGENT]))
        self.assertFalse(ai_effective(None, []))
        self.assertFalse(ai_effective(False, [AGENT]))
        self.assertTrue(ai_effective(True, []))

    # --- automatic on --------------------------------------------------------------------------------
    def test_on_by_itself_when_a_helper_is_ready(self):
        self.helpers()
        self.assertTrue(self.m.ai_auto)
        self.assertFalse(self.m.ai_enabled)
        self.helpers(SLEEPING)
        self.assertFalse(self.m.ai_enabled, "an installed but stopped server is not enough")
        self.helpers(LOCAL)
        self.assertTrue(self.m.ai_enabled)

    def test_the_users_off_is_kept_even_with_helpers(self):
        self.services.settings.set("ai_enabled", False)
        self.helpers(AGENT, LOCAL)
        self.assertFalse(self.m.ai_auto)
        self.assertFalse(self.m.ai_enabled)
        self.assertFalse(self.m.ai_possible)
        self.services.settings.set("ai_enabled", True)
        self.helpers()
        self.assertTrue(self.m.ai_enabled, "switched on by the user stays on")

    def test_possible_while_still_checking(self):
        self.m.ai_helpers = None
        self.assertTrue(self.m.ai_possible)
        self.services.settings.set("ai_enabled", False)
        self.assertFalse(self.m.ai_possible)

    def test_refresh_loads_helpers_off_the_loop(self):
        states = [AGENT, {"id": "pi:ollama/qwen3", "name": "pi · qwen3", "kind": "local", "tokens": "free"}]

        self.services.ai_helper_states = lambda: states

        async def go():
            return await self.m.refresh_ai_helpers()
        got = run(go())
        self.assertEqual([h["id"] for h in got], ["claude", "pi:ollama/qwen3"])
        self.assertTrue(all("ready" in h and "kind" in h and "tokens" in h for h in got))
        self.assertTrue(self.m.ai_enabled)

    def test_a_failing_check_means_no_helpers(self):
        def boom():
            raise OSError("boom")
        self.services.ai_helper_states = boom

        async def go():
            return await self.m.refresh_ai_helpers()
        self.assertEqual(run(go()), [])
        self.assertFalse(self.m.ai_enabled)

    # --- which helper -------------------------------------------------------------------------------
    def test_helper_in_use_prefers_the_choice_then_agents(self):
        self.helpers(LOCAL, PI, AGENT)
        self.assertEqual(self.m.ai_helper_in_use["id"], "pi", "agents before local models")
        self.services.settings.set("ai_helper", "ollama:qwen3")
        self.assertEqual(self.m.ai_helper_in_use["id"], "ollama:qwen3")
        self.services.settings.set("ai_helper", "llama:gemma")
        self.helpers(SLEEPING, LOCAL)
        self.assertIsNone(self.m.ai_helper_in_use, "a chosen helper that is not ready is not replaced")
        self.assertEqual(self.m.ai_helper_unavailable, "llama.cpp · gemma")

    # --- token hint ---------------------------------------------------------------------------------
    def test_token_hint_close_and_never_again(self):
        self.helpers(AGENT)
        self.assertTrue(self.m.show_token_hint)
        self.m.close_token_hint()
        self.assertFalse(self.m.show_token_hint)
        self.assertIsNot(self.services.settings.read().get("ai_token_hint"), False, "closing is for this run only")
        self.m.token_hint_closed = False
        self.m.close_token_hint(forever=True)
        self.assertIs(self.services.settings.read().get("ai_token_hint"), False)
        self.m.token_hint_closed = False
        self.assertFalse(self.m.show_token_hint, "switched off stays off")

    def test_token_hint_never_again_survives_a_failed_save(self):
        """1.4.3 Low: "Don't show again" with an unwritable settings file is a notice, not a crash."""
        self.helpers(AGENT)
        seen = []
        self.m.notices.listen(lambda n: seen.append(n.text))

        def broken(key, value):
            raise PermissionError("read-only settings")
        self.services.settings.set = broken
        self.m.close_token_hint(forever=True)      # must not raise
        self.assertTrue(self.m.token_hint_closed)
        self.assertFalse(self.m.show_token_hint, "closed for this run even though the save failed")
        self.assertTrue(seen, "the failed save is reported as a notice")

    def test_no_hint_without_a_helper(self):
        self.helpers()
        self.assertFalse(self.m.show_token_hint)


if __name__ == "__main__":
    unittest.main()
