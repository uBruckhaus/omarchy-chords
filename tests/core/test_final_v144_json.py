"""1.4.4 Lows: too deeply nested JSON in the song library's own files (entry.json, analysis.json,
practice.json, categories.json) or in an engine output line is malformed input (skipped / ValueError),
never a RecursionError that escapes the caller's handler."""
from __future__ import annotations

import os
import tempfile
import unittest

from chords.engine import EngineProtocol
from chords.formats import ChordPro
from chords.library import PracticeState, SongLibrary, SongSource, SourceKind, _loads, parse_categories_json

N = 200_000   # 1 MB of '{"a":', under the 2 MiB meta cap; deep enough for a RecursionError
DEEP_OBJECT = '{"a":' * N + "1" + "}" * N
DEEP_LIST = "[" * N + "]" * N


class LibraryDeepJsonTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.library = SongLibrary(self._tmp.name)

    def test_loads_turns_recursion_into_value_error(self):
        for raw in (DEEP_OBJECT, DEEP_LIST):
            with self.assertRaises(ValueError):
                _loads(raw)
        with self.assertRaises(ValueError):
            _loads('{"x": NaN}')
        self.assertEqual(_loads('{"x": 1}'), {"x": 1})

    def test_deep_categories_file_is_value_error(self):
        with self.assertRaises(ValueError):
            parse_categories_json(DEEP_OBJECT)

    def test_deep_entry_practice_and_analysis_files_are_skipped(self):
        entry = self.library.add(title="Deep", source=SongSource(SourceKind.paste), song=ChordPro.parse("[G]x"))
        folder = self.library.entry_dir(entry.id)
        for name in ("practice.json", "analysis.json"):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
                fh.write(DEEP_OBJECT)
        self.assertEqual(self.library.read_practice(entry.id), PracticeState())
        self.assertIsNone(self.library.read_analysis(entry.id))
        with open(os.path.join(folder, "entry.json"), "w", encoding="utf-8") as fh:
            fh.write(DEEP_LIST)
        # the broken entry is left out of the list instead of crashing it
        self.assertNotIn(entry.id, [e.id for e in SongLibrary(self._tmp.name).list()])


class EngineDeepLineTest(unittest.TestCase):
    def test_deep_output_line_is_skipped(self):
        self.assertIsNone(EngineProtocol.parse_line(DEEP_OBJECT))
        self.assertIsNone(EngineProtocol.parse_line(DEEP_LIST))
        self.assertIsNone(EngineProtocol.parse_line("not json"))


if __name__ == "__main__":
    unittest.main()
