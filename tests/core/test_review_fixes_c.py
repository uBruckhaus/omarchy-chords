"""Regression tests for the deep-review fixes of group C (docs/review/fixes-C.md)."""

import io
import json
import math
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest

from chords import files, i18n
from chords.cli import run_cli
from chords.engine import (EngineProgressStage, FakeEngine, EngineLoadResult, ProgressEvent, ProgressWatchdog,
                           idle_timeout_for, loop_params, request_timeout)
from chords.formats import ChordPro
from chords.library import (LibraryError, SongLibrary, SongSource, SourceKind, audio_copy_limit_bytes,
                            find_youtube_url, valid_audio_file_name)
from chords.paths import ChordsPaths
from chords.settings import SettingsStore
from chords.song import Song


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-fixc-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, name, data: bytes):
        p = self.path(name)
        with open(p, "wb") as f:
            f.write(data)
        return p


class FilesFixTest(TempDirCase):
    def link_to_dir(self, mode=0o700):
        real = self.path("real")
        os.mkdir(real, mode)
        os.chmod(real, mode)
        link = self.path("link")
        os.symlink(real, link)
        return real, link

    def test_h4_trailing_slash_does_not_hide_a_symlink(self):
        real, link = self.link_to_dir()
        for p in (link, link + "/", link + "//"):
            self.assertEqual(files.file_type(p), "link", p)
            with self.assertRaises(PermissionError):
                files.require_private_folder(p)
            with self.assertRaises(FileExistsError):
                files.make_private_folder(p)
            self.assertFalse(files.chmod_path(p, 0o755))
        self.assertEqual(stat.S_IMODE(os.lstat(real).st_mode), 0o700)
        self.assertEqual(files.file_type("/"), "directory")
        self.assertEqual(files.file_type(real + "/"), "directory")
        target = self.write("t.txt", b"x")
        os.symlink(target, self.path("flink"))
        self.assertFalse(files.own_regular_file(self.path("flink") + "/"))
        self.assertIsNone(files.read_regular_bytes(self.path("flink") + "/"))

    def test_h4_library_root_through_symlink_with_slash_is_refused(self):
        _, link = self.link_to_dir()
        library = SongLibrary(link + "/")
        with self.assertRaises(FileExistsError):
            library.add(title="x", source=SongSource(SourceKind.paste))

    def test_l3_nul_bytes_are_rejected_not_crashing(self):
        bad = self.path("a\x00b")
        self.assertEqual(files.file_type(bad), "notFound")
        self.assertFalse(files.chmod_path(bad, 0o600))
        self.assertFalse(files.own_regular_file(bad))
        self.assertIsNone(files.read_regular_bytes(bad))
        self.assertEqual(files.read_regular_no_follow(bad), "")
        with self.assertRaises(PermissionError):
            files.require_private_folder(bad)
        for call in (lambda: files.make_private_folder(bad), lambda: files.atomic_private_write(bad, "x"),
                     lambda: files.write_new_private(bad, b"x")):
            with self.assertRaises(OSError):
                call()
        self.assertFalse(files.copy_private_file(bad, self.path("out"), 10))

    def test_m9_temp_names_are_unique_and_concurrent_writes_work(self):
        target = self.path("same.json")
        errors = []

        def writer(n):
            try:
                for i in range(30):
                    files.atomic_private_write(target, f"{n}-{i}")
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(os.listdir(self.tmp), ["same.json"])

    def test_m9_chmod_path_pins_the_inode(self):
        target = self.write("f", b"x")
        os.chmod(target, 0o644)
        self.assertTrue(files.chmod_path(target, 0o600))
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
        folder = self.path("d")
        os.mkdir(folder, 0o755)
        self.assertTrue(files.chmod_path(folder + "/", 0o700))
        self.assertEqual(stat.S_IMODE(os.lstat(folder).st_mode), 0o700)
        os.mkfifo(self.path("fifo"))
        self.assertFalse(files.chmod_path(self.path("fifo"), 0o600))  # other types are left alone

    def test_copy_private_file_streams_and_caps(self):
        data = os.urandom(3 * 1024 * 1024 + 17)
        src = self.write("src.wav", data)
        dest = self.path("out", "audio.wav")
        self.assertTrue(files.copy_private_file(src, dest, len(data)))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(stat.S_IMODE(os.lstat(dest).st_mode), 0o600)
        self.assertFalse(files.copy_private_file(src, self.path("out", "small.wav"), len(data) - 1))
        self.assertFalse(os.path.exists(self.path("out", "small.wav")))
        os.mkfifo(self.path("pipe.wav"))
        self.assertFalse(files.copy_private_file(self.path("pipe.wav"), self.path("out", "p.wav"), 10))
        os.symlink(src, self.path("lnk.wav"))
        self.assertFalse(files.copy_private_file(self.path("lnk.wav"), self.path("out", "l.wav"), len(data),
                                                 follow=False))
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            files.copy_private_file(src, self.path("out", "c.wav"), len(data), cancel=stop)
        self.assertEqual(sorted(os.listdir(self.path("out"))), ["audio.wav"])  # no temp files left

    def test_file_lock_is_reentrant_and_excludes_other_holders(self):
        lock_path = self.path("lib", ".lock")
        order = []
        with files.FileLock(lock_path):
            with files.FileLock(lock_path):  # nested, another object: no deadlock
                order.append("nested")

            def other():
                with files.FileLock(lock_path):
                    order.append("other")

            t = threading.Thread(target=other)
            t.start()
            time.sleep(0.05)
            order.append("first-done")
        t.join(2)
        self.assertEqual(order, ["nested", "first-done", "other"])
        self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
        # a symlinked lock file is never opened
        os.unlink(lock_path)
        os.symlink(self.write("victim", b"keep"), lock_path)
        with self.assertRaises(OSError):
            with files.FileLock(lock_path):
                pass
        with open(self.path("victim"), "rb") as f:
            self.assertEqual(f.read(), b"keep")


