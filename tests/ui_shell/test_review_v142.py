"""1.4.2 review fixes: count-in clicks reach the engine (a kind the protocol accepts), long local-LLM
helper ids can be saved, the chromatic tuner ignores absurd frequencies, and the export-folder hint is
shell-quoted."""
from __future__ import annotations

import asyncio
import os
import unittest

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services


class _HitEngine(FakeEngine):
    def __init__(self):
        super().__init__()
        self.hits = []

    async def rhythm_preview_hit(self, *, kind, velocity, chord_freqs=None, kit=None):
        from chords.engine import rhythm_preview_hit_params
        rhythm_preview_hit_params(kind=kind, velocity=velocity, chord_freqs=chord_freqs, kit=kit)
        self.hits.append((kind, kit))


class ReviewV142Test(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def test_every_count_in_beat_is_a_valid_engine_kind(self):
        from ui.model import ChordsModel
        eng = _HitEngine()
        m = ChordsModel(make_services(eng))

        async def go():
            for beat in (1, 2, 3, 4):
                await m.preview_count_in_click(beat)
        asyncio.run(go())
        self.assertEqual(eng.hits, [("click_accent", "woodblock")] + [("click", "woodblock")] * 3)

    def test_long_local_llm_helper_id_is_saved(self):
        from ui.settings_store import SettingsStore
        st = SettingsStore(env=dict(os.environ))
        long_id = "lmstudio:" + "m" * 150            # plugin_ai allows ids up to 161 characters
        st.set("ai_helper", long_id)
        self.assertEqual(st.read()["ai_helper"], long_id)

    def test_failed_setting_save_still_notifies(self):
        from ui.model import ChordsModel
        services = make_services()
        m = ChordsModel(services)
        calls = []
        m.add_listener(lambda: calls.append(1))

        def boom(*_a):
            raise OSError("disk full")
        services.settings.set = boom
        m.set_setting("ai_helper", "codex")
        self.assertTrue(calls)

    def test_chromatic_rejects_absurd_frequencies(self):
        from chords.tuner import match_chromatic
        for hz in (1.7e308, 0.5, -1.0, float("nan"), float("inf")):
            self.assertIsNone(match_chromatic(hz=hz))
        self.assertIsNone(match_chromatic(hz=440.0, a4_hz=1e300))
        self.assertEqual(match_chromatic(hz=440.0).detected_midi, 69)

    def test_export_folder_hint_is_shell_quoted(self):
        from chords.files import open_export_folder
        folder = os.path.join(self.home.dir, "it's shared")
        os.mkdir(folder)
        os.chmod(folder, 0o777)
        with self.assertRaises(PermissionError) as cm:
            open_export_folder(folder)
        self.assertIn("chmod 700 '", str(cm.exception))
        self.assertIn("'\"'\"'", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
