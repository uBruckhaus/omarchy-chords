"""1.4.7: marketplace review #16363 (Medium): an Ollama model that runs in the cloud through Ollama's
daemon is never asked (1.4.10: a best-effort filter; no helper is presented as "on this PC" at all).

- ``ask_ai.ollama_model_not_cloud``: only a 200 /api/show answer for exactly this model with its details
  and no remote_* field, and a name without a "cloud" part, passes; everything else fails closed.
- ``ask_ai.helper_states``: cloud Ollama models (name or remote_* in /api/tags) are kind "cloud", not
  ready, with OLLAMA_CLOUD_NOTE; no state has a "local" key (1.4.10).
- ``AskRunner.run``: an ``ollama:<model>`` that does not pass raises OllamaCloudModel and the real ask is
  never called.

Runs without a display and without a model server."""
from __future__ import annotations

import unittest
from unittest import mock

import plugin_ai
from chords.ai import ask_ai
from chords.ai.ask_ai import AskRunner, OllamaCloudModel, HelperUnavailable

LOCAL_SHOW = {"modelfile": "FROM x", "details": {"format": "gguf", "family": "qwen3"},
              "model_info": {"general.architecture": "qwen3"}}
CLOUD_SHOW = {"details": {"format": "", "family": "gptoss"}, "remote_model": "gpt-oss:120b",
              "remote_host": "https://ollama.com:443"}


def http_answer(code, data, calls=None):
    def http(method, port, path, body=None, **_kw):
        if calls is not None:
            calls.append((method, port, path, body))
        return code, data
    return http


class OllamaModelIsLocalTest(unittest.TestCase):
    def test_a_local_model_is_local(self):
        calls = []
        self.assertTrue(ask_ai.ollama_model_not_cloud("qwen3:8b", http=http_answer(200, LOCAL_SHOW, calls)))
        self.assertEqual(calls, [("POST", 11434, "/api/show", {"model": "qwen3:8b"})])

    def test_cloud_names_are_never_asked_about(self):
        for name in ("gpt-oss:120b-cloud", "glm-4.6:cloud", "kimi-k2:1t-cloud", "deepseek-cloud",
                     "Qwen3-Coder:480B-CLOUD", "cloud"):
            calls = []
            self.assertFalse(ask_ai.ollama_model_not_cloud(name, http=http_answer(200, LOCAL_SHOW, calls)), name)
            self.assertEqual(calls, [], name)
        self.assertFalse(ask_ai.ollama_cloud_name("wordcloudy:7b"), "only a whole 'cloud' part counts")

    def test_remote_fields_or_odd_answers_are_not_local(self):
        for code, data in ((200, CLOUD_SHOW), (200, {**LOCAL_SHOW, "remote_host": "https://x"}),
                           (200, {**LOCAL_SHOW, "remote_model": "big"}),
                           (200, {**LOCAL_SHOW, "details": {"format": "gguf", "remote_host": "h"}}),
                           (200, {"modelfile": "FROM x"}), (200, None), (200, []), (404, {"error": "not found"}),
                           (500, LOCAL_SHOW), (302, LOCAL_SHOW)):
            self.assertFalse(ask_ai.ollama_model_not_cloud("mine", http=http_answer(code, data)), (code, data))
        self.assertTrue(ask_ai.ollama_model_not_cloud("mine", http=http_answer(200, {**LOCAL_SHOW, "remote_host": ""})))

    def test_errors_fail_closed(self):
        def broken(*_a, **_kw):
            raise plugin_ai.AskError("port 11434 is not your model server")
        self.assertFalse(ask_ai.ollama_model_not_cloud("qwen3", http=broken))

        def odd(*_a, **_kw):
            raise RecursionError
        self.assertFalse(ask_ai.ollama_model_not_cloud("qwen3", http=odd))
        self.assertFalse(ask_ai.ollama_model_not_cloud("", http=http_answer(200, LOCAL_SHOW)))
        self.assertFalse(ask_ai.ollama_model_not_cloud(None, http=http_answer(200, LOCAL_SHOW)))


