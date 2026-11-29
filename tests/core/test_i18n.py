"""Port of the interface-language test of window_additions_test.dart, plus the generator."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from chords import i18n

ROOT = Path(__file__).resolve().parents[2]


class I18nTest(unittest.TestCase):
    def tearDown(self):
        i18n.configure_language("en")

    def test_languages_tr_trf_configure_catalogs(self):
        self.assertEqual(list(i18n.LANGUAGES), ["en", "de", "fr", "es", "it", "pt", "nl", "pl"])
        i18n.configure_language("de")
        self.assertEqual(i18n.tr("Settings"), "Einstellungen")
        self.assertIn("2", i18n.trf("Capo {0}", [2]))
        self.assertIn("2", i18n.tr("Capo {0}", 2))
        i18n.configure_language("xx", {"LANG": "fr_FR.UTF-8"})
        self.assertEqual(i18n.language(), "fr")
        for code in [c for c in i18n.LANGUAGES if c != "en"]:
            self.assertTrue(i18n.catalog_for(code), code)

    def test_system_language_order_and_fallback(self):
        self.assertEqual(i18n.system_language({"LC_ALL": "", "LC_MESSAGES": "pl_PL", "LANG": "de_DE"}), "pl")
        self.assertEqual(i18n.system_language({"LANG": "C.UTF-8"}), "en")
        self.assertEqual(i18n.system_language({}), "en")
        self.assertEqual(i18n.set_language(None, {"LANG": "nl_NL.UTF-8"}), "nl")

    def test_english_and_unknown_texts_pass_through(self):
        i18n.configure_language("en")
        self.assertEqual(i18n.tr("Settings"), "Settings")
        self.assertEqual(i18n.tr("Capo {0}"), "Capo {0}")
        i18n.configure_language("de")
        self.assertEqual(i18n.tr("no such text {0}", "x"), "no such text x")
        self.assertEqual(i18n.tr("{0} and {1}", "a"), "a and {1}")
        self.assertEqual(i18n.tr("Hello {name}", name="Uwe"), "Hello Uwe")

    def test_plural_pattern(self):
        i18n.configure_language("de")
        self.assertEqual(i18n.trn("1 song · {0} on disk", "{0} songs · {1} on disk", 1, "3 MB"),
                         "1 Song · 3 MB auf der Festplatte")
        self.assertIn("4", i18n.trn("1 song · {0} on disk", "{0} songs · {1} on disk", 4, 4, "3 MB"))

    def test_plugin_names_are_translated_too(self):
        de = i18n.catalog_for("de")
        self.assertIn("Click to open Chords", de)
        self.assertNotIn("Maprisma", de["Made with Chords"])
        for code in i18n.LANGUAGES:
            data = json.loads((ROOT / "translations" / f"{code}.json").read_text(encoding="utf-8"))
            self.assertTrue(all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()))

    def test_every_placeholder_survives_translation(self):
        for code in [c for c in i18n.LANGUAGES if c != "en"]:
            for key, value in i18n.catalog_for(code).items():
                for n in range(4):
                    if "{%d}" % n in key:
                        self.assertIn("{%d}" % n, value, f"{code}: {key}")

    def test_generator_builds_from_dart_source(self):
        source = ('// Generated\nconst catalogs = <String, Map<String, String>>{\n'
                  '  "de": {"Open Maprisma Chords": "Maprisma Chords öffnen", "Cost \\$1": "Kosten \\$1"}\n};\n')
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "t.dart"
            src.write_text(source, encoding="utf-8")
            out = Path(tmp) / "out"
            subprocess.run([sys.executable, "-I", str(ROOT / "tools" / "gen_translations.py"),
                            "--source", str(src), "--out", str(out)], check=True, capture_output=True)
            de = json.loads((out / "de.json").read_text(encoding="utf-8"))
            self.assertEqual(de["Open Chords"], "Chords öffnen")
            self.assertEqual(de["Open Maprisma Chords"], "Maprisma Chords öffnen")
            self.assertEqual(de["Cost $1"], "Kosten $1")
            self.assertEqual(json.loads((out / "en.json").read_text(encoding="utf-8")), {})


if __name__ == "__main__":
    unittest.main()
