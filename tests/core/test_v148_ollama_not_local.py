"""1.4.8: marketplace review #16363 (Medium): the window promised that a question to Ollama stays local,
but the chat request names the model only and was resent while Ollama answered 503.

- ``plugin_ai._ask_server`` sends exactly one request: a 503 (or any other failure) is an error, never a
  second or weaker request.
- ``ask_ai.is_first_tier_id`` / ``helper_states``: Ollama is its own last tier (kind "ollama", tokens
  "plan"). 1.4.10: no helper is "local" any more (no "local" key, no ``helper_runs_here``, no
  ``OLLAMA_NOTE``); the window names every send's destination instead (tests/core/test_v1410_destination.py).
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


# since 1.4.9 (plugin_ai 1ec3e68): an Ollama ask reads /api/tags once before its one /api/chat (a model it lists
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


class OllamaTierTest(unittest.TestCase):
    """1.4.8's tiers, as 1.4.10 keeps them: an order only, no "local" label for any helper."""

    def test_ids(self):
        for hid in ("ollama:qwen3", "ollama:", "ollama:gpt-oss:120b-cloud"):
            self.assertFalse(ask_ai.is_first_tier_id(hid), hid)
            self.assertTrue(ask_ai.is_ollama_id(hid), hid)
        for hid in ("llama:gemma", "lmstudio:mistral"):
            self.assertTrue(ask_ai.is_first_tier_id(hid), hid)
            self.assertFalse(ask_ai.is_ollama_id(hid), hid)

    def test_helper_states_label_ollama_like_an_agent(self):
        found = [plugin_ai.Helper("ollama:qwen3", "Ollama · qwen3", "local", "free", True, "Ollama at 127.0.0.1:11434."),
                 plugin_ai.Helper("ollama:", "Ollama", "local", "free", False, "Ollama is not running."),
                 plugin_ai.Helper("llama:gemma", "llama-server · gemma", "local", "free", True,
                                  "llama-server at 127.0.0.1:8080.", local=True)]
        with mock.patch.object(plugin_ai, "helpers", lambda **_kw: found), \
                mock.patch.object(ask_ai, "ollama_cloud_models", lambda: set()):
            states = {s["id"]: s for s in ask_ai.helper_states()}
        s = states["ollama:qwen3"]
        self.assertEqual((s["kind"], s["tokens"], "local" in s, s["ready"]), ("ollama", "plan", False, True))
        self.assertEqual(s["note"], "Ollama at 127.0.0.1:11434.")         # plugin_ai's note, as it is
        self.assertEqual((states["ollama:"]["kind"], "local" in states["ollama:"]), ("ollama", False))
        self.assertEqual((states["llama:gemma"]["kind"], "local" in states["llama:gemma"]), ("local", False))
        # Automatic: a ready llama-server comes before Ollama, and helper_states lists in that order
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


if __name__ == "__main__":
    unittest.main()
