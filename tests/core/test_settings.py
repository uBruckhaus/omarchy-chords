"""Settings store (port of settings_store.dart): defaults, validation, round trip, broken files,
private 0600/0700 files. Only temporary HOME / XDG dirs."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from chords.settings import SETTING_DEFAULTS, Settings, SettingsStore, default_file


def _load(path):
    with open(path) as f:
        return json.load(f)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="chords-settings-test-")
        self.env = {"HOME": self.tmp.name, "XDG_CONFIG_HOME": os.path.join(self.tmp.name, "config")}
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.store = SettingsStore(env=self.env)

    def test_path_follows_xdg_and_home(self):
        self.assertEqual(self.store.file, os.path.join(self.tmp.name, "config", "omarchy", "chords", "settings.json"))
        self.assertEqual(default_file({"HOME": "/h", "XDG_CONFIG_HOME": "relative"}),
                         "/h/.config/omarchy/chords/settings.json")

    def test_defaults_when_missing(self):
        s = self.store.read()
        for key, value in SETTING_DEFAULTS.items():
            self.assertEqual(s[key], value)
        self.assertFalse(s["ai_enabled"])
        loaded = self.store.load()
        self.assertEqual(loaded, Settings())
        self.assertFalse(loaded.ai_enabled)
        self.assertEqual(loaded.chord_mode, "guitar")
        self.assertIsNone(loaded.window_size)

    def test_set_round_trip_and_private_files(self):
        self.store.set("language", "de")
        self.store.set("window_size", [1200, 800])
        self.store.set("timeline_lane_order", ["chords", "bass"])
        s = self.store.read()
        self.assertEqual((s["language"], s["window_size"], s["timeline_lane_order"]),
                         ("de", [1200, 800], ["chords", "bass"]))
        self.assertEqual(stat.S_IMODE(os.stat(self.store.file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.store.file)).st_mode), 0o700)
        with self.assertRaises(ValueError):
            self.store.set("skin", "neon")
        with self.assertRaises(ValueError):
            self.store.set("default_speed", True)
        self.assertEqual(self.store.read()["skin"], "native")
        # no temp files left; the (empty, never truncated) lock file is the only other file
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.store.file))), [".settings.json.lock", "settings.json"])
        lock = os.path.join(os.path.dirname(self.store.file), ".settings.json.lock")
        self.assertEqual(stat.S_IMODE(os.lstat(lock).st_mode), 0o600)

    def test_dataclass_save_keeps_unknown_keys(self):
        self.store.set("chord_mode", "piano")
        with open(self.store.file) as f:
            data = json.load(f)
        data["future_key"] = {"x": 1}
        with open(self.store.file, "w") as f:
            json.dump(data, f)
        s = self.store.load()
        self.assertEqual(s.chord_mode, "piano")
        self.store.save(s.copy_with(ai_enabled=True, ai_helper="codex", appearance="dark"))
        raw = _load(self.store.file)
        self.assertEqual((raw["ai_enabled"], raw["ai_helper"], raw["appearance"]), (True, "codex", "dark"))
        self.assertEqual(raw["future_key"], {"x": 1})
        self.assertEqual(raw["chord_mode"], "piano")
        self.assertEqual(Settings.from_json(raw).to_json()["future_key"], {"x": 1})

    def test_launcher_entry_is_asked_once_three_states(self):
        """None = not asked yet (the default), True = agreed, False = declined: all three are valid
        and round-trip through set/read and load/save; anything else falls back to None."""
        self.assertIsNone(SETTING_DEFAULTS["launcher_entry"])
        self.assertIsNone(self.store.read()["launcher_entry"])
        self.assertIsNone(self.store.load().launcher_entry)
        for value in (True, False, None):
            with self.subTest(value=value):
                self.assertTrue(SettingsStore.valid("launcher_entry", value))
                self.store.set("launcher_entry", value)
                self.assertIs(self.store.read()["launcher_entry"], value)
                self.assertIs(_load(self.store.file)["launcher_entry"], value)
                loaded = self.store.load()
                self.assertIs(loaded.launcher_entry, value)
                self.store.save(loaded)
                self.assertIs(_load(self.store.file)["launcher_entry"], value)
                self.store.save(loaded.copy_with(launcher_entry=value))
                self.assertIs(self.store.load().launcher_entry, value)
        for bad in ("yes", 1, 0, [], {}):
            with self.subTest(bad=bad):
                self.assertFalse(SettingsStore.valid("launcher_entry", bad))
                with self.assertRaises(ValueError):
                    self.store.set("launcher_entry", bad)
        with open(self.store.file, "w") as f:
            json.dump({"launcher_entry": "yes"}, f)
        self.assertIsNone(self.store.read()["launcher_entry"])
        self.assertIsNone(self.store.load().launcher_entry)

    def test_broken_values_fall_back(self):
        os.makedirs(os.path.dirname(self.store.file), mode=0o700)
        with open(self.store.file, "w") as f:
            json.dump({"language": "xx", "default_speed": 60, "timeline_seconds": 8, "keep_audio": "yes",
                       "window_size": [0, 10], "window_position": [1, 2], "max_import_minutes": 999,
                       "note_names": "german", "ai_enabled": 1}, f)
        s = self.store.read()
        self.assertEqual(s["language"], "auto")
        self.assertEqual(s["default_speed"], 100)
        self.assertEqual(s["timeline_seconds"], 8)
        self.assertTrue(s["keep_audio"])
        self.assertNotIn("window_size", s)
        self.assertEqual(s["window_position"], [1, 2])
        self.assertEqual(s["max_import_minutes"], 30)
        self.assertEqual(s["note_names"], "german")
        self.assertFalse(s["ai_enabled"])
        typed = self.store.load()
        self.assertEqual(typed.window_position, (1, 2))
        self.assertIsNone(typed.window_size)

    def test_broken_or_unsafe_files_read_as_defaults(self):
        os.makedirs(os.path.dirname(self.store.file), mode=0o700)
        with open(self.store.file, "w") as f:
            f.write("{not json")
        self.assertEqual(self.store.read()["skin"], "native")
        with open(self.store.file, "w") as f:
            f.write("[1, 2]")
        self.assertEqual(self.store.read()["skin"], "native")
        with open(self.store.file, "w") as f:
            f.write(json.dumps({"skin": "zen", "pad": "x" * (300 * 1024)}))
        self.assertEqual(self.store.read()["skin"], "native")  # oversized: not read
        os.unlink(self.store.file)
        target = os.path.join(self.tmp.name, "elsewhere.json")
        with open(target, "w") as f:
            json.dump({"skin": "zen"}, f)
        os.symlink(target, self.store.file)
        self.assertEqual(self.store.read()["skin"], "native")  # never through a symlink
        self.store.set("skin", "cozy")  # replaces the link, leaves its target alone
        self.assertFalse(os.path.islink(self.store.file))
        self.assertEqual(_load(target)["skin"], "zen")


if __name__ == "__main__":
    unittest.main()
