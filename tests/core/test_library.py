"""Port of library_test.dart + the library parts of window_additions_test.dart / review3_test.dart."""

import json
import os
import shutil
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from chords.engine import EngineLoadResult, FakeEngine
from chords.formats import ChordPro
from chords.library import (LibraryError, LibraryEntry, LibrarySort, PracticeState, PracticeView, SongLibrary,
                            SongSource, SourceKind, dart_iso, extract_youtube_video_id, find_youtube_url,
                            is_youtube_host_url, normalize_youtube_url)
from chords.simplifier import Simplifier
from chords.song import AnalysisResult, DetectedKey, TimedChord
from chords.theory import Chord, MusicalKey


def mode_of(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


class YouTubeUrlTest(unittest.TestCase):
    def test_extracts_all_valid_forms(self):
        vid = "dQw4w9WgXcQ"
        for u in [
            f"https://www.youtube.com/watch?v={vid}", f"https://youtube.com/watch?v={vid}&t=42s",
            f"https://m.youtube.com/watch?list=PL123&v={vid}", f"https://music.youtube.com/watch?v={vid}",
            f"https://youtu.be/{vid}", f"https://youtu.be/{vid}?si=abcdef", f"https://www.youtube.com/shorts/{vid}",
            f"https://www.youtube.com/embed/{vid}", f"https://www.youtube.com/live/{vid}",
            f"www.youtube.com/watch?v={vid}", f"youtube.com/watch?v={vid}", f"youtu.be/{vid}",
        ]:
            self.assertEqual(extract_youtube_video_id(u), vid, u)
            self.assertEqual(normalize_youtube_url(u), f"https://www.youtube.com/watch?v={vid}")

    def test_rejects_spoofed_hosts_and_invalid_ids(self):
        for bad in ["https://evil.com/watch?v=dQw4w9WgXcQ", "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
                    "https://youtu.be/short", "ftp://youtube.com/watch?v=dQw4w9WgXcQ", "not a url"]:
            self.assertIsNone(extract_youtube_video_id(bad), bad)

    def test_find_youtube_url(self):
        want = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        self.assertEqual(find_youtube_url("http://www.youtube.com/watch?v=dQw4w9WgXcQ"), want)
        self.assertEqual(find_youtube_url("youtube.com/watch?v=dQw4w9WgXcQ"), want)
        self.assertEqual(find_youtube_url("https://youtu.be/dQw4w9WgXcQ?si=xyz\nLotus Feet - Jean-Luc Ponty"), want)
        self.assertEqual(find_youtube_url("Check this out: <https://youtu.be/dQw4w9WgXcQ>"), want)
        self.assertIsNone(find_youtube_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(is_youtube_host_url("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(is_youtube_host_url("https://www.youtube.com/@artist"))
        self.assertFalse(is_youtube_host_url("https://example.com/song"))


class LibraryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-lib-test-")
        self.now = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)
        self.library = SongLibrary(os.path.join(self.tmp, "library"), clock=lambda: self.now)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_bytes(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(data)
        return path


class SongLibraryTest(LibraryTestCase):
    def test_private_folders_and_files(self):
        song = ChordPro.parse("{title: Private Song}\n{key: G}\n[G]Hello [C]world")
        entry = self.library.add(title="Private Song", artist="Tester", source=SongSource(SourceKind.paste), song=song)
        folder = self.library.entry_dir(entry.id)
        self.assertEqual(mode_of(folder), 0o700)
        self.assertEqual(mode_of(self.library.root_dir), 0o700)
        self.assertEqual(mode_of(os.path.join(folder, "entry.json")), 0o600)
        self.assertEqual(mode_of(os.path.join(folder, "song.cho")), 0o600)
        self.assertEqual(self.library.read_song(entry.id), song)
        self.assertEqual([n for n in os.listdir(folder) if n.startswith(".")], [], "no temp files left")

    def test_entry_json_keys_match_maprisma(self):
        entry = self.library.add(title="Keys", source=SongSource(SourceKind.youtube, url="https://youtu.be/dQw4w9WgXcQ"),
                                 key=MusicalKey.parse("Em"), tags=["a"])
        with open(os.path.join(self.library.entry_dir(entry.id), "entry.json"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["added_at"], "2026-11-27T12:00:00.000Z")
        self.assertEqual(data["source"], {"kind": "youtube", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                                          "video_id": "dQw4w9WgXcQ"})
        self.assertEqual(data["key"], {"root": "E", "mode": "minor"})
        self.assertEqual(list(data), ["id", "title", "artist", "source", "added_at", "key", "capo", "tags",
                                      "favourite", "notes"])
        self.assertEqual(LibraryEntry.from_json(data).to_json(), data)

    def test_deduplicates_youtube_by_video_id(self):
        first = self.library.add(title="Guitar Lesson", source=SongSource(
            SourceKind.youtube, url="https://www.youtube.com/watch?v=abc123DEF45&t=10s"))
        second = self.library.add(title="Different Title Same Video", source=SongSource(
            SourceKind.youtube, url="https://youtu.be/abc123DEF45?si=xyz"))
        self.assertEqual(second.id, first.id)
        self.assertEqual(len(self.library.list()), 1)
        self.assertEqual(self.library.find_by_youtube_url("https://www.youtube.com/shorts/abc123DEF45").id, first.id)

    def test_search_filter_sort_tags_favourite_rename_notes_practice(self):
        lib = self.library
        a = lib.add(title="Zebra Song", artist="Alpha", source=SongSource(SourceKind.paste), tags=["campfire", "easy"])
        self.now += timedelta(minutes=5)
        b = lib.add(title="Apple Tune", artist="Beta", source=SongSource(SourceKind.ai), tags=["fingerstyle"],
                    favourite=True, notes="Use capo 2 for singing")
        self.now += timedelta(minutes=5)
        lib.mark_played(a.id)

        ids = lambda entries: [e.id for e in entries]  # noqa: E731
        self.assertEqual(ids(lib.list(sort=LibrarySort.added_desc)), [b.id, a.id])
        self.assertEqual(ids(lib.list(sort=LibrarySort.added_asc)), [a.id, b.id])
        self.assertEqual(ids(lib.list(sort=LibrarySort.title_asc)), [b.id, a.id])
        self.assertEqual(ids(lib.list(sort=LibrarySort.title_desc)), [a.id, b.id])
        self.assertEqual(ids(lib.list(sort=LibrarySort.last_played_desc)), [a.id, b.id])
        self.assertEqual(ids(lib.list(favourite_only=True)), [b.id])
        self.assertEqual(ids(lib.list(tag="CAMPFIRE")), [a.id])
        self.assertEqual(ids(lib.list(source=SourceKind.ai)), [b.id])
        self.assertEqual(ids(lib.list(search="capo 2")), [b.id])

        renamed = lib.rename(a.id, title="Acoustic Zebra", artist="Alpha Band")
        self.assertEqual((renamed.title, renamed.artist), ("Acoustic Zebra", "Alpha Band"))
        self.assertEqual(list(lib.add_tag(a.id, "rock").tags), ["campfire", "easy", "rock"])
        self.assertEqual(list(lib.remove_tag(a.id, "EASY").tags), ["campfire", "rock"])
        self.assertTrue(lib.toggle_favourite(a.id).favourite)
        self.assertEqual(lib.set_notes(a.id, "Practice Em->C").notes, "Practice Em->C")

        practice = PracticeState(speed=0.75, loop_start=10.0, loop_end=25.0, progress=0.4)
        lib.write_practice(a.id, practice)
        self.assertEqual(lib.read_practice(a.id), practice)

    def test_soft_delete_undo_empty_trash(self):
        lib = self.library
        entry = lib.add(title="Trash Test", source=SongSource(SourceKind.paste), song=ChordPro.parse("[G]Keep me"))
        lib.delete(entry.id)
        self.assertIsNone(lib.get(entry.id))
        self.assertEqual(lib.list(), [])
        self.assertEqual([e.id for e in lib.list_trash()], [entry.id])
        restored = lib.undo_delete(entry.id)
        self.assertEqual(restored.id, entry.id)
        self.assertEqual(list(lib.read_song(entry.id).all_chords), [Chord.parse("G")])
        self.assertEqual(lib.list_trash(), [])
        lib.delete(entry.id)
        lib.empty_trash()
        self.assertEqual(lib.list_trash(), [])

    def test_keep_audio_remove_audio_size_export(self):
        lib = self.library
        audio = self.write_bytes("sample.mp3", bytes([42]) * 4096)
        local = lib.add(title="Local Track", source=SongSource(SourceKind.file, original_path=audio),
                        song=ChordPro.parse("{title: Local Track}\n[G]La la [D]la"), audio_source_path=audio,
                        keep_audio=True)
        self.assertTrue(local.has_audio)
        self.assertIsNotNone(lib.audio_file_path(local.id))
        self.assertEqual(mode_of(lib.audio_file_path(local.id)), 0o600)
        size_with_audio = lib.entry_size_bytes(local.id)
        self.assertGreater(size_with_audio, 4096)

        exported = lib.export_entry(local.id, os.path.join(self.tmp, "export_local"), include_audio=True)
        self.assertTrue(os.path.isfile(exported.chord_pro_path))
        self.assertTrue(os.path.isfile(exported.audio_path))

        stripped = lib.remove_audio(local.id)
        self.assertFalse(stripped.has_audio)
        self.assertIsNone(lib.audio_file_path(local.id))
        self.assertEqual(lib.read_song(local.id).title, "Local Track")
        self.assertLess(lib.entry_size_bytes(local.id), size_with_audio)

        yt = lib.add(title="YT Track", source=SongSource(SourceKind.youtube, url="https://youtu.be/1234567890a"),
                     song=ChordPro.parse("[Am]Song"), audio_source_path=audio, keep_audio=True)
        exported_yt = lib.export_entry(yt.id, os.path.join(self.tmp, "export_yt"), include_audio=True)
        self.assertIsNotNone(exported_yt.chord_pro_path)
        self.assertIsNone(exported_yt.audio_path)

    def test_reanalyse_with_fake_engine(self):
        lib = self.library
        audio = self.write_bytes("riff.wav", bytes([7]) * 512)
        entry = lib.add(title="Riff", source=SongSource(SourceKind.file, original_path=audio), audio_source_path=audio)
        fake = FakeEngine(
            load_result=EngineLoadResult(title="Riff", duration=12.0, sample_rate=22050,
                                         audio_path=lib.audio_file_path(entry.id)),
            analysis_result=AnalysisResult(
                key=DetectedKey(key=MusicalKey.parse("G"), confidence=0.94), tempo_bpm=120.0,
                beats=[0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5], downbeats=[0.0, 2.0],
                chords=[TimedChord(start=0.0, end=2.0, label="G", confidence=0.96),
                        TimedChord(start=2.0, end=4.0, label="Em", confidence=0.91)]),
        )
        updated = lib.reanalyse(entry.id, fake)
        self.assertEqual(updated.key, MusicalKey.parse("G"))
        self.assertEqual(updated.duration_seconds, 12.0)
        self.assertEqual(lib.read_analysis(entry.id).tempo_bpm, 120.0)
        self.assertEqual([str(c) for c in lib.read_song(entry.id).all_chords], ["G", "Em"])

    def test_rejects_path_traversal_ids(self):
        with self.assertRaises(LibraryError):
            self.library.entry_dir("../escape")
        self.assertIsNone(self.library.get("../escape"))

    def test_skips_corrupt_entries_and_invalid_analysis(self):
        lib = self.library
        good = lib.add(title="Good Song", source=SongSource(SourceKind.paste))
        bad = os.path.join(lib.root_dir, "bad-capo")
        os.makedirs(bad)
        with open(os.path.join(bad, "entry.json"), "w") as f:
            f.write('{"id":"bad-capo","title":"Bad","source":{"kind":"paste"},"added_at":"2026-11-27T12:00:00Z","capo":"2"}')
        self.assertEqual([e.id for e in lib.list()], [good.id])
        self.assertIsNone(lib.get("bad-capo"))
        with open(os.path.join(lib.entry_dir(good.id), "analysis.json"), "w") as f:
            f.write('{"tempo_bpm":120,"beats":[],"downbeats":[],"chords":[{"start":4.0,"end":1.0,"label":"G"}]}')
        self.assertIsNone(lib.read_analysis(good.id))

    def test_symlinks_in_library_are_not_followed(self):
        lib = self.library
        real = lib.add(title="Real", source=SongSource(SourceKind.paste), song=ChordPro.parse("[G]x"))
        outside = os.path.join(self.tmp, "outside")
        shutil.copytree(lib.entry_dir(real.id), outside)
        os.symlink(outside, os.path.join(lib.root_dir, "linked-entry"))
        self.assertEqual([e.id for e in lib.list()], [real.id])
        self.assertIsNone(lib.get("linked-entry"))
        # a symlinked song.cho is not read
        os.unlink(os.path.join(lib.entry_dir(real.id), "song.cho"))
        os.symlink(os.path.join(outside, "song.cho"), os.path.join(lib.entry_dir(real.id), "song.cho"))
        self.assertIsNone(lib.read_song(real.id))
        # size counts no linked files
        self.assertLess(lib.entry_size_bytes(real.id), 4096)

    def test_add_existing_id_trash_copies_folder_id_repair_youtube_undo(self):
        lib = self.library
        lib.add(id="fixed-id", title="Original", source=SongSource(SourceKind.paste),
                song=ChordPro.parse("[G]Original chords"))
        with self.assertRaises(LibraryError) as ctx:
            lib.add(id="fixed-id", title="Overwrite", source=SongSource(SourceKind.paste))
        self.assertEqual(ctx.exception.code, "already_exists")
        self.assertEqual(lib.get("fixed-id").title, "Original")
        self.assertEqual(list(lib.read_song("fixed-id").all_chords), [Chord.parse("G")])

        lib.delete("fixed-id")
        lib.add(id="fixed-id", title="Second Version", source=SongSource(SourceKind.paste))
        lib.delete("fixed-id")
        trashed = lib.list_trash()
        self.assertEqual(len(trashed), 2)
        self.assertEqual({e.title for e in trashed}, {"Original", "Second Version"})

        src = lib.add(id="orig-folder", title="Copied Song", source=SongSource(SourceKind.paste),
                      song=ChordPro.parse("[C]Hello"))
        copy_dir = os.path.join(lib.root_dir, "copied-folder")
        os.mkdir(copy_dir)
        for name in os.listdir(lib.entry_dir(src.id)):
            shutil.copy(os.path.join(lib.entry_dir(src.id), name), os.path.join(copy_dir, name))
        self.assertEqual({e.id for e in lib.list()}, {"orig-folder", "copied-folder"})
        self.assertGreater(lib.total_size_bytes(), lib.entry_size_bytes("orig-folder"))

        yt1 = lib.add(title="YT 1", source=SongSource(SourceKind.youtube, url="www.youtube.com/watch?v=dupVid12345"))
        lib.delete(yt1.id)
        yt2 = lib.add(title="YT 2", source=SongSource(SourceKind.youtube, url="youtu.be/dupVid12345"))
        self.assertNotEqual(yt2.id, yt1.id)
        with self.assertRaises(LibraryError) as ctx:
            lib.undo_delete(yt1.id)
        self.assertEqual(ctx.exception.code, "duplicate_youtube")

    def test_export_unicode_names_and_clashes(self):
        lib = self.library
        out = os.path.join(self.tmp, "unicode_export")
        e1 = lib.add(title="Für Elise", source=SongSource(SourceKind.paste), song=ChordPro.parse("[Am]First"))
        e2 = lib.add(title="Für Elise", source=SongSource(SourceKind.paste), song=ChordPro.parse("[Em]Second"))
        e3 = lib.add(title="Für Elise", source=SongSource(SourceKind.paste), song=ChordPro.parse("[Dm]Third"))
        jp = lib.add(title="さくら", source=SongSource(SourceKind.paste), song=ChordPro.parse("[C]Sakura"))
        r1, r2, r3, rj = (lib.export_entry(e.id, out) for e in (e1, e2, e3, jp))
        self.assertEqual(os.path.basename(r1.chord_pro_path), "Für_Elise.cho")
        self.assertEqual(os.path.basename(r2.chord_pro_path), "Für_Elise-2.cho")
        self.assertEqual(os.path.basename(r3.chord_pro_path), "Für_Elise-3.cho")
        self.assertEqual(os.path.basename(rj.chord_pro_path), "さくら.cho")
        for result, chord in ((r1, "Am"), (r2, "Em"), (r3, "Dm")):
            with open(result.chord_pro_path, encoding="utf-8") as f:
                self.assertEqual(list(ChordPro.parse(f.read()).all_chords), [Chord.parse(chord)])

    def test_reanalyse_inside_symlinked_library_parent(self):
        real_parent = os.path.join(self.tmp, "real_parent")
        os.mkdir(real_parent)
        link_parent = os.path.join(self.tmp, "symlink_parent")
        os.symlink(real_parent, link_parent)
        sym_lib = SongLibrary(os.path.join(link_parent, "library"), clock=lambda: self.now)
        source_audio = self.write_bytes("sym.wav", bytes([3]) * 256)
        entry = sym_lib.add(title="Symlink Track", source=SongSource(SourceKind.file, original_path=source_audio),
                            keep_audio=False)
        self.assertFalse(entry.has_audio)
        real_entry_dir = os.path.realpath(sym_lib.entry_dir(entry.id))
        real_audio = os.path.join(real_entry_dir, "audio.m4a")
        with open(real_audio, "wb") as f:
            f.write(bytes([9]) * 256)
        self.assertFalse(real_audio.startswith(sym_lib.entry_dir(entry.id) + "/"))
        fake = FakeEngine(
            load_result=EngineLoadResult(title="Symlink Track", duration=10.0, sample_rate=22050, audio_path=real_audio),
            analysis_result=AnalysisResult(key=DetectedKey(key=MusicalKey.parse("C"), confidence=0.9), tempo_bpm=100.0,
                                           chords=[TimedChord(start=0.0, end=2.0, label="C")]),
        )
        updated = sym_lib.reanalyse(entry.id, fake)
        self.assertEqual(updated.audio_file, "audio.m4a")
        self.assertTrue(updated.has_audio)

    def test_write_song_syncs_sounding_key_and_capo(self):
        lib = self.library
        entry = lib.add(title="Sounding Key Test", source=SongSource(SourceKind.paste), key=MusicalKey.parse("Bb"),
                        song=ChordPro.parse("{key: Bb}\n[Bb]One [Eb]two [F]three [Gm]four"))
        simplified = Simplifier.simplify(lib.read_song(entry.id))
        self.assertEqual(simplified.song.key, MusicalKey.parse("Bb"))
        self.assertEqual(simplified.song.capo, 3)
        self.assertEqual(simplified.song.played_key, MusicalKey.parse("G"))
        lib.write_song(entry.id, simplified.song)
        refreshed = lib.get(entry.id)
        self.assertEqual((refreshed.key, refreshed.capo, refreshed.played_key),
                         (MusicalKey.parse("Bb"), 3, MusicalKey.parse("G")))
        lib.write_song(entry.id, simplified.song.copy_with(clear_key=True))
        self.assertEqual(lib.get(entry.id).key, MusicalKey.parse("Bb"))

    def test_attach_audio_file(self):
        lib = self.library
        entry = lib.add(title="A", source=SongSource(SourceKind.paste))
        with open(os.path.join(lib.entry_dir(entry.id), "audio.m4a"), "wb") as f:
            f.write(b"x" * 10)
        updated = lib.attach_audio_file(entry.id, "audio.m4a", duration_seconds=3.0)
        self.assertEqual((updated.audio_file, updated.duration_seconds), ("audio.m4a", 3.0))
        for bad in ("../audio.m4a", "song.m4a", "audio.txt"):
            with self.assertRaises(LibraryError):
                lib.attach_audio_file(entry.id, bad)

    def test_dart_written_entry_reads(self):
        """An entry.json as Maprisma Chords writes it (Dart date with milliseconds) reads back."""
        folder = os.path.join(self.library.root_dir, "mk1-abcdef")
        os.makedirs(folder)
        data = {"id": "mk1-abcdef", "title": "From Maprisma", "artist": "", "source": {"kind": "paste"},
                "added_at": "2026-11-27T12:00:00.123Z", "last_played_at": "2026-11-28T08:30:00.000Z",
                "duration_seconds": 182.5, "key": {"root": "F#", "mode": "minor"}, "capo": 2, "tags": ["x"],
                "favourite": True, "notes": "n", "audio_file": "audio.m4a"}
        with open(os.path.join(folder, "entry.json"), "w") as f:
            json.dump(data, f)
        entry = self.library.get("mk1-abcdef")
        self.assertEqual(entry.to_json(), data)
        self.assertEqual(dart_iso(datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=timezone.utc)), "2026-01-02T03:04:05.000006Z")


class WindowAdditionsLibraryTest(LibraryTestCase):
    def test_capture_entry_keeps_youtube_link(self):
        lib = self.library
        e = lib.add(title="Rec", source=SongSource(SourceKind.capture, url="https://youtu.be/dQw4w9WgXcQ"))
        self.assertEqual(lib.get(e.id).source.kind, SourceKind.capture)
        self.assertEqual(lib.find_by_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ").id, e.id)
        self.assertEqual([x.id for x in lib.list(source=SourceKind.capture)], [e.id])

    def test_practice_keeps_view_and_strum_broken_values_fall_back(self):
        lib = self.library
        e = lib.add(title="X", source=SongSource(SourceKind.paste))
        s = PracticeState(speed=0.75, transpose=-2, capo=3, easy=True, reduce=True, strum="D DU UDU")
        lib.write_practice(e.id, s)
        self.assertEqual(lib.read_practice(e.id), s)
        self.assertEqual(PracticeState().copy_with(transpose=40, capo=30).transpose, 11)
        self.assertIsNone(PracticeState(capo=2).copy_with(clear_capo=True).capo)
        broken = PracticeState.from_json({"view": {"transpose": "x", "capo": -4, "easy": "yes"}, "strum": "rm -rf"})
        self.assertEqual([broken.transpose, broken.capo, broken.easy, broken.strum], [0, 0, False, None])
        old = PracticeState.from_json(json.loads('{"speed": 0.5, "loop": {"a": 1, "b": 2}}'))
        self.assertEqual([old.speed, old.loop_start, old.transpose, old.capo], [0.5, 1.0, 0, None])

    def test_practice_speed_keeps_the_wide_range_and_plays_clamped(self):
        """A speed set under the wide range (40–120 %) is kept as saved; under normal it plays clamped
        into 50–100 % (speed_for) and reading it never rewrites practice.json."""
        from chords.library import PRACTICE_SPEED_MAX, PRACTICE_SPEED_MIN, valid_practice_speed
        self.assertEqual((PRACTICE_SPEED_MIN, PRACTICE_SPEED_MAX), (0.4, 1.2))
        for raw, kept in ((0.45, 0.45), (1.15, 1.15), (0.3, 0.4), (1.5, 1.2), (0.4, 0.4), (1.2, 1.2)):
            with self.subTest(raw=raw):
                st = PracticeState.from_json({"speed": raw})
                self.assertAlmostEqual(st.speed, kept)
                self.assertAlmostEqual(PracticeState().copy_with(speed=raw).speed, kept)
        st = PracticeState.from_json({"speed": 0.45})
        self.assertEqual(st.speed_for("normal"), 0.5)
        self.assertEqual(st.speed_for("wide"), 0.45)
        self.assertEqual(PracticeState(speed=1.2).speed_for("normal"), 1.0)
        self.assertEqual(PracticeState(speed=0.75).speed_for("bogus"), 0.75)
        self.assertTrue(valid_practice_speed(0.4) and valid_practice_speed(1.2))
        self.assertFalse(valid_practice_speed(0.39) or valid_practice_speed(1.21))
        self.assertTrue(valid_practice_speed(0.5, "normal") and valid_practice_speed(1.0, "normal"))
        self.assertFalse(valid_practice_speed(0.45, "normal") or valid_practice_speed(1.05, "normal"))
        for bad in (True, None, "0.5", float("nan"), float("inf")):
            self.assertFalse(valid_practice_speed(bad), bad)
        lib = self.library
        e = lib.add(title="Wide", source=SongSource(SourceKind.paste))
        lib.write_practice(e.id, PracticeState(speed=0.45))
        path = os.path.join(lib.entry_dir(e.id), "practice.json")
        before = (os.stat(path).st_ino, os.stat(path).st_mtime_ns)
        with open(path, "rb") as f:
            raw = f.read()
        self.assertEqual(lib.read_practice(e.id).speed, 0.45)
        self.assertEqual(lib.read_practice(e.id).speed_for("normal"), 0.5)
        self.assertEqual((os.stat(path).st_ino, os.stat(path).st_mtime_ns), before)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), raw)

    def test_practice_view_per_song(self):
        lib = self.library
        e = lib.add(title="V", source=SongSource(SourceKind.paste))
        self.assertEqual(lib.read_practice(e.id).view, PracticeView.timeline)
        self.assertNotIn("practice_view", PracticeState().to_json())
        lib.write_practice(e.id, PracticeState(speed=0.75).copy_with(view=PracticeView.big))
        self.assertEqual(lib.read_practice(e.id).view, PracticeView.big)
        self.assertEqual(lib.read_practice(e.id).speed, 0.75)
        self.assertEqual(PracticeState(view=PracticeView.big).to_json()["practice_view"], "big")
        self.assertNotEqual(PracticeState(view=PracticeView.big), PracticeState())
        for bad in (None, "BIG", 3, True, "grid"):
            self.assertEqual(PracticeState.from_json({"practice_view": bad}).view, PracticeView.timeline, bad)


class Review3LibraryTest(LibraryTestCase):
    def test_video_once_downloaded_or_recorded(self):
        lib = self.library
        yt = lib.add(title="YT", source=SongSource(SourceKind.youtube, url="https://youtu.be/dQw4w9WgXcQ"))
        cap = lib.add(title="Rec", source=SongSource(SourceKind.capture, url="https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertEqual(cap.id, yt.id)
        lib.delete(yt.id)
        c2 = lib.add(title="Rec", source=SongSource(SourceKind.capture, url="https://youtu.be/dQw4w9WgXcQ"))
        lib.delete(c2.id)
        lib.add(title="YT", source=SongSource(SourceKind.youtube, url="https://youtu.be/dQw4w9WgXcQ"))
        with self.assertRaises(LibraryError) as ctx:
            lib.undo_delete(c2.id)
        self.assertEqual(ctx.exception.code, "duplicate_youtube")
        a = lib.add(title="A", source=SongSource(SourceKind.capture))
        b = lib.add(title="B", source=SongSource(SourceKind.capture))
        self.assertNotEqual(a.id, b.id)

    def test_strum_needs_a_stroke(self):
        for bad in ("   ", "----", "X X", "rm -rf"):
            self.assertIsNone(PracticeState.from_json({"strum": bad}).strum, bad)
        self.assertEqual(PracticeState.from_json({"strum": "d du udu"}).strum, "D DU UDU")
        s = PracticeState(strum="D DU")
        self.assertEqual(s.copy_with(strum="  ").strum, "D DU")
        self.assertEqual(s.copy_with(strum="du").strum, "DU")
        self.assertIsNone(s.copy_with(clear_strum=True).strum)

    def test_tempo_factor(self):
        s = PracticeState(tempo_factor=0.5)
        self.assertEqual(PracticeState.from_json(json.loads(json.dumps(s.to_json()))), s)
        self.assertEqual(PracticeState.from_json({"tempo_factor": 3}).tempo_factor, 1.0)
        self.assertEqual(s.copy_with(tempo_factor=2).tempo_factor, 2.0)
        self.assertEqual(s.copy_with(tempo_factor=7).tempo_factor, 0.5)
        self.assertNotIn("tempo_factor", PracticeState().to_json())

    def test_list_of_missing_folder_is_empty(self):
        lib = SongLibrary(os.path.join(self.tmp, "never-made"))
        for sort in LibrarySort:
            self.assertEqual(lib.list(sort=sort), [])

    def test_loop_bounds(self):
        self.assertIsNone(PracticeState.from_json({"loop": {"a": -5, "b": 2}}).loop_start)
        self.assertIsNone(PracticeState.from_json({"loop": {"a": 3, "b": 2}}).loop_end)
        ok = PracticeState.from_json({"loop": {"a": 1, "b": 2}})
        self.assertEqual((ok.loop_start, ok.loop_end), (1.0, 2.0))


if __name__ == "__main__":
    unittest.main()
