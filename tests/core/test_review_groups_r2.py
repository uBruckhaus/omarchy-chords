"""Fix round 2 of the 1.2.0 library-groups review (agy on 82a7d5b): one-scan category counts for
``library category list`` (M3), the collapsed-groups setting check shared with the window (M4), and
every mutator returning the entry as written (categories that are gone pruned, L6)."""

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from chords.cli import run_cli
from chords.library import SongLibrary, SongSource, SourceKind
from chords.paths import ChordsPaths
from chords.settings import SettingsStore, valid_collapsed_group_key

STALE = "c-ffffffffffff"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-groups-r2-")
        self.root = os.path.join(self.tmp, "library")
        self.t = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

        def clock():
            self.t += timedelta(seconds=1)
            return self.t
        self.lib = SongLibrary(self.root, clock=clock)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def song(self, title="Song"):
        return self.lib.add(title=title, source=SongSource(kind=SourceKind.paste))


class CategoryCountsTest(Base):
    def test_counts_in_one_scan(self):
        a, b, c = (self.lib.add_category(n) for n in "ABC")
        s = [self.song(str(i)) for i in range(4)]
        self.lib.set_categories(s[0].id, [a.id, b.id])
        self.lib.set_categories(s[1].id, [a.id])
        self.lib.set_categories(s[2].id, [b.id])
        scans = []
        real = self.lib._all_entries
        self.lib._all_entries = lambda root: (scans.append(root), real(root))[1]
        counts = self.lib.category_song_counts()
        self.assertEqual(len(scans), 1)
        self.assertEqual(counts, {a.id: 2, b.id: 2})
        self.assertNotIn(c.id, counts)
        self.assertEqual(self.lib.category_song_count(a.id), counts[a.id])

    def test_cli_category_list_scans_the_library_once(self):
        paths = ChordsPaths(home=self.tmp, config=os.path.join(self.tmp, "config"), data=os.path.join(self.tmp, "data"))
        lib = SongLibrary(paths.library_dir)
        cats = [lib.add_category(f"Cat {i}") for i in range(30)]
        for i in range(5):
            e = lib.add(title=f"S{i}", source=SongSource(kind=SourceKind.paste))
            lib.set_categories(e.id, [cats[i].id, cats[0].id])
        scans = []
        real = SongLibrary._all_entries

        def counting(self_, root):
            scans.append(root)
            return real(self_, root)
        SongLibrary._all_entries = counting
        try:
            buf = io.StringIO()
            self.assertEqual(run_cli(["library", "category", "list"], stdout=buf, paths=paths), 0)
        finally:
            SongLibrary._all_entries = real
        self.assertEqual(len(scans), 1)                         # not one scan per category
        songs = {c["name"]: c["songs"] for c in json.loads(buf.getvalue())["categories"]}
        self.assertEqual(songs["Cat 0"], 5)
        self.assertEqual(songs["Cat 1"], 1)
        self.assertEqual(songs["Cat 29"], 0)
        self.assertEqual(len(songs), 30)


class CollapsedKeyTest(unittest.TestCase):
    def test_the_predicate_is_the_settings_check(self):
        for good in ("artist:crew", "x", "category:c-1a2b3c4d5e6f", "a" * 300):
            self.assertTrue(valid_collapsed_group_key(good), good)
        for bad in ("", "artist:band\ta", "artist:line\nbreak", "a" * 301, None, 3):
            self.assertFalse(valid_collapsed_group_key(bad), repr(bad))
        tmp = tempfile.mkdtemp(prefix="chords-groups-r2-settings-")
        try:
            store = SettingsStore(os.path.join(tmp, "settings.json"))
            with self.assertRaises(ValueError):
                store.set("library_collapsed_groups", ["artist:crew", "artist:band\ta"])
            store.set("library_collapsed_groups", ["artist:crew"])
            self.assertEqual(store.read()["library_collapsed_groups"], ["artist:crew"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MutatorsReturnPrunedTest(Base):
    def stale_song(self, title="Song"):
        """A song whose entry.json still names a category that is gone (e.g. deleted by the other app)."""
        a = self.lib.categories()[0] if self.lib.categories() else self.lib.add_category("A")
        e = self.song(title)
        self.lib._write_entry(e.copy_with(categories=(a.id, STALE)), known_categories={a.id, STALE})
        with open(os.path.join(self.root, e.id, "entry.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["categories"], [a.id, STALE])
        return e.id, a.id

    def test_every_mutator_returns_what_it_wrote(self):
        calls = {
            "rename": lambda i: self.lib.rename(i, title="New", artist="Band"),
            "set_notes": lambda i: self.lib.set_notes(i, "notes"),
            "set_tags": lambda i: self.lib.set_tags(i, ["easy"]),
            "add_tag": lambda i: self.lib.add_tag(i, "x"),
            "set_favourite": lambda i: self.lib.set_favourite(i, True),
            "toggle_favourite": lambda i: self.lib.toggle_favourite(i),
            "mark_played": lambda i: self.lib.mark_played(i),
            "remove_audio": lambda i: self.lib.remove_audio(i),
        }
        for name, call in calls.items():
            with self.subTest(name):
                eid, keep = self.stale_song(name)
                returned = call(eid)
                self.assertEqual(returned.categories, (keep,), name)
                self.assertEqual(self.lib.get(eid).categories, (keep,), name)

    def test_attach_audio_and_undo_delete(self):
        eid, keep = self.stale_song("audio")
        with open(os.path.join(self.root, eid, "audio.mp3"), "wb") as f:
            f.write(b"ID3" + b"\0" * 64)
        self.assertEqual(self.lib.attach_audio_file(eid, "audio.mp3").categories, (keep,))
        eid, keep = self.stale_song("trash")
        self.lib.delete(eid)
        self.assertEqual(self.lib.undo_delete(eid).categories, (keep,))
        self.assertEqual(self.lib.get(eid).categories, (keep,))

    def test_cli_undo_prints_the_pruned_categories(self):
        paths = ChordsPaths(home=self.tmp, config=os.path.join(self.tmp, "config"), data=os.path.join(self.tmp, "data"))
        lib = SongLibrary(paths.library_dir)
        a, b = lib.add_category("A"), lib.add_category("B")
        e = lib.add(title="S", source=SongSource(kind=SourceKind.paste))
        lib.set_categories(e.id, [a.id, b.id])
        lib.delete(e.id)
        lib.delete_category(b.id)                        # the trashed song still names it
        buf = io.StringIO()
        self.assertEqual(run_cli(["library", "undo", e.id], stdout=buf, paths=paths), 0)
        self.assertEqual(json.loads(buf.getvalue())["entry"]["categories"], [a.id])


if __name__ == "__main__":
    unittest.main()
