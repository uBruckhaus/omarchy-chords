"""1.4.9: plugin_ai re-vendored from the shared library (1ec3e68, unchanged).

- A schema ask to a local server is one request with structured output at temperature 0 (Ollama
  ``format: <schema>``, llama-server / LM Studio ``response_format: json_schema``); a server that
  refuses the schema (HTTP 400) is an error, never a second request without it.
- An Ollama ask reads /api/tags once and does not ask a model it lists as a cloud one.
- ``pi:<provider>/<model>`` entries are gone (agents are never local): a stored ``pi:…`` choice is not
  ready, so Ask AI stops with ``HelperUnavailable`` and never switches to another helper.
- ``helper_for`` knows catalog ids only.

Runs without a display and without a model server."""
from __future__ import annotations

import unittest
from unittest import mock

import plugin_ai
from chords.ai import ask_ai
from chords.ai.ask_ai import HelperUnavailable
from chords.ai.prompts import ChordsAi

SCHEMA = {"title": "Song lookup", "type": "object", "properties": {"key": {"type": "string"}},
          "required": ["key"]}
TAGS = (200, {"models": [{"name": "qwen3"}, {"name": "gpt-oss:120b-cloud"}]})


def ask_server(kind, model, replies, schema=SCHEMA):
    calls = []

    def http(method, port, path, body=None, **_kw):
        calls.append((method, path, body))
        return replies.pop(0)
    with mock.patch.object(plugin_ai, "local_http", http), \
            mock.patch.object(plugin_ai, "_prepare_local", lambda *_a, **_kw: True), \
            mock.patch.object(plugin_ai, "_remember", lambda *_a: None):
        try:
            return plugin_ai._ask_server(kind, model, "Which key?", schema, 30, lambda: False, {}), calls
        except plugin_ai.AskError as error:
            return error, calls


class StructuredOutputTest(unittest.TestCase):
    def test_schema_ask_uses_structured_output_at_temperature_0(self):
        answer, calls = ask_server("ollama", "qwen3", [TAGS, (200, {"message": {"content": '{"key": "G"}'}})])
        self.assertEqual(answer[0], '{"key": "G"}')
        body = calls[-1][2]
        self.assertEqual((calls[-1][1], body["format"], body["options"]["temperature"]), ("/api/chat", SCHEMA, 0))
        for kind in ("llama", "lmstudio"):
            answer, calls = ask_server(kind, "gemma", [(200, {"choices": [{"message": {"content": "{}"}}]})])
            body = calls[-1][2]
            self.assertEqual(body["temperature"], 0, kind)
            self.assertEqual(body["response_format"]["type"], "json_schema", kind)
            self.assertEqual(body["response_format"]["json_schema"]["schema"], SCHEMA, kind)

    def test_a_refused_schema_is_an_error_never_a_second_request(self):
        for kind, replies in (("llama", [(400, {"error": {"message": "invalid json_schema"}})]),
                              ("ollama", [TAGS, (400, {"error": "format not supported"})])):
            answer, calls = ask_server(kind, "qwen3", replies + [(200, {"message": {"content": "G"}})])
            self.assertIsInstance(answer, plugin_ai.AskError, kind)
            self.assertEqual(len([c for c in calls if c[0] == "POST"]), 1, kind)


class OllamaCloudModelTest(unittest.TestCase):
    def test_a_listed_cloud_model_is_not_asked(self):
        for model in ("gpt-oss:120b-cloud", "missing"):
            answer, calls = ask_server("ollama", model, [TAGS])
            self.assertIsInstance(answer, plugin_ai.AskError, model)
            self.assertEqual([c[1] for c in calls], ["/api/tags"], model)


class StoredPiChoiceTest(unittest.TestCase):
    STATES = [{"id": "pi", "name": "pi", "kind": "agent", "tokens": "plan", "ready": True},
              {"id": "llama:gemma", "name": "Local LLM · gemma", "kind": "local", "tokens": "free", "ready": True}]

    def test_not_ready_and_never_replaced(self):
        self.assertIsNone(ask_ai.choose_helper("pi:ollama/qwen3", self.STATES))
        sent = []
        ai = ChordsAi(helper=lambda: "pi:ollama/qwen3", enabled=lambda: True, states_override=lambda: self.STATES,
                      ask_override=lambda *a: sent.append(a))
        with self.assertRaises(HelperUnavailable):
            ai.lookup_song("Wonderwall", "Oasis")
        self.assertEqual(sent, [])

    def test_helper_for_knows_catalog_ids_only(self):
        self.assertEqual(ask_ai.helper_for("pi").name, "pi")
        self.assertIsNone(ask_ai.helper_for("pi:ollama/qwen3"))
        self.assertIsNone(ask_ai.helper_for("llama:gemma"))
        self.assertFalse(hasattr(plugin_ai, "pi_models"))


if __name__ == "__main__":
    unittest.main()
