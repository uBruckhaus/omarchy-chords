"""Regression tests for fix round 2, core + AI (Antigravity recheck r1: NH1, NM1, NM2, NM3, L1, L2,
L3, L6; docs/review/fixes-r2.md). Only temporary HOME / XDG folders."""

import dataclasses
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import plugin_ai
from chords import files
from chords.ai import ask_ai
from chords.ai.ask_ai import AskError, AskRunner
from chords.ai.prompts import ChordsAi
from chords.engine import EngineLoadResult, FakeEngine
from chords.library import LibraryError, SongLibrary, SongSource, SourceKind
from chords.settings import _BOOLS, SETTING_DEFAULTS, Settings, SettingsStore


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-fix-r2-")
        env = {"HOME": self.tmp, "XDG_STATE_HOME": os.path.join(self.tmp, "state"),
               "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"), "XDG_DATA_HOME": os.path.join(self.tmp, "data")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)


def _other_value(key, default):
    """A valid value for ``key`` that differs from its default."""
    for candidate in ({True: False, False: True}.get(default) if isinstance(default, bool) else None,
                      True if default is None else None):
        if candidate is not None and SettingsStore.valid(key, candidate):
            return candidate
    from chords.settings import _CHOICES, _INT_CHOICES
    if key in _CHOICES:
        return sorted(v for v in _CHOICES[key] if v != default)[0]
    if key in _INT_CHOICES:
        return sorted(v for v in _INT_CHOICES[key] if v != default)[0]
    if key == "max_import_minutes":
        return 45
    if key == "tuner_a4_hz":
        return 442
    if key == "ai_helper":
        return "codex"
    if key.startswith("library_filter_"):
        return "c-1a2b3c4d5e6f" if key.endswith("category") else "rock"
    if key == "library_collapsed_groups":
        return ["artist:the beatles", "style:"]
    raise AssertionError(f"no test value for {key}")


class SettingsR2Test(TempCase):
    def setUp(self):
        super().setUp()
        self.store = SettingsStore(self.path("config", "omarchy", "chords", "settings.json"))

    def raw(self):
        with open(self.store.file) as f:
            return json.load(f)

    def test_nh1_dataclass_fields_are_exactly_the_defaults(self):
        names = [f.name for f in dataclasses.fields(Settings)]
        self.assertEqual(names[:-1], list(SETTING_DEFAULTS))
        self.assertEqual(names[-1], "extra")
        self.assertEqual(Settings().to_json(), SETTING_DEFAULTS)
        self.assertEqual({k for k, v in SETTING_DEFAULTS.items() if isinstance(v, bool)}, set(_BOOLS))

    def test_nh1_every_default_key_round_trips_through_load_and_save(self):
        for key, default in SETTING_DEFAULTS.items():
            with self.subTest(key=key):
                value = _other_value(key, default)
                self.store.set(key, value)
                loaded = self.store.load()
                self.assertEqual(getattr(loaded, key), value)
                self.store.save(loaded)                                  # never erases it
                self.assertEqual(self.raw()[key], value)
                self.assertEqual(self.store.read()[key], value)
                self.store.save(loaded.copy_with(**{key: default}))
                self.assertEqual(self.raw()[key], default)

    def test_nh1_new_keys_survive_save_and_broken_values_never_crash_save(self):
        os.makedirs(os.path.dirname(self.store.file), mode=0o700)
        with open(self.store.file, "w") as f:
            json.dump({"launcher_entry": False, "practice_count_in": True}, f)
        self.store.save(self.store.load().copy_with(skin="zen"))
        raw = self.raw()
        self.assertEqual((raw["launcher_entry"], raw["practice_count_in"], raw["skin"]), (False, True, "zen"))
        with open(self.store.file, "w") as f:
            json.dump({"launcher_entry": "yes", "practice_count_in": 1, "chord_mode": "banjo",
                       "timeline_lane_order": "chords"}, f)
        self.store.save(self.store.load())                               # no ValueError
        raw = self.raw()
        self.assertEqual((raw["launcher_entry"], raw["practice_count_in"]), (None, False))
        self.assertNotIn("chord_mode", raw)
        self.assertNotIn("timeline_lane_order", raw)
        with self.assertRaises(ValueError):
            self.store.save(Settings(launcher_entry="yes"))

    def test_nm1_chord_mode_and_lane_order_are_checked_everywhere(self):
        os.makedirs(os.path.dirname(self.store.file), mode=0o700)
        with open(self.store.file, "w") as f:
            json.dump({"chord_mode": 7, "timeline_lane_order": [1, ""], "future": "kept"}, f)
        read = self.store.read()
        self.assertNotIn("chord_mode", read)
        self.assertNotIn("timeline_lane_order", read)
        self.assertEqual(read["future"], "kept")
        loaded = self.store.load()
        self.assertEqual(loaded.extra, {"future": "kept"})
        self.assertEqual(loaded.chord_mode, "guitar")
        for bad in ({"chord_mode": "banjo"}, {"timeline_lane_order": ["x"] * 25}, {"timeline_lane_order": "x"}):
            with self.assertRaises(ValueError):
                self.store.save(loaded.copy_with(extra=dict(loaded.extra, **bad)))
        self.store.set("chord_mode", "piano")
        self.store.set("timeline_lane_order", ["bass", "chords"])
        loaded = self.store.load()
        self.assertEqual((loaded.chord_mode, loaded.timeline_lane_order), ("piano", ["bass", "chords"]))
        extra = dict(loaded.extra)
        del extra["chord_mode"], extra["timeline_lane_order"]
        self.store.save(loaded.copy_with(extra=extra))                   # removing really removes
        raw = self.raw()
        self.assertNotIn("chord_mode", raw)
        self.assertNotIn("timeline_lane_order", raw)
        self.assertEqual(raw["future"], "kept")


