"""1.4.3 Lows (agy round 1): deeply nested JSON from a rhythm file/download or an agent reply is
malformed input (ValueError / None), never a RecursionError that escapes the caller's handler."""
from __future__ import annotations

import unittest
from unittest import mock

from chords import rhythm
from chords.ai.prompts import first_json_object

DEEP = 200_000   # 400 KB, under the 512 KiB import cap; deep enough for a RecursionError


class DeepJsonTest(unittest.TestCase):
    def test_rhythm_import_deep_list_is_value_error(self):
        with self.assertRaises(ValueError):
            rhythm.parse_rhythm_import_json("[" * DEEP + "]" * DEEP)

    def test_rhythm_import_deep_object_is_value_error(self):
        n = 90_000   # 450 KB
        raw = '{"a":' * n + "1" + "}" * n
        with self.assertRaises(ValueError):
            rhythm.parse_rhythm_import_json(raw)

    def test_rhythm_loads_still_rejects_constants(self):
        with self.assertRaises(ValueError):
            rhythm._loads('{"bpm": NaN}')

    def test_agent_reply_deep_object_is_none(self):
        # within the 32 KiB answer cap the C parser rarely hits its limit on the main thread, but a
        # worker thread's smaller stack can: the RecursionError must become "no JSON object"
        answer = "Here you go: " + '{"a":' * 5000 + "1" + "}" * 5000
        with mock.patch("chords.ai.prompts._json_loads", side_effect=RecursionError("deep")):
            self.assertIsNone(first_json_object(answer))

    def test_agent_reply_plain_object_still_parses(self):
        self.assertEqual(first_json_object('text {"key": "C"} more'), {"key": "C"})


if __name__ == "__main__":
    unittest.main()
