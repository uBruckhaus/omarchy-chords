"""1.4.8 (pre-publish review round 1): Automatic picks the same helper in the window and when a question
is sent. For every combination of {agent, llama.cpp, LM Studio, Ollama} being ready, built through
``ask_ai.helper_states`` from plugin_ai's own order (agents, then llama, ollama, lmstudio), the window's
``ChordsModel.ai_helper_in_use`` / the Ask AI page's ``_auto_helper`` and ``ChordsAi.resolve_helper`` agree
(no ``HelperChanged``), and Ollama is only chosen when no agent and no local server is ready.

Runs without a display."""
from __future__ import annotations

import itertools
import unittest
from unittest import mock

import plugin_ai
from chords.ai import ask_ai
from tests.ui_shell.helpers import TempHome, make_services

KINDS = {
    "agent": plugin_ai.Helper("claude", "Claude Code", "agent", "plan", True, ""),
    "llama": plugin_ai.Helper("llama:gemma", "Local LLM · gemma", "local", "free", True, ""),
    "ollama": plugin_ai.Helper("ollama:qwen3", "Ollama · qwen3", "local", "free", True, ""),
    "lmstudio": plugin_ai.Helper("lmstudio:mistral", "LM Studio · mistral", "local", "free", True, ""),
}
EXPECTED_ORDER = ("agent", "llama", "lmstudio", "ollama")


class AutomaticAgreesTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_window_and_resolver_pick_the_same_helper(self):
        from chords.ai.prompts import ChordsAi
        from ui.ask_ai_page import _auto_helper
        from ui.model import ChordsModel
        for n in range(1, 5):
            for combo in itertools.combinations(("agent", "llama", "ollama", "lmstudio"), n):
                found = [KINDS[k] for k in ("agent", "llama", "ollama", "lmstudio") if k in combo]
                with mock.patch.object(plugin_ai, "helpers", lambda found=found, **_kw: found), \
                        mock.patch.object(ask_ai, "ollama_cloud_models", lambda: set()):
                    states = ask_ai.helper_states()
                want = KINDS[next(k for k in EXPECTED_ORDER if k in combo)].id
                m = ChordsModel(make_services())
                m.ai_helpers = states
                self.assertEqual(m.ai_helper_shown, want, combo)
                self.assertEqual(_auto_helper(m.ai_ready_helpers)["id"], want, combo)
                ai = ChordsAi(helper=lambda: "", enabled=lambda: True, states_override=lambda s=states: s)
                self.assertEqual(ai.resolve_helper(m.ai_helper_shown), want, combo)
                self.assertEqual(ask_ai.choose_helper("", states), want, combo)
                m.dispose()


if __name__ == "__main__":
    unittest.main()
