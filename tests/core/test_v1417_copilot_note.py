"""1.4.17: the vendored plugin_ai (9dfab9c) gives Copilot --deny-tool=read --disable-builtin-mcps and the
note "Shell, file reads and writes, web, memory and its GitHub MCP server denied."; that note (like every
fixed plugin_ai note) is a known sentence and translated in every language, so the Ask AI page never shows
it in English. The sentence comes from Maprisma Chords' catalogs (tools/gen_translations.py)."""
from __future__ import annotations

import unittest

import plugin_ai
from chords import i18n

COPILOT_NOTE = "Shell, file reads and writes, web, memory and its GitHub MCP server denied."
OLD_NOTE = "Shell, file writes, web and memory denied."


class CopilotNoteTest(unittest.TestCase):
    def tearDown(self):
        i18n.configure_language("en")

    def test_copilot_argv_and_note(self):
        facts = plugin_ai.HELPERS["copilot"]
        self.assertEqual(facts.note, COPILOT_NOTE)
        self.assertIn("--deny-tool=read", facts.argv)
        self.assertIn("--disable-builtin-mcps", facts.argv)

    def test_every_plugin_ai_note_is_known_and_translated(self):
        from ui.labels import HELPER_NOTES
        self.assertNotIn(OLD_NOTE, HELPER_NOTES)
        for facts in plugin_ai.HELPERS.values():
            if not facts.note:
                continue
            self.assertIn(facts.note, HELPER_NOTES)
            for lang in ("de", "fr", "es", "it", "pt", "nl", "pl"):
                self.assertIn(facts.note, i18n.catalog_for(lang), (lang, facts.note))

    def test_copilot_note_shown_translated(self):
        from ui.labels import helper_note
        i18n.configure_language("de")
        self.assertEqual(helper_note(COPILOT_NOTE), i18n.catalog_for("de")[COPILOT_NOTE])
        self.assertNotEqual(helper_note(COPILOT_NOTE), COPILOT_NOTE)


if __name__ == "__main__":
    unittest.main()