def _fake_ask(log, gate=None):
    def ask(helper_id, prompt, *, schema=None, plugin, task, timeout, web=False, cancel=None, result_of=None):
        log.append(cancel)
        if gate is not None:
            gate.wait(5)
        if cancel is not None and cancel.is_set():
            raise plugin_ai.AskError("cancelled")
        answer = '{"answer":"ok"}'
        if result_of is not None:
            result_of(answer)
        return answer
    return ask


class AskRunnerR2Test(TempCase):
    def test_nm2_cancel_before_the_worker_reaches_run_is_not_lost(self):
        started = []
        runner = AskRunner(ask=_fake_ask(started))
        runner.cancel()                           # the user's Cancel, before the worker thread started
        with self.assertRaisesRegex(AskError, "cancelled"):
            runner.run("claude", "p", None, task="t")
        self.assertEqual(started, [])             # the helper was never started: no tokens spent
        self.assertFalse(runner.busy)
        self.assertEqual(runner.run("claude", "p", None, task="t"), '{"answer":"ok"}')   # used up: next one runs

    def test_nm2_a_stale_cancel_does_not_reach_a_later_ask(self):
        now = [100.0]
        runner = AskRunner(ask=_fake_ask([]), clock=lambda: now[0])
        runner.cancel()
        now[0] += ask_ai.CANCEL_GRACE + 0.5
        self.assertEqual(runner.run("claude", "p", None, task="t"), '{"answer":"ok"}')

    def test_nm2_each_ask_gets_its_own_event_and_a_running_cancel_stops_it(self):
        seen, gate = [], threading.Event()
        runner = AskRunner(ask=_fake_ask(seen, gate))
        errors = []

        def work():
            try:
                runner.run("claude", "p", None, task="t")
            except AskError as error:
                errors.append(str(error))

        t = threading.Thread(target=work)
        t.start()
        for _ in range(200):
            if seen:
                break
            time.sleep(0.01)
        runner.cancel()
        gate.set()
        t.join(5)
        self.assertEqual(errors, ["cancelled"])
        self.assertTrue(seen[0].is_set())
        gate.clear()
        gate.set()
        self.assertEqual(runner.run("claude", "p", None, task="t"), '{"answer":"ok"}')
        self.assertIsNot(seen[1], seen[0])
        self.assertFalse(seen[1].is_set())

    def test_nm2_cancel_while_chords_ai_probes_helpers_stops_the_ask(self):
        started = []
        runner = AskRunner(ask=_fake_ask(started))

        def states():
            runner.cancel()                       # Cancel clicked while the helpers are looked up
            return [{"id": "claude", "signed_in": True}]

        ai = ChordsAi(helper=lambda: "claude", enabled=lambda: True, runner=runner, states_override=states)
        with self.assertRaisesRegex(AskError, "cancelled"):
            ai.lookup_song(title="Song")
        self.assertEqual(started, [])
        self.assertFalse(runner.busy)

    def test_nm2_second_ask_while_one_runs_is_refused(self):
        gate = threading.Event()
        runner = AskRunner(ask=_fake_ask([], gate))
        t = threading.Thread(target=lambda: runner.run("claude", "p", None, task="t"))
        t.start()
        for _ in range(200):
            if runner.busy:
                break
            time.sleep(0.01)
        with self.assertRaisesRegex(AskError, "another Ask"):
            runner.run("claude", "p", None, task="t")
        gate.set()
        t.join(5)
        self.assertFalse(runner.busy)

    def test_nm3_text_helper_error_on_stdout_is_not_an_answer(self):
        bindir = self.path("bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "copilot"), "w") as f:
            f.write('#!/bin/sh\necho "Error: rate limit reached, try later"\nexit 1\n')
        os.chmod(os.path.join(bindir, "copilot"), stat.S_IRWXU)
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + "/usr/bin:/bin"}):
            with self.assertRaisesRegex(AskError, r"^exit 1: Error: rate limit"):
                AskRunner().run("copilot", "How do I play G?", None, task="coach")


