"""1.4.8: marketplace review #16363 (Medium): the window promised that a question to Ollama stays local,
but the chat request names the model only and was resent while Ollama answered 503.

- ``plugin_ai._ask_server`` sends exactly one request: a 503 (or any other failure) is an error, never a
  second or weaker request.
- ``ask_ai.is_local_helper_id`` / ``helper_states``: Ollama is never local (kind "agent", tokens "plan",
  ``OLLAMA_NOTE`` instead of plugin_ai's "nothing leaves this PC"); llama.cpp and LM Studio still are.
- ``ui.labels.helper_runs_here``: decided by the helper id, so no state dict can label Ollama local.
- ``AskRunner.run`` passes an Ask on to ``plugin_ai.ask`` once and raises its failure as it is.
- Round 1 of the pre-publish review: Ollama has its own tier ("ollama"), Automatic orders agents, then
  llama.cpp / LM Studio, then Ollama (``automatic_order`` / ``automatic_helper``, used by
  ``helper_states``, ``choose_helper`` and ``ChordsAi``), and a direct Ollama question never starts
  ollama.service (``_prepare_local(start=False)``).

Runs without a display and without a model server."""
from __future__ import annotations

import unittest
from unittest import mock

import plugin_ai
from chords.ai import ask_ai
from chords.ai.ask_ai import AskError, AskRunner


# 1.4.9 (plugin_ai 1ec3e68): an Ollama ask reads /api/tags once before its one /api/chat (a model it lists
# as a cloud one is not asked), so the fake queue answers that first.
TAGS = (200, {"models": [{"name": "qwen3"}]})


class OneRequestTest(unittest.TestCase):
    def send(self, kind, replies):
        calls = []
        replies = ([TAGS] if kind == "ollama" else []) + list(replies)

        def http(method, port, path, body=None, **_kw):
            calls.append((method, port, path, body))
            return replies.pop(0)
        with mock.patch.object(plugin_ai, "local_http", http), \
                mock.patch.object(plugin_ai, "_prepare_local", lambda *_a, **_kw: True), \
                mock.patch.object(plugin_ai, "_remember", lambda *_a: None):
            try:
                return plugin_ai._ask_server(kind, "qwen3", "Which key?", None, 30, lambda: False, {}), calls
            except plugin_ai.AskError as error:
                return error, calls

    def test_503_is_an_error_and_never_resent(self):
        for kind in ("ollama", "llama", "lmstudio"):
            answer, calls = self.send(kind, [(503, {"error": "loading model"}),
                                             (200, {"message": {"content": "G"}})])
            self.assertIsInstance(answer, plugin_ai.AskError, kind)
            self.assertIn("still loading", str(answer))
            self.assertEqual([c for c in calls if c[0] == "POST"], calls[-1:], kind)   # one chat request
            self.assertEqual(len(calls), 2 if kind == "ollama" else 1, kind)

    def test_other_failures_are_not_resent(self):
        for code in (400, 404, 500, 502):
            answer, calls = self.send("ollama", [(code, {"error": "x"}), (200, {"message": {"content": "G"}})])
            self.assertIsInstance(answer, plugin_ai.AskError, code)
            self.assertEqual([c[2] for c in calls], ["/api/tags", "/api/chat"], code)

    def test_a_good_answer_is_one_request(self):
        answer, calls = self.send("ollama", [(200, {"message": {"content": "G major"}})])
        self.assertEqual(answer[0], "G major")
        self.assertEqual([c[2] for c in calls], ["/api/tags", "/api/chat"])

    def test_a_direct_ollama_question_never_starts_ollama(self):
        started = []
        with mock.patch.object(plugin_ai, "port_is_trusted", lambda *_a, **_kw: None), \
                mock.patch.object(plugin_ai, "_start_server", lambda kind, *_a: started.append(kind)), \
                mock.patch.object(plugin_ai, "local_http", lambda *_a, **_kw: self.fail("sent")):
            with self.assertRaises(plugin_ai.AskError) as caught:
                plugin_ai._ask_server("ollama", "qwen3", "Which key?", None, 30, lambda: False, {})
            self.assertEqual(str(caught.exception), "Ollama is not running")
            self.assertEqual(started, [])
            # llama-server is still started through its user unit (and the ask goes on from there)
            with mock.patch.object(plugin_ai, "_loaded", lambda *_a: False):
                try:
                    plugin_ai._prepare_local(plugin_ai.LocalModel("llama", "g", "127.0.0.1", 8080), {}, lambda: False)
                except plugin_ai.AskError:
                    pass
            self.assertEqual(started, ["llama"])

    def test_runner_never_asks_twice(self):
        asked = []

        def failing(helper_id, prompt, **_kw):
            asked.append(helper_id)
            raise plugin_ai.AskError("Ollama is still loading the model: ask again in a moment")
        runner = AskRunner(ask=failing, ollama_check=lambda model, **_kw: True)
        with self.assertRaises(AskError):
            runner.run("ollama:qwen3", "Which key?", None, task="coach")
        self.assertEqual(asked, ["ollama:qwen3"])


