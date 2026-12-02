"""1.4.4: the translation catalogs are what tools/gen_translations.py makes (``--check`` passes), and
the new texts (export refused while two are written, the Your data text naming the YouTube search)
are translated in every language."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import gen_translations  # noqa: E402

BUSY = "Another export is still being written; try again in a moment."


class CatalogsTest(unittest.TestCase):
    @unittest.skipUnless(gen_translations.DEFAULT_SOURCE.is_file(), "Maprisma Chords' catalogs are not here")
    def test_check_passes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gen_translations.main(["--check"])
        self.assertEqual((code, out.getvalue().strip()), (0, "current"))

    def test_new_texts_are_translated(self):
        text = (ROOT / "ui" / "settings_page.py").read_text(encoding="utf-8")
        self.assertIn("the song’s title and artist are searched on YouTube", text)
        data_key = next(k for k in json.loads((ROOT / "translations" / "de.json").read_text(encoding="utf-8"))
                        if k.startswith("Songs: ~/.local/share/omarchy-chords/library (only you can read it); rhythm"))
        self.assertIn("searched on YouTube", data_key)
        for code in gen_translations.LANGUAGES:
            if code == "en":
                continue
            catalog = json.loads((ROOT / "translations" / f"{code}.json").read_text(encoding="utf-8"))
            for key in (BUSY, data_key):
                self.assertIn(key, catalog, code)
                self.assertNotEqual(catalog[key], key, code)
                self.assertIn("YouTube", catalog[data_key], code)


if __name__ == "__main__":
    unittest.main()