class LibraryFixTest(TempDirCase):
    def setUp(self):
        super().setUp()
        self.library = SongLibrary(self.path("library"))

    def entry_json(self, eid):
        return self.path("library", eid, "entry.json")

    def set_audio_file(self, eid, name):
        p = self.entry_json(eid)
        with open(p) as f:
            data = json.load(f)
        data["audio_file"] = name
        with open(p, "w") as f:
            json.dump(data, f)

    def test_h5_audio_file_must_be_the_entrys_own_audio(self):
        song = Song(title="T", sections=[])
        entry = self.library.add(title="T", source=SongSource(SourceKind.file), song=song,
                                 audio_source_path=self.write("a.mp3", b"ID3audio"))
        folder = self.library.entry_dir(entry.id)
        for bad in ("song.cho", "entry.json", "../x.mp3", "audio.mp3/..", "audio..mp3", "audio.txt",
                    "audio.mp3\x00", "sub\\audio.mp3"):
            self.set_audio_file(entry.id, bad)
            self.assertIsNone(self.library.audio_file_path(entry.id), bad)
        self.set_audio_file(entry.id, "song.cho")
        self.library.remove_audio(entry.id)
        self.assertTrue(os.path.isfile(os.path.join(folder, "song.cho")))
        self.set_audio_file(entry.id, "entry.json")
        result = self.library.export_entry(entry.id, self.path("export"), include_audio=True)
        self.assertIsNone(result.audio_path)
        self.assertTrue(valid_audio_file_name("audio.M4A"))
        self.assertFalse(valid_audio_file_name(None))

    def test_h5_reanalyse_records_only_a_valid_audio_name(self):
        entry = self.library.add(title="T", source=SongSource(SourceKind.file, original_path=self.write("o.wav", b"w")))
        folder = self.library.entry_dir(entry.id)
        weird = os.path.join(folder, "song.cho")
        with open(weird, "w") as f:
            f.write("{title: T}\n")
        engine = FakeEngine(load_result=EngineLoadResult(title="T", duration=1.0, sample_rate=44100, audio_path=weird))
        updated = self.library.reanalyse(entry.id, engine, update_sheet=False)
        self.assertIsNone(updated.audio_file)

    def test_m11_undo_delete_keeps_a_broken_trash_folder_in_the_trash(self):
        entry = self.library.add(title="T", source=SongSource(SourceKind.paste))
        self.library.delete(entry.id)
        os.unlink(self.path("library", ".trash", entry.id, "entry.json"))
        with self.assertRaises(LibraryError) as ctx:
            self.library.undo_delete(entry.id)
        self.assertEqual(ctx.exception.code, "not_found")
        self.assertFalse(os.path.exists(self.library.entry_dir(entry.id)))
        self.assertTrue(os.path.isdir(self.path("library", ".trash", entry.id)))

    def test_m11_failed_add_leaves_no_folder_and_can_be_retried(self):
        with self.assertRaises(LibraryError) as ctx:
            self.library.add(title="T", id="fixed-id", source=SongSource(SourceKind.file),
                             audio_source_path=self.path("missing.mp3"))
        self.assertEqual(ctx.exception.code, "audio_unreadable")
        self.assertFalse(os.path.exists(self.library.entry_dir("fixed-id")))
        with self.assertRaises(LibraryError) as ctx:
            self.library.add(title="T", id="fixed-id", source=SongSource(SourceKind.file),
                             audio_source_path=self.write("x.exe", b"x"))
        self.assertEqual(ctx.exception.code, "unsupported_audio")
        self.assertFalse(os.path.exists(self.library.entry_dir("fixed-id")))
        entry = self.library.add(title="T", id="fixed-id", source=SongSource(SourceKind.file),
                                 audio_source_path=self.write("ok.flac", b"fLaC"))
        self.assertEqual(entry.audio_file, "audio.flac")

    def test_m3_audio_cap_follows_the_import_length_and_streams(self):
        self.assertEqual(audio_copy_limit_bytes(None), 30 * 60 * 1_000_000)
        self.assertEqual(audio_copy_limit_bytes(120), 120 * 60 * 1_000_000)
        self.assertEqual(audio_copy_limit_bytes(1), 350 * 1024 * 1024)  # never below the original's cap
        self.assertEqual(audio_copy_limit_bytes(500), 120 * 60 * 1_000_000)
        with self.assertRaises(ValueError):
            audio_copy_limit_bytes(True)
        # a 640 MB WAV (60 min of CD audio) is within a 60-minute limit; sparse file, no real disk use
        big = self.path("long.wav")
        with open(big, "wb") as f:
            f.truncate(640 * 1000 * 1000)
        import chords.library as lib
        original = lib.copy_private_file
        seen = {}

        def spy(src, dest, max_bytes, **kw):
            seen["max"] = max_bytes
            return True  # do not really copy 640 MB in a unit test

        lib.copy_private_file = spy
        try:
            entry = self.library.add(title="Long", source=SongSource(SourceKind.file), audio_source_path=big,
                                     max_import_minutes=60)
        finally:
            lib.copy_private_file = original
        self.assertEqual(seen["max"], 3600 * 1_000_000)
        self.assertEqual(entry.audio_file, "audio.wav")
        # over the cap: a clear error, no folder left
        with self.assertRaises(LibraryError) as ctx:
            self.library.add(title="Long", id="too-big", source=SongSource(SourceKind.file), audio_source_path=big,
                             max_import_minutes=1)
        self.assertEqual(ctx.exception.code, "audio_too_large")
        self.assertFalse(os.path.exists(self.library.entry_dir("too-big")))

    def test_m3_add_copy_is_cancellable(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(LibraryError) as ctx:
            self.library.add(title="C", id="cancelled", source=SongSource(SourceKind.file),
                             audio_source_path=self.write("c.ogg", b"OggS" * 1000), cancel=stop)
        self.assertEqual(ctx.exception.code, "cancelled")
        self.assertFalse(os.path.exists(self.library.entry_dir("cancelled")))

    def test_m10_concurrent_writers_do_not_lose_updates_or_duplicate_videos(self):
        entry = self.library.add(title="T", source=SongSource(SourceKind.paste))
        other = SongLibrary(self.path("library"))  # a second writer (the CLI) on the same folder
        errors = []

        def tagger(lib, prefix):
            try:
                for i in range(15):
                    lib.add_tag(entry.id, f"{prefix}{i}")
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=tagger, args=(lib, p)) for lib, p in ((self.library, "a"), (other, "b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.library.get(entry.id).tags), 30)

        results = []
        barrier = threading.Barrier(4)

        def adder():
            barrier.wait()
            results.append(SongLibrary(self.path("library")).add(
                title="V", source=SongSource(SourceKind.youtube, url="https://youtu.be/dQw4w9WgXcQ")).id)

        threads = [threading.Thread(target=adder) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len([e for e in self.library.list() if e.source.video_id == "dQw4w9WgXcQ"]), 1)
        # the lock file is not an entry and the format of every song folder is unchanged
        self.assertTrue(os.path.isfile(self.path("library", ".lock")))
        self.assertEqual(sorted(os.listdir(self.library.entry_dir(entry.id))), ["entry.json"])

    def test_l6_find_youtube_url_is_linear(self):
        token = "x " + ")" * 200_000 + "a"
        start = time.monotonic()
        self.assertIsNone(find_youtube_url(token))
        self.assertLess(time.monotonic() - start, 1.0)
        want = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        self.assertEqual(find_youtube_url('see ("https://youtu.be/dQw4w9WgXcQ"), ok'), want)
        self.assertEqual(find_youtube_url("[{<youtu.be/dQw4w9WgXcQ>}];"), want)

    def test_m12_nan_in_saved_json_is_refused(self):
        entry = self.library.add(title="T", source=SongSource(SourceKind.paste))
        p = self.entry_json(entry.id)
        with open(p) as f:
            text = f.read()
        with open(p, "w") as f:
            f.write(text.replace('"capo": 0', '"capo": 0, "duration_seconds": NaN'))
        self.assertIsNone(self.library.get(entry.id))


class SettingsFixTest(TempDirCase):
    def setUp(self):
        super().setUp()
        self.store = SettingsStore(self.path("cfg", "chords", "settings.json"))

    def test_m10_save_validates_and_removes_dropped_optional_keys(self):
        self.store.set("window_size", [800, 600])
        with open(self.store.file) as f:
            data = json.load(f)
        data["future_key"] = 1
        with open(self.store.file, "w") as f:
            json.dump(data, f)
        settings = self.store.load()
        extra = dict(settings.extra)
        extra.pop("window_size")
        self.store.save(settings.copy_with(extra=extra))
        raw = self.store.read()
        self.assertNotIn("window_size", raw)
        self.assertEqual(raw["future_key"], 1)
        with self.assertRaises(ValueError):
            self.store.save(settings.copy_with(skin="neon"))
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.dirname(self.store.file)).st_mode), 0o700)

    def test_m10_settings_folder_symlink_is_refused(self):
        real = self.path("elsewhere")
        os.mkdir(real)
        os.makedirs(self.path("cfg2"))
        os.symlink(real, self.path("cfg2", "chords"))
        store = SettingsStore(self.path("cfg2", "chords", "settings.json"))
        with self.assertRaises(OSError):
            store.set("skin", "native")
        self.assertEqual(os.listdir(real), [])

    def test_m10_concurrent_set_keeps_both_keys(self):
        other = SettingsStore(self.store.file)
        errors = []

        def flip(store, key, last):
            try:
                for i in range(21):  # ends with ``last``
                    store.set(key, last if i % 2 == 0 else not last)
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        a = threading.Thread(target=flip, args=(self.store, "left_handed", True))
        b = threading.Thread(target=flip, args=(other, "keep_audio", False))
        a.start(), b.start()
        a.join(), b.join()
        self.assertEqual(errors, [])
        raw = self.store.read()
        self.assertIs(raw["left_handed"], True)
        self.assertIs(raw["keep_audio"], False)

    def test_nan_in_settings_file_is_ignored(self):
        os.makedirs(os.path.dirname(self.store.file), mode=0o700)
        with open(self.store.file, "w") as f:
            f.write('{"skin": "native", "x": NaN}')
        self.assertEqual(self.store.read()["skin"], "native")
        self.assertNotIn("x", self.store.read())
        self.store.set("left_handed", True)  # writes RFC 8259 JSON again
        with open(self.store.file) as f:
            json.loads(f.read(), parse_constant=lambda c: self.fail(c))


