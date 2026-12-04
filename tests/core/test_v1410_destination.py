"""1.4.10: marketplace review #16363, two Mediums (83bdf1c).

(a) Every send names its destination and shows the forwarding warning before the click, on every entry
    point (Ask AI page, Sheet's Ask AI menu, Library quick-add), never hidden with the token hint:
    ``ui.labels.send_notice`` / ``helper_destination`` / ``helper_forwarding`` over
    ``chords.ai.ask_ai.helper_destination`` (``plugin_ai.destination``).
(b) No locality promise anywhere: a same-user loopback listener is no proof of local inference, so no
    text, note, state key or translation says a question stays on this computer; ``is_first_tier_id``
    only orders Automatic.

Runs without a display and without a model server (the widgets are in tests/ui_sheet/test_v1410_send_notice.py
and tests/ui_shell/test_ask_ai_helper_selector.py)."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

import plugin_ai
from chords.ai import ask_ai

ROOT = Path(__file__).resolve().parents[2]
WARN = "may pass your question on to other services (for example a cloud model); Chords cannot check this."
PROMISES = re.compile(r"(?i:runs on this PC|never leaves? this computer|nothing leaves|stays on this PC|"
                      r"local LLM|Local model \(|count it as local|on this PC with)|\(Local\)")


class DestinationTest(unittest.TestCase):
    def test_destination_names_the_helper_and_a_server_address_from_the_id(self):
        self.assertEqual(ask_ai.helper_destination({"id": "claude", "name": "Claude Code"}), "Claude Code")
        self.assertEqual(ask_ai.helper_destination({"id": "pi", "name": "pi · qwen3"}), "pi · qwen3")
        self.assertEqual(ask_ai.helper_destination({"id": "llama:gemma", "name": "Private model on my PC"}),
                         "llama-server · gemma at 127.0.0.1:8080")
        self.assertEqual(ask_ai.helper_destination({"id": "lmstudio:m", "name": "x"}), "LM Studio · m at 127.0.0.1:1234")
        self.assertEqual(ask_ai.helper_destination({"id": "ollama:qwen3", "name": "x"}),
                         "Ollama · qwen3 at 127.0.0.1:11434")
        self.assertEqual(ask_ai.helper_destination({"id": "llama:gemma"}, address=False), "llama-server · gemma")

    def test_send_notice_for_every_kind_of_helper(self):
        from ui.labels import helper_destination, helper_forwarding, send_notice
        cases = {
            "claude": ("Claude Code", "Claude Code"),
            "llama:gemma": ("llama-server · gemma at 127.0.0.1:8080", "llama-server · gemma"),
            "lmstudio:m": ("LM Studio · m at 127.0.0.1:1234", "LM Studio · m"),
            "ollama:q": ("Ollama · q at 127.0.0.1:11434", "Ollama · q"),
        }
        for hid, (where, name) in cases.items():
            state = {"id": hid, "name": "Claude Code" if hid == "claude" else "looks local", "kind": "local",
                     "tokens": "free", "ready": True}
            self.assertEqual(helper_destination(state), where, hid)
            self.assertEqual(helper_forwarding(state), f"{name} {WARN}", hid)
            self.assertEqual(send_notice(state), f"Ask AI sends to {where}. {name} {WARN}", hid)
            self.assertNotRegex(send_notice(state), PROMISES)
        self.assertEqual(send_notice(None), "")
        self.assertEqual(send_notice({"name": "no id"}), "")
        self.assertEqual(send_notice(None, "llama-server · gemma"),
                         "llama-server · gemma is not available. Start it or choose another helper in Settings › AI.")

    def test_server_notes_are_translated_sentence_by_sentence(self):
        from ui.labels import helper_note
        note = f"llama-server at 127.0.0.1:8080. " + plugin_ai.FORWARDING_WARNING.format(helper="llama-server",
                                                                                         app="Chords")
        self.assertEqual(helper_note(note), f"llama-server at 127.0.0.1:8080. llama-server {WARN}")


class NoLocalityTest(unittest.TestCase):
    def test_helper_states_have_no_local_key_and_name_chords(self):
        seen = {}

        def fake_helpers(**kw):
            seen.update(kw)
            return [plugin_ai.Helper("llama:g", "llama-server · g", "local", "free", True, "n", local=True),
                    plugin_ai.Helper("claude", "Claude Code", "agent", "plan", True, "")]
        with mock.patch.object(plugin_ai, "helpers", fake_helpers):
            states = ask_ai.helper_states()
        self.assertEqual(seen.get("app"), "Chords")
        for s in states:
            self.assertNotIn("local", s, s["id"])
        self.assertFalse(hasattr(ask_ai, "is_local_helper_id"))
        self.assertFalse(hasattr(ask_ai, "OLLAMA_NOTE"))
        import ui.labels
        self.assertFalse(hasattr(ui.labels, "helper_runs_here"))

    def test_first_tier_only_orders(self):
        self.assertTrue(ask_ai.is_first_tier_id("llama:g") and ask_ai.is_first_tier_id("lmstudio:m"))
        self.assertFalse(ask_ai.is_first_tier_id("ollama:q") or ask_ai.is_first_tier_id("pi"))

    def test_no_promise_in_window_sources(self):
        files = list((ROOT / "ui").glob("*.py")) + list((ROOT / "chords" / "ai").glob("*.py")) + [
            ROOT / "README.md", ROOT / "manifest.json", ROOT / "plugin_ai.py"]
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, PROMISES, path.name)

    def test_no_promise_in_the_translation_catalogs(self):
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            import gen_translations
        finally:
            sys.path.remove(str(ROOT / "tools"))
        for key in ("{0} (Local)", "Runs on this PC with {0}", "Checking available agents and local LLMs…",
                    "No tokens and no costs: the question never leaves this computer.",
                    "Uses the AI agent or LLM chosen in Settings › AI. Never returns lyrics."):
            self.assertTrue(gen_translations.promises_locality(key), key)
        for key in ("Ask AI sends to {0}.", "Costs with {0}", "{0} at {1}", "Tuner",
                    "llama-server and LM Studio use no API tokens of an online service."):
            self.assertFalse(gen_translations.promises_locality(key), key)
        new = ("Ask AI sends to {0}.", "{0} at {1}", "{0} at {1}.", "Costs with {0}",
               "{0} may pass your question on to other services (for example a cloud model); {1} cannot check this.",
               "Ask AI sends the title to {0}. Enter only searches your library.",
               "llama-server and LM Studio use no API tokens of an online service.",
               "Uses the AI agent or model server chosen in Settings › AI. Never returns lyrics.")
        for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
            table = json.loads((ROOT / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
            for key in table:
                self.assertNotRegex(key, PROMISES, (lang, key))
            for key in new:
                self.assertTrue(table.get(key), (lang, key))
                self.assertEqual(set(re.findall(r"\{\d\}", key)), set(re.findall(r"\{\d\}", table[key])), (lang, key))


if __name__ == "__main__":
    unittest.main()