class OllamaIsNotLocalTest(unittest.TestCase):
    def test_ids(self):
        for hid in ("ollama:qwen3", "ollama:", "ollama:gpt-oss:120b-cloud"):
            self.assertFalse(ask_ai.is_local_helper_id(hid), hid)
            self.assertTrue(ask_ai.is_ollama_id(hid), hid)
        for hid in ("llama:gemma", "lmstudio:mistral"):
            self.assertTrue(ask_ai.is_local_helper_id(hid), hid)
            self.assertFalse(ask_ai.is_ollama_id(hid), hid)

    def test_helper_states_label_ollama_like_an_agent(self):
        where = "Local model (Ollama, 127.0.0.1:11434): no tokens, nothing leaves this PC."
        found = [plugin_ai.Helper("ollama:qwen3", "Ollama · qwen3", "local", "free", True, where),
                 plugin_ai.Helper("ollama:", "Ollama", "local", "free", False, "Ollama is not running."),
                 plugin_ai.Helper("llama:gemma", "llama.cpp · gemma", "local", "free", True,
                                  "Local model (llama-server, 127.0.0.1:8080): no tokens, nothing leaves this PC.")]
        with mock.patch.object(plugin_ai, "helpers", lambda **_kw: found), \
                mock.patch.object(ask_ai, "ollama_cloud_models", lambda: set()):
            states = {s["id"]: s for s in ask_ai.helper_states()}
        s = states["ollama:qwen3"]
        self.assertEqual((s["kind"], s["tokens"], s["local"], s["ready"]), ("ollama", "plan", False, True))
        self.assertEqual(s["note"], ask_ai.OLLAMA_NOTE)
        self.assertNotIn("this PC", s["note"])
        self.assertEqual((states["ollama:"]["kind"], states["ollama:"]["local"]), ("ollama", False))
        self.assertEqual((states["llama:gemma"]["kind"], states["llama:gemma"]["local"]), ("local", True))
        # Automatic: a ready local server comes before Ollama, and helper_states lists in that order
        self.assertEqual(ask_ai.choose_helper("", list(states.values())), "llama:gemma")
        self.assertEqual(list(states), ["llama:gemma", "ollama:qwen3", "ollama:"])

    def test_automatic_order(self):
        def st(hid, ready=True):
            return {"id": hid, "ready": ready, "signed_in": ready}
        states = [st("ollama:q"), st("llama:g"), st("claude"), st("lmstudio:m")]
        self.assertEqual([s["id"] for s in ask_ai.automatic_order(states)],
                         ["claude", "llama:g", "lmstudio:m", "ollama:q"])
        self.assertEqual(ask_ai.automatic_helper(states)["id"], "claude")
        self.assertEqual(ask_ai.automatic_helper([st("ollama:q"), st("lmstudio:m")])["id"], "lmstudio:m")
        self.assertEqual(ask_ai.automatic_helper([st("ollama:q"), st("llama:g", False)])["id"], "ollama:q")
        self.assertIsNone(ask_ai.automatic_helper([st("llama:g", False)]))
        # a dict that calls Ollama "local" is still the last tier
        self.assertEqual(ask_ai.automatic_helper([{"id": "ollama:q", "kind": "local", "ready": True},
                                                  st("llama:g")])["id"], "llama:g")

    def test_window_never_labels_ollama_local(self):
        from ui.labels import helper_is_ollama, helper_runs_here
        claims_local = {"id": "ollama:qwen3", "name": "Ollama · qwen3", "kind": "local", "tokens": "free",
                        "local": True}
        self.assertFalse(helper_runs_here(claims_local))
        self.assertTrue(helper_is_ollama(claims_local))
        self.assertTrue(helper_runs_here({"id": "llama:gemma", "kind": "local", "tokens": "free"}))
        self.assertTrue(helper_runs_here({"id": "lmstudio:m", "kind": "local", "tokens": "free"}))
        self.assertFalse(helper_runs_here({"id": "pi:ollama/q", "kind": "local", "tokens": "free"}))
        self.assertFalse(helper_runs_here({"id": "llama:gemma", "kind": "agent", "tokens": "plan"}))
        self.assertFalse(helper_runs_here(None))

    def test_new_strings_are_translated(self):
        import json
        import os
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        strings = (ask_ai.OLLAMA_NOTE, "Every question goes to {0}",
                   "Ollama can forward a question to a cloud model, so Chords does not promise that it stays on "
                   "this PC. For questions that never leave this computer, choose llama.cpp or LM Studio in "
                   "Settings › AI.",
                   "Every question goes to this agent and counts against its plan limits or API tokens. A local "
                   "LLM (llama.cpp, LM Studio) answers for free: choose it in Settings › AI.",
                   "Ask AI sends the title to {0}, which may forward it to a cloud model. Enter only searches "
                   "your library.")
        for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
            with open(os.path.join(root, "translations", f"{lang}.json"), encoding="utf-8") as handle:
                table = json.load(handle)
            for text in strings:
                self.assertTrue(table.get(text), (lang, text))
        from ui.labels import HELPER_NOTES
        self.assertIn(ask_ai.OLLAMA_NOTE, HELPER_NOTES)


if __name__ == "__main__":
    unittest.main()