class HelperStatesTest(unittest.TestCase):
    def states(self, tags):
        found = [plugin_ai.Helper("claude", "Claude Code", "agent", "plan", True, ""),
                 plugin_ai.Helper("ollama:qwen3", "Ollama · qwen3", "local", "free", True,
                                  "Local model (Ollama, 127.0.0.1:11434): no tokens, nothing leaves this PC."),
                 plugin_ai.Helper("ollama:gpt-oss:120b-cloud", "Ollama · gpt-oss:120b-cloud", "local", "free", True,
                                  "Local model (Ollama, 127.0.0.1:11434): no tokens, nothing leaves this PC."),
                 plugin_ai.Helper("ollama:mybig", "Ollama · mybig", "local", "free", True,
                                  "Local model (Ollama, 127.0.0.1:11434): no tokens, nothing leaves this PC."),
                 plugin_ai.Helper("llama:gemma", "llama.cpp · gemma", "local", "free", True, "")]
        with mock.patch.object(plugin_ai, "helpers", lambda **_kw: found), \
                mock.patch.object(plugin_ai, "local_http", tags):
            return {s["id"]: s for s in ask_ai.helper_states()}

    def test_cloud_models_are_listed_not_ready_and_never_local(self):
        states = self.states(http_answer(200, {"models": [
            {"name": "qwen3", "model": "qwen3"},
            {"name": "gpt-oss:120b-cloud", "remote_model": "gpt-oss:120b", "remote_host": "https://ollama.com:443"},
            {"name": "mybig", "remote_host": "https://ollama.com:443"}]}))
        for hid in ("ollama:gpt-oss:120b-cloud", "ollama:mybig"):
            s = states[hid]
            self.assertEqual((s["kind"], s["tokens"], s["ready"], s["signed_in"], "local" in s),
                             ("cloud", "plan", False, False, False), hid)
            self.assertEqual(s["note"], ask_ai.OLLAMA_CLOUD_NOTE)
            self.assertNotIn("this PC", s["note"])
        # a non-cloud Ollama model is ready; 1.4.10: no state says "local", llama-server's neither
        self.assertEqual(("local" in states["ollama:qwen3"], states["ollama:qwen3"]["ready"]), (False, True))
        self.assertEqual(("local" in states["llama:gemma"], states["llama:gemma"]["ready"]), (False, True))
        self.assertIsNone(ask_ai.choose_helper("ollama:mybig", list(states.values())))

    def test_remote_fields_in_details_count(self):
        states = self.states(http_answer(200, {"models": [
            {"name": "qwen3"}, {"name": "mybig", "details": {"remote_host": "https://ollama.com:443"}}]}))
        self.assertEqual((states["ollama:mybig"]["kind"], states["ollama:mybig"]["ready"]), ("cloud", False))
        self.assertTrue(states["ollama:qwen3"]["ready"])

    def test_no_model_list_fails_closed(self):
        def down(*_a, **_kw):
            raise plugin_ai.AskError("not running")
        for tags in (down, http_answer(500, {"models": []}), http_answer(200, None), http_answer(200, {}),
                     http_answer(200, {"models": "x"}), http_answer(200, [])):
            states = self.states(tags)
            self.assertEqual(states["ollama:gpt-oss:120b-cloud"]["kind"], "cloud")
            for hid in ("ollama:mybig", "ollama:qwen3"):
                s = states[hid]
                self.assertEqual((s["kind"], s["tokens"], s["ready"], s["signed_in"], "local" in s),
                                 ("unchecked", "plan", False, False, False), hid)
                self.assertEqual(s["note"], ask_ai.OLLAMA_UNCHECKED_NOTE)
            self.assertTrue(states["llama:gemma"]["ready"], "other servers are not affected")
            self.assertIsNone(ask_ai.ollama_cloud_models(http=tags))
        self.assertEqual(ask_ai.ollama_cloud_models(http=http_answer(200, {"models": []})), set())


class RunnerRefusesTest(unittest.TestCase):
    def test_not_local_is_never_sent(self):
        sent = []
        runner = AskRunner(ask=lambda *a, **k: sent.append(a) or "x", ollama_check=lambda model, **_kw: False)
        with self.assertRaises(OllamaCloudModel) as caught:
            runner.run("ollama:mybig", "How do I play G?", None, task="coach")
        self.assertIsInstance(caught.exception, HelperUnavailable)
        self.assertEqual(caught.exception.unavailable_helper, "Ollama · mybig")
        self.assertEqual(sent, [])
        self.assertFalse(runner.busy)

    def test_the_real_check_runs_by_default(self):
        sent = []
        runner = AskRunner(ask=lambda *a, **k: sent.append(a) or "x")
        with mock.patch.object(plugin_ai, "local_http", http_answer(200, CLOUD_SHOW)):
            with self.assertRaises(OllamaCloudModel):
                runner.run("ollama:mybig", "p", None, task="t")
        with mock.patch.object(plugin_ai, "local_http", http_answer(200, LOCAL_SHOW)):
            self.assertEqual(runner.run("ollama:qwen3", "p", None, task="t"), "x")
        self.assertEqual(len(sent), 1)

    def test_other_helpers_are_not_checked(self):
        checked = []
        runner = AskRunner(ask=lambda *a, **k: "x", ollama_check=lambda m, **_kw: checked.append(m) or False)
        for hid in ("claude", "llama:gemma", "lmstudio:mistral"):
            self.assertEqual(runner.run(hid, "p", None, task="t"), "x")
        self.assertEqual(checked, [])

    def test_the_error_text_is_the_translated_not_available(self):
        from ui.labels import error_text
        self.assertEqual(error_text(OllamaCloudModel("Ollama · mybig")),
                         "Ollama · mybig is not available. Start it or choose another helper in Settings › AI.")


class NoteTranslatedTest(unittest.TestCase):
    def test_note_in_every_language(self):
        from chords import i18n
        from ui.labels import HELPER_NOTES
        for note in (ask_ai.OLLAMA_CLOUD_NOTE, ask_ai.OLLAMA_UNCHECKED_NOTE):
            self.assertIn(note, HELPER_NOTES)
            for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
                self.assertIn(note, i18n.catalog_for(lang), (lang, note))


if __name__ == "__main__":
    unittest.main()