class FilesR2Test(TempCase):
    def tearDown(self):
        self.assertFalse([k for k in files.FileLock._registry if k[0].startswith(os.path.realpath(self.tmp))])

    def test_l1_lock_through_a_symlinked_folder_is_the_same_lock(self):
        real = self.path("real")
        os.mkdir(real, 0o700)
        os.symlink(real, self.path("link"))
        done = []

        def nested():
            with files.FileLock(os.path.join(real, ".lock")):
                with files.FileLock(self.path("link", ".lock")):    # same file, other spelling
                    done.append(True)

        t = threading.Thread(target=nested, daemon=True)
        t.start()
        t.join(3)
        self.assertEqual(done, [True], "self-deadlock on flock through the symlinked folder")
        self.assertEqual(files.FileLock(self.path("link", ".lock")).key,
                         files.FileLock(os.path.join(real, ".lock")).key)

    def test_l1_registry_entries_go_with_their_last_user(self):
        before = len(files.FileLock._registry)
        for n in range(20):
            with files.FileLock(self.path("locks", f".l{n}")):
                with files.FileLock(self.path("locks", f".l{n}")):
                    self.assertEqual(len(files.FileLock._registry), before + 1)
        self.assertEqual(len(files.FileLock._registry), before)
        order = []
        lock_path = self.path("locks", ".shared")

        def other():
            with files.FileLock(lock_path):
                order.append("other")

        with files.FileLock(lock_path):
            t = threading.Thread(target=other)
            t.start()
            time.sleep(0.05)                         # other() waits on the same in-process lock
            order.append("first")
        t.join(3)
        self.assertEqual(order, ["first", "other"])
        self.assertEqual(len(files.FileLock._registry), before)

    def test_l2_bytes_paths_are_decoded_never_stringified(self):
        target = os.fsencode(self.path("out", "a.txt"))
        files.atomic_private_write_bytes(target, b"hi")
        self.assertEqual(sorted(os.listdir(self.path("out"))), ["a.txt"])
        self.assertEqual(files.read_regular_bytes(target), b"hi")
        self.assertEqual(files.read_regular_bytes(target, follow=True), b"hi")
        self.assertEqual(files.file_type(target), "file")
        files.write_new_private(os.fsencode(self.path("out", "b.txt")), b"b")
        self.assertTrue(files.copy_private_file(target, os.fsencode(self.path("out", "c.txt")), 10, follow=False))
        self.assertTrue(files.copy_private_file(target, os.fsencode(self.path("out", "d.txt")), 10))
        with files.FileLock(os.fsencode(self.path("out", ".lock"))) as held:
            self.assertEqual(held.path, os.path.join(os.path.realpath(self.path("out")), ".lock"))
        self.assertEqual(sorted(os.listdir(self.path("out"))), [".lock", "a.txt", "b.txt", "c.txt", "d.txt"])
        self.assertFalse([n for n in os.listdir(self.tmp) if n.startswith("b'")])
        with self.assertRaises(OSError):
            files.atomic_private_write_bytes(b"/tmp/x\x00y", b"")


class LibraryR2Test(TempCase):
    def setUp(self):
        super().setUp()
        self.library = SongLibrary(self.path("library"))

    def test_l3_undo_delete_goes_back_to_the_trash_when_the_entry_cannot_be_written(self):
        entry = self.library.add(title="Back", source=SongSource(SourceKind.paste))
        self.library.delete(entry.id)
        with mock.patch.object(SongLibrary, "_write_entry", side_effect=OSError(28, "No space left")):
            with self.assertRaises(OSError):
                self.library.undo_delete(entry.id)
        self.assertIsNone(self.library.get(entry.id))
        self.assertEqual([e.id for e in self.library.list_trash()], [entry.id])
        self.assertEqual(self.library.undo_delete(entry.id).id, entry.id)   # a later undo works

    def test_l3_attach_audio_file_refuses_overlong_names(self):
        entry = self.library.add(title="Long", source=SongSource(SourceKind.paste))
        name = "audio." + "x" * 60 + ".m4a"
        with open(os.path.join(self.library.entry_dir(entry.id), name), "wb") as f:
            f.write(b"x")
        with self.assertRaises(LibraryError) as caught:
            self.library.attach_audio_file(entry.id, name)
        self.assertEqual(caught.exception.code, "invalid_audio")
        self.assertLessEqual(len(str(caught.exception)), 140)

    def test_l3_reanalyse_never_registers_a_folder_named_like_audio(self):
        entry = self.library.add(title="Dir", source=SongSource(SourceKind.youtube,
                                                                 url="https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        folder = self.library.entry_dir(entry.id)
        fake_audio = os.path.join(folder, "audio.m4a")
        os.mkdir(fake_audio, 0o755)
        fake = FakeEngine(load_result=EngineLoadResult(title="Dir", duration=10.0, sample_rate=22050,
                                                       audio_path=fake_audio))
        updated = self.library.reanalyse(entry.id, fake, update_sheet=False)
        self.assertIsNone(updated.audio_file)
        self.assertEqual(stat.S_IMODE(os.lstat(fake_audio).st_mode), 0o755)   # never chmodded either

if __name__ == "__main__":
    unittest.main()