class SongAndCliFixTest(TempDirCase):
    def test_m12_song_from_json_refuses_non_finite_tempo(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                Song.from_json({"title": "T", "tempo": bad})
        self.assertEqual(Song.from_json({"title": "T", "tempo": 96}).tempo, 96.0)
        # the writer never crashes on a non-finite tempo set in code
        text = ChordPro.write(Song(title="T", tempo=float("nan"), sections=[]))
        self.assertNotIn("tempo", text)

    def run_cli_stdin(self, data: bytes):
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        code = run_cli(["parse"], paths=ChordsPaths.from_environment({"HOME": self.tmp}), stdout=out, stdin=stdin)
        return code, json.loads(out.getvalue())

    def test_m12_cli_stdin_malformed_utf8_is_replaced(self):
        code, reply = self.run_cli_stdin(b"{title: Caf\xff}\n[C]la la\n")
        self.assertEqual(code, 0, reply)
        self.assertTrue(reply["ok"])
        self.assertIn("�", json.dumps(reply, ensure_ascii=False))

    def test_m12_cli_stdin_bounded_by_bytes(self):
        code, reply = self.run_cli_stdin("é".encode() * (2 * 1024 * 1024 + 1))  # 4 MiB + 2 bytes, 2 Mi chars
        self.assertEqual(code, 2)
        self.assertEqual(reply["error"], "usage")


class EngineFixTest(unittest.TestCase):
    def test_l4_loop_params_refuses_infinity_and_bools(self):
        for a, b in ((0.0, math.inf), (-math.inf, 1.0), (True, 2.0), (0.0, True), (math.nan, 1.0), ("0", 1.0)):
            with self.assertRaises(ValueError, msg=(a, b)):
                loop_params(a, b)
        self.assertEqual(loop_params(1.0, 2.5), {"a": 1.0, "b": 2.5})
        self.assertEqual(loop_params(None, None), {"a": None, "b": None})

    def test_h1_progress_watchdog_is_an_idle_timeout(self):
        now = [100.0]
        dog = ProgressWatchdog("analyse", clock=lambda: now[0])
        self.assertEqual(dog.idle, idle_timeout_for("analyse"))
        # a long analysis that keeps reporting never times out
        for step in range(1, 50):
            now[0] += dog.idle - 1
            self.assertFalse(dog.expired)
            self.assertTrue(dog.note(ProgressEvent(EngineProgressStage.analyse, step / 50)))
        # no new progress (same fraction repeated, another command's stage) → it runs out
        now[0] += dog.idle - 1
        self.assertFalse(dog.note(ProgressEvent(EngineProgressStage.analyse, 49 / 50)))
        self.assertFalse(dog.note(ProgressEvent(EngineProgressStage.download, 0.5)))
        self.assertAlmostEqual(dog.remaining(), 1.0)
        now[0] += 1
        self.assertTrue(dog.expired)

    def test_h1_load_watchdog_counts_each_stage(self):
        now = [0.0]
        dog = ProgressWatchdog("load", clock=lambda: now[0])
        self.assertTrue(dog.note(ProgressEvent(EngineProgressStage.download, 1.0)))
        now[0] += 10
        self.assertTrue(dog.note(ProgressEvent(EngineProgressStage.decode, 0.01)))  # new stage starts at 0
        self.assertFalse(dog.note(ProgressEvent(EngineProgressStage.analyse, 0.5)))
        self.assertEqual(dog.remaining(), dog.idle)

    def test_h1_commands_without_progress(self):
        self.assertIsNone(idle_timeout_for("capture_stop"))
        with self.assertRaises(ValueError):
            ProgressWatchdog("capture_stop")
        self.assertEqual(request_timeout("seek"), 30.0)
        self.assertEqual(request_timeout("capture_stop"), 180.0)
        self.assertEqual(request_timeout("capture_stop", 7200), 180.0 + 6 * 120)
        self.assertEqual(request_timeout("capture_stop", 10 * 3600), 180.0 + 6 * 120)  # capped
        self.assertEqual(request_timeout("set_mix", 600), 90.0 + 60)
        self.assertEqual(request_timeout("set_mix", math.nan), 90.0)


class I18nFixTest(unittest.TestCase):
    def tearDown(self):
        i18n.configure_language("en", {})
        i18n.reload_catalogs()

    def test_l5_values_are_not_substituted_twice(self):
        self.assertEqual(i18n.tr("{0} by {name}", "{name}", name="Ann"), "{name} by Ann")
        self.assertEqual(i18n.tr("{name}: {0}", "{1}", "x", name="{0}"), "{0}: {1}")
        self.assertEqual(i18n.tr("{0} {missing} {9}", "a"), "a {missing} {9}")

    def test_l5_catalog_must_be_a_regular_file(self):
        saved = i18n.TRANSLATIONS_DIR
        tmp = tempfile.mkdtemp(prefix="chords-i18n-")
        try:
            os.mkfifo(os.path.join(tmp, "de.json"))
            with open(os.path.join(tmp, "real.json"), "w") as f:
                json.dump({"Hello": "Hallo"}, f)
            os.symlink(os.path.join(tmp, "real.json"), os.path.join(tmp, "fr.json"))
            i18n.TRANSLATIONS_DIR = type(saved)(tmp)
            i18n.reload_catalogs()
            self.assertEqual(i18n.catalog_for("de"), {})
            self.assertEqual(i18n.catalog_for("fr"), {})
        finally:
            i18n.TRANSLATIONS_DIR = saved
            i18n.reload_catalogs()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
