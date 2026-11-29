"""Library filter and groups (docs/library-groups.md, shared with Maprisma Chords): the on-disk format
(entry.json "style"/"categories", <library>/categories.json), validation, limits, broken files,
delete pruning, filters, grouping, facets, genre mapping, the AI style field and the CLI."""

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from chords.ai.prompts import SONG_LOOKUP_SCHEMA, build_song_lookup_prompt, parse_song_lookup_answer
from chords.cli import run_cli
from chords.engine import EngineLoadResult
from chords.library import (MAX_CATEGORIES, MAX_SONG_CATEGORIES, LibraryCategory, LibraryEntry, LibraryError,
                            LibraryGroupBy, LibrarySort, SongLibrary, SongSource, SourceKind, categories_json_text,
                            filter_by_facets, group_entries, library_facets, normalize_category_color,
                            normalize_category_name, parse_categories_json, valid_category_id)
from chords.paths import ChordsPaths
from chords.settings import SettingsStore
from chords.styles import BUILT_IN_STYLES, normalize_style, style_from_genre

# the exact fixture of docs/library-groups.md (what Maprisma Chords writes and reads)
CATEGORIES_FIXTURE = '{"version": 1, "categories": [{"id": "c-1a2b3c4d5e6f", "name": "Campfire", "color": "#e0a030"}]}'

# an entry.json as Maprisma Chords writes it (JsonEncoder.withIndent('  ')), with the new keys
DART_ENTRY = """{
  "id": "mx1abc-def123",
  "title": "Wonderwall",
  "artist": "Oasis",
  "source": {
    "kind": "paste"
  },
  "added_at": "2026-11-29T12:00:00.000Z",
  "capo": 2,
  "tags": [
    "easy"
  ],
  "favourite": false,
  "notes": "",
  "style": "rock",
  "categories": [
    "c-1a2b3c4d5e6f",
    "c-ffffffffffff"
  ]
}
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-groups-test-")
        self.root = os.path.join(self.tmp, "library")
        self.t = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

        def clock():
            self.t += timedelta(seconds=1)
            return self.t
        self.lib = SongLibrary(self.root, clock=clock)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def song(self, title="Song", artist="", style=None, **kw):
        return self.lib.add(title=title, artist=artist, source=SongSource(kind=SourceKind.paste), style=style, **kw)

    def entry_json(self, eid):
        with open(os.path.join(self.root, eid, "entry.json"), encoding="utf-8") as f:
            return json.load(f)

    def write_fixture(self, text=CATEGORIES_FIXTURE):
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, "categories.json"), "w", encoding="utf-8") as f:
            f.write(text)


class FormatTest(Base):
    def test_fixture_round_trip_and_cross_compat(self):
        self.write_fixture()
        folder = os.path.join(self.root, "mx1abc-def123")
        os.makedirs(folder)
        with open(os.path.join(folder, "entry.json"), "w", encoding="utf-8") as f:
            f.write(DART_ENTRY)
        cats, ok = self.lib.read_categories()
        self.assertTrue(ok)
        self.assertEqual(cats, [LibraryCategory(id="c-1a2b3c4d5e6f", name="Campfire", color="#e0a030")])
        e = self.lib.get("mx1abc-def123")
        self.assertEqual(e.style, "rock")
        # read as written (the unknown id is ignored when shown, pruned on the next write)
        self.assertEqual(e.categories, ("c-1a2b3c4d5e6f", "c-ffffffffffff"))
        groups = group_entries([e], LibraryGroupBy.category, cats)
        self.assertEqual([g.key for g in groups], ["c-1a2b3c4d5e6f"])
        # our file text is the same JSON the fixture is (keys in the same order)
        self.assertEqual(json.loads(categories_json_text(cats)), json.loads(CATEGORIES_FIXTURE))
        self.assertEqual(list(json.loads(categories_json_text(cats))["categories"][0]), ["id", "name", "color"])
        # any write of the entry keeps style + known categories and drops the unknown id
        self.lib.set_favourite(e.id, True)
        data = self.entry_json(e.id)
        self.assertEqual(data["style"], "rock")
        self.assertEqual(data["categories"], ["c-1a2b3c4d5e6f"])
        self.assertEqual(data["capo"], 2)
        self.assertEqual(data["tags"], ["easy"])
        # an entry written here reads back the same (and has no keys without values)
        plain = self.song("Plain")
        self.assertNotIn("style", self.entry_json(plain.id))
        self.assertNotIn("categories", self.entry_json(plain.id))
        again = LibraryEntry.from_json(e.to_json())
        self.assertEqual((again.style, again.categories), (e.style, e.categories))

    def test_written_categories_file_is_private_and_parsed_by_the_shared_rules(self):
        c = self.lib.add_category("  Campfire ", color="#E0A030")
        self.assertTrue(valid_category_id(c.id))
        self.assertEqual((c.name, c.color), ("Campfire", "#e0a030"))
        path = self.lib.categories_file
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"version": 1, "categories": [{"id": c.id, "name": "Campfire", "color": "#e0a030"}]})
        self.assertEqual(self.lib.add_category("Easy").color, None)
        with open(path, encoding="utf-8") as f:
            self.assertIsNone(json.load(f)["categories"][1]["color"])

    def test_broken_values_in_entry_read_as_none(self):
        e = self.song("X")
        data = self.entry_json(e.id)
        data["style"] = 42
        data["categories"] = "c-1a2b3c4d5e6f"
        with open(os.path.join(self.root, e.id, "entry.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
        e2 = self.lib.get(e.id)
        self.assertIsNotNone(e2)
        self.assertEqual((e2.style, e2.categories), (None, ()))
        data["style"] = "x" * 41
        data["categories"] = ["bad", "c-1a2b3c4d5e6f", "c-1a2b3c4d5e6f", 7] + [f"c-{i:012x}" for i in range(30)]
        with open(os.path.join(self.root, e.id, "entry.json"), "w", encoding="utf-8") as f:
            json.dump(data, f)
        e3 = self.lib.get(e.id)
        self.assertIsNone(e3.style)
        self.assertEqual(len(e3.categories), MAX_SONG_CATEGORIES)
        self.assertEqual(e3.categories[0], "c-1a2b3c4d5e6f")


class ValidationTest(Base):
    def test_names_ids_and_colours(self):
        self.assertEqual(normalize_category_name("  Easy "), "Easy")
        for bad in ("", "   ", "x" * 41, "a\nb", "tab\there", " ", None, 5):
            self.assertIsNone(normalize_category_name(bad), repr(bad))
        self.assertEqual(normalize_category_name("x" * 40), "x" * 40)
        for good in ("c-1a2b3c4d5e6f", "c-000000000000"):
            self.assertTrue(valid_category_id(good))
        for bad in ("c-1A2B3C4D5E6F", "c-1a2b3c4d5e6", "x-1a2b3c4d5e6f", "c-1a2b3c4d5e6fa", "", None):
            self.assertFalse(valid_category_id(bad), repr(bad))
        self.assertEqual(normalize_category_color("#ABCDEF"), "#abcdef")
        self.assertIsNone(normalize_category_color(None))
        for bad in ("abcdef", "#abc", "#gggggg", "red", 5):
            with self.assertRaises(LibraryError) as cm:
                normalize_category_color(bad)
            self.assertEqual(cm.exception.code, "invalid_color")

    def test_add_rename_refuse_bad_and_duplicate_names(self):
        c = self.lib.add_category("Campfire")
        with self.assertRaises(LibraryError) as cm:
            self.lib.add_category("campFIRE")
        self.assertEqual(cm.exception.code, "category_exists")
        with self.assertRaises(LibraryError) as cm:
            self.lib.add_category(" ")
        self.assertEqual(cm.exception.code, "invalid_category_name")
        other = self.lib.add_category("Wedding")
        with self.assertRaises(LibraryError) as cm:
            self.lib.rename_category(other.id, "CAMPFIRE")
        self.assertEqual(cm.exception.code, "category_exists")
        # renaming to itself in another case is fine
        self.assertEqual(self.lib.rename_category("campfire", "CampFire").name, "CampFire")
        self.assertEqual(self.lib.find_category(c.id).name, "CampFire")
        with self.assertRaises(LibraryError) as cm:
            self.lib.rename_category("nope", "X")
        self.assertEqual(cm.exception.code, "category_not_found")
        self.assertEqual(self.lib.set_category_color("wedding", "#4F86E0").color, "#4f86e0")
        self.assertIsNone(self.lib.set_category_color("wedding", None).color)

    def test_limits(self):
        cats = [LibraryCategory(id=f"c-{i:012x}", name=f"Cat {i}") for i in range(MAX_CATEGORIES)]
        self.write_fixture(categories_json_text(cats))
        with self.assertRaises(LibraryError) as cm:
            self.lib.add_category("One more")
        self.assertEqual(cm.exception.code, "too_many_categories")
        # a longer file is cut at the limit
        self.write_fixture(categories_json_text(cats + [LibraryCategory(id="c-ffffffffffff", name="Over")]))
        self.assertEqual(len(self.lib.categories()), MAX_CATEGORIES)
        e = self.song("X")
        with self.assertRaises(LibraryError) as cm:
            self.lib.set_categories(e.id, [c.id for c in cats[:MAX_SONG_CATEGORIES + 1]])
        self.assertEqual(cm.exception.code, "too_many_categories")
        done = self.lib.set_categories(e.id, [c.id for c in cats[:MAX_SONG_CATEGORIES]] + [cats[0].id])
        self.assertEqual(len(done.categories), MAX_SONG_CATEGORIES)
        with self.assertRaises(LibraryError) as cm:
            self.lib.set_categories(e.id, ["c-ffffffffffff"])
        self.assertEqual(cm.exception.code, "category_not_found")

    def test_parse_skips_bad_items_and_refuses_bad_files(self):
        text = json.dumps({"version": 1, "categories": [
            {"id": "c-1a2b3c4d5e6f", "name": "Campfire", "color": "#E0A030"},
            {"id": "c-1a2b3c4d5e6f", "name": "Same id"},
            {"id": "c-222222222222", "name": "campfire"},
            {"id": "bad", "name": "Bad id"},
            {"id": "c-333333333333", "name": "Bad colour", "color": "red"},
            {"id": "c-444444444444", "name": ""},
            "not an object",
            {"id": "c-555555555555", "name": "Fine", "extra": 1},
        ]})
        cats = parse_categories_json(text)
        self.assertEqual([(c.id, c.name, c.color) for c in cats],
                         [("c-1a2b3c4d5e6f", "Campfire", "#e0a030"), ("c-555555555555", "Fine", None)])
        for bad in ("[]", '{"version": 2, "categories": []}', '{"version": 1}', "{", '{"categories": {}}',
                    '{"version": 1, "categories": [], "x": NaN}'):
            with self.assertRaises(ValueError, msg=bad):
                parse_categories_json(bad)
        self.assertEqual(parse_categories_json('{"categories": []}'), [])

    def test_broken_file_reads_as_none_and_is_left_alone(self):
        e = self.song("X")
        self.write_fixture()
        self.lib.set_categories(e.id, ["c-1a2b3c4d5e6f"])
        self.write_fixture("{ not json")
        self.assertEqual(self.lib.read_categories(), ([], False))
        # a song write neither prunes its ids nor touches the broken file
        self.lib.set_favourite(e.id, True)
        self.assertEqual(self.entry_json(e.id)["categories"], ["c-1a2b3c4d5e6f"])
        with open(self.lib.categories_file, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{ not json")
        # the user changing the categories writes a good file again
        self.lib.add_category("Fresh")
        self.assertTrue(self.lib.read_categories()[1])

    def test_symlinked_or_huge_file_is_broken(self):
        real = os.path.join(self.tmp, "elsewhere.json")
        with open(real, "w", encoding="utf-8") as f:
            f.write(CATEGORIES_FIXTURE)
        os.makedirs(self.root, exist_ok=True)
        os.symlink(real, self.lib.categories_file)
        self.assertEqual(self.lib.read_categories(), ([], False))
        # a write replaces the link itself, never the file it points to
        self.lib.add_category("Mine")
        self.assertFalse(os.path.islink(self.lib.categories_file))
        with open(real, encoding="utf-8") as f:
            self.assertEqual(f.read(), CATEGORIES_FIXTURE)
        os.unlink(self.lib.categories_file)
        self.write_fixture('{"version": 1, "categories": [], "pad": "' + "x" * (300 * 1024) + '"}')
        self.assertEqual(self.lib.read_categories(), ([], False))
        os.unlink(self.lib.categories_file)
        self.assertEqual(self.lib.read_categories(), ([], True))

    def test_categories_file_is_no_entry(self):
        self.lib.add_category("Campfire")
        self.song("X")
        self.assertEqual([e.title for e in self.lib.list()], ["X"])


class DeleteAndMoveTest(Base):
    def test_delete_prunes_every_song_in_one_pass(self):
        a, b = self.lib.add_category("A"), self.lib.add_category("B")
        s1, s2, s3 = self.song("1"), self.song("2"), self.song("3")
        self.lib.set_categories(s1.id, [a.id, b.id])
        self.lib.set_categories(s2.id, [a.id])
        self.lib.set_categories(s3.id, [b.id])
        self.assertEqual(self.lib.category_song_count(a.id), 2)
        self.assertEqual(self.lib.delete_category("a"), 2)
        self.assertEqual([c.id for c in self.lib.categories()], [b.id])
        self.assertEqual(self.entry_json(s1.id)["categories"], [b.id])
        self.assertNotIn("categories", self.entry_json(s2.id))
        self.assertEqual(self.entry_json(s3.id)["categories"], [b.id])
        with self.assertRaises(LibraryError):
            self.lib.delete_category(a.id)

    def test_move_is_clamped(self):
        a, b, c = (self.lib.add_category(n) for n in "ABC")
        self.assertEqual([x.name for x in self.lib.move_category(c.id, -1)], ["A", "C", "B"])
        self.assertEqual([x.name for x in self.lib.move_category("a", -1)], ["A", "C", "B"])
        self.assertEqual([x.name for x in self.lib.move_category("a", 9)], ["C", "B", "A"])
        self.assertEqual([x.name for x in self.lib.categories()], ["C", "B", "A"])


class StyleTest(Base):
    def test_normalize_style(self):
        self.assertEqual(normalize_style("rock"), "rock")
        self.assertEqual(normalize_style(" ROCK "), "rock")
        self.assertEqual(normalize_style("Soul / R&B"), "soul")
        self.assertEqual(normalize_style("singer-songwriter"), "singer_songwriter")
        self.assertEqual(normalize_style("Sea shanty"), "Sea shanty")
        for bad in ("", "  ", "x" * 41, "a\x00b", "line\nbreak", None, 3):
            self.assertIsNone(normalize_style(bad), repr(bad))
        self.assertEqual(len(BUILT_IN_STYLES), 20)

    def test_genre_mapping(self):
        cases = {
            "Rock": "rock", "Hard Rock": "rock", "hard-rock": "rock", "R&B": "soul", "Soul": "soul", "RnB": "soul",
            "Rhythm & Blues": "soul", "Hip-Hop": "hiphop", "Rock; Pop": "rock", "Weird, Pop": "pop",
            "Thrash Metal Rock": "metal", "Bossa Nova": "latin", "Singer/Songwriter": "singer_songwriter",
            "Children's Music": "children", "Deep House Mix": "electronic", "Kinderlieder": "children",
            "Polka": "Polka", "  Sea Shanty Pirates ": "Sea Shanty Pirates", "(17)": None, "17": None, "": None,
            " ; ": None, "x" * 50: None, None: None,
        }
        for genre, want in cases.items():
            self.assertEqual(style_from_genre(genre), want, repr(genre))

    def test_set_style(self):
        e = self.song("X", style="Folk")
        self.assertEqual(e.style, "folk")
        self.assertEqual(self.lib.set_style(e.id, "Sea shanty").style, "Sea shanty")
        self.assertEqual(self.entry_json(e.id)["style"], "Sea shanty")
        self.assertIsNone(self.lib.set_style(e.id, None).style)
        self.assertNotIn("style", self.entry_json(e.id))
        self.assertIsNone(self.lib.set_style(e.id, "  ").style)
        with self.assertRaises(LibraryError) as cm:
            self.lib.set_style(e.id, "x" * 41)
        self.assertEqual(cm.exception.code, "invalid_style")


class FilterGroupTest(Base):
    def fill(self):
        self.camp = self.lib.add_category("Campfire")
        self.wed = self.lib.add_category("Wedding")
        self.a = self.song("Yesterday", "The Beatles", "pop", tags=("easy",))
        self.b = self.song("Let it be", " the beatles ", "rock")
        self.c = self.song("Wonderwall", "Oasis", "Rock")
        self.d = self.song("Untitled jam", "", None)
        self.e = self.song("Shanty", "Crew", "Sea shanty")
        self.lib.set_categories(self.a.id, [self.camp.id, self.wed.id])
        self.lib.set_categories(self.c.id, [self.camp.id])
        self.lib.set_categories(self.e.id, [self.wed.id])
        return self.lib.list(sort=LibrarySort.title_asc)

    def test_filters_combine_with_search_and_chips(self):
        self.fill()
        titles = lambda es: sorted(e.title for e in es)  # noqa: E731
        self.assertEqual(titles(self.lib.list(artist="THE BEATLES")), ["Let it be", "Yesterday"])
        self.assertEqual(titles(self.lib.list(style="ROCK")), ["Let it be", "Wonderwall"])
        self.assertEqual(titles(self.lib.list(style="sea SHANTY")), ["Shanty"])
        self.assertEqual(titles(self.lib.list(category=self.camp.id)), ["Wonderwall", "Yesterday"])
        self.assertEqual(titles(self.lib.list(artist="the beatles", category=self.camp.id)), ["Yesterday"])
        self.assertEqual(titles(self.lib.list(artist="the beatles", search="let")), ["Let it be"])
        self.assertEqual(titles(self.lib.list(category=self.camp.id, tag="EASY")), ["Yesterday"])
        self.assertEqual(titles(self.lib.list(style="rock", search="zzz")), [])
        self.assertEqual(len(filter_by_facets(self.lib.list(), artist="", style="  ", category="")), 5)

    def test_grouping(self):
        entries = self.fill()
        cats = self.lib.categories()
        by_artist = group_entries(entries, LibraryGroupBy.artist, cats)
        self.assertEqual([(g.key, g.name, len(g.entries)) for g in by_artist],
                         [("crew", "Crew", 1), ("oasis", "Oasis", 1), ("the beatles", "The Beatles", 2), ("", "", 1)])
        self.assertTrue(by_artist[-1].is_none)
        self.assertEqual(by_artist[-1].collapse_key, "artist:")
        self.assertEqual(by_artist[2].collapse_key, "artist:the beatles")
        # within a group the list's own order stays (title A–Z here)
        self.assertEqual([e.title for e in by_artist[2].entries], ["Let it be", "Yesterday"])
        by_style = group_entries(entries, LibraryGroupBy.style, cats,
                                 sort_name=lambda g: {"rock": "Zeta", "pop": "Alpha"}.get(g.key, g.name))
        self.assertEqual([g.key for g in by_style], ["pop", "sea shanty", "rock", ""])
        by_cat = group_entries(entries, LibraryGroupBy.category, cats)
        self.assertEqual([(g.name, sorted(e.title for e in g.entries)) for g in by_cat],
                         [("Campfire", ["Wonderwall", "Yesterday"]), ("Wedding", ["Shanty", "Yesterday"]),
                          ("", ["Let it be", "Untitled jam"])])
        self.assertEqual(by_cat[0].category, cats[0])
        # the categories' order is the cards' order; empty ones are not shown
        self.lib.move_category(self.wed.id, -1)
        self.lib.add_category("Empty")
        order = group_entries(self.lib.list(), LibraryGroupBy.category, self.lib.categories())
        self.assertEqual([g.name for g in order], ["Wedding", "Campfire", ""])
        self.assertEqual(group_entries(entries, LibraryGroupBy.none)[0].entries, tuple(entries))
        self.assertEqual(LibraryGroupBy.parse("bogus"), LibraryGroupBy.none)
        self.assertEqual(by_cat[0].to_json()["count"], 2)

    def test_shown_spelling_is_the_most_used_one(self):
        self.fill()
        self.song("Help", "THE BEATLES")
        self.song("Something", "THE BEATLES")
        entries = self.lib.list()
        self.assertEqual(library_facets(entries)["artists"][-1].name, "THE BEATLES")
        group = group_entries(entries, LibraryGroupBy.artist)[2]
        self.assertEqual((group.key, group.name, len(group.entries)), ("the beatles", "THE BEATLES", 4))
        # whatever order the songs come in
        self.assertEqual(group_entries(list(reversed(entries)), LibraryGroupBy.artist)[2].name, "THE BEATLES")

    def test_facets(self):
        entries = self.fill()
        f = library_facets(entries, self.lib.categories())
        self.assertEqual([(x.key, x.name, x.count) for x in f["artists"]],
                         [("crew", "Crew", 1), ("oasis", "Oasis", 1), ("the beatles", "The Beatles", 2)])
        self.assertEqual([(x.key, x.count) for x in f["styles"]], [("pop", 1), ("rock", 2), ("sea shanty", 1)])
        self.assertEqual([(x.name, x.count) for x in f["categories"]], [("Campfire", 2), ("Wedding", 2)])


class AiStyleTest(unittest.TestCase):
    def answer(self, style):
        obj = {"key": "G", "capo": 0, "tempo": 96, "sections": [{"name": "Verse", "bars": ["G", "D"]}]}
        if style is not ...:
            obj["style"] = style
        return parse_song_lookup_answer(json.dumps(obj))

    def test_style_is_optional_and_closed(self):
        self.assertEqual(self.answer("folk").style, "folk")
        self.assertEqual(self.answer(" Rock ").style, "rock")
        self.assertIsNone(self.answer(...).style)
        self.assertIsNone(self.answer(None).style)
        self.assertIsNone(self.answer("bossa nova").style)    # not in the list: dropped, the answer stays
        self.assertIsNone(self.answer(5).style)
        self.assertEqual(self.answer("jazz").to_json()["style"], "jazz")
        self.assertNotIn("style", self.answer(...).to_json())

    def test_prompt_and_schema(self):
        prompt = build_song_lookup_prompt("Wonderwall", "Oasis")
        self.assertIn('"style":"folk"', prompt)
        self.assertIn(", ".join(BUILT_IN_STYLES), prompt)
        self.assertIn("style", SONG_LOOKUP_SCHEMA["required"])
        self.assertEqual(SONG_LOOKUP_SCHEMA["properties"]["style"]["enum"], [*BUILT_IN_STYLES, None])


class EngineGenreTest(unittest.TestCase):
    def test_load_reply_genre_is_optional_and_capped(self):
        base = {"duration": 3.0, "sample_rate": 44100, "audio_path": "/x/a.mp3"}
        self.assertIsNone(EngineLoadResult.from_json(base).genre)
        self.assertEqual(EngineLoadResult.from_json({**base, "genre": " Hard Rock "}).genre, "Hard Rock")
        self.assertEqual(len(EngineLoadResult.from_json({**base, "genre": "y" * 200}).genre), 80)
        for odd in ("   ", 5, None, ["Rock"]):
            self.assertIsNone(EngineLoadResult.from_json({**base, "genre": odd}).genre)
        r = EngineLoadResult(duration=1.0, sample_rate=8000, audio_path="/a", genre="Folk")
        self.assertEqual(r.to_json()["genre"], "Folk")
        self.assertNotIn("genre", EngineLoadResult(duration=1.0, sample_rate=8000, audio_path="/a").to_json())


class SettingsTest(unittest.TestCase):
    def test_new_keys(self):
        v = SettingsStore.valid
        for g in ("none", "artist", "style", "category"):
            self.assertTrue(v("library_group", g))
        self.assertFalse(v("library_group", "tags"))
        self.assertTrue(v("library_filter_artist", ""))
        self.assertTrue(v("library_filter_style", "sea shanty"))
        self.assertFalse(v("library_filter_category", None))
        self.assertFalse(v("library_filter_artist", "x" * 201))
        self.assertFalse(v("library_filter_artist", "a\x00"))
        self.assertTrue(v("library_collapsed_groups", ["artist:the beatles", "style:"]))
        self.assertFalse(v("library_collapsed_groups", ["x"] * 501))
        self.assertFalse(v("library_collapsed_groups", [5]))
        self.assertFalse(v("library_collapsed_groups", "artist:x"))


class CliGroupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-cli-groups-")
        self.paths = ChordsPaths(home=self.tmp, config=os.path.join(self.tmp, "config"),
                                 data=os.path.join(self.tmp, "data"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args):
        buf = io.StringIO()
        code = run_cli(list(args), stdout=buf, paths=self.paths)
        return code, json.loads(buf.getvalue())

    def test_commands(self):
        code, j = self.cli("library", "category", "add", "Camp", "fire", "--color", "#E0A030")
        self.assertEqual(code, 0, j)
        camp = j["category"]
        self.assertEqual((camp["name"], camp["color"]), ("Camp fire", "#e0a030"))
        code, j = self.cli("library", "category", "add", "Wedding")
        wed = j["category"]
        self.assertIsNone(wed["color"])
        self.assertEqual(self.cli("library", "category", "add", "wedding")[1]["error"], "category_exists")
        ids = []
        for title, artist in (("One", "Oasis"), ("Two", "oasis"), ("Three", "")):
            code, j = self.cli("library", "add", "--title", title, "--artist", artist)
            ids.append(j["entry"]["id"])
        code, j = self.cli("library", "style", ids[0], "Rock")
        self.assertEqual(j["entry"]["style"], "rock")
        code, j = self.cli("library", "style", ids[2], "Sea", "shanty")
        self.assertEqual(j["entry"]["style"], "Sea shanty")
        code, j = self.cli("library", "categories", ids[0], "camp fire", wed["id"])
        self.assertEqual(j["entry"]["categories"], [camp["id"], wed["id"]])
        code, j = self.cli("library", "categories", ids[1], "Wedding")
        self.assertEqual(code, 0)
        self.assertEqual(self.cli("library", "categories", ids[1], "nope")[1]["error"], "category_not_found")
        code, j = self.cli("library", "list", "--artist", "OASIS", "--group", "category")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(e["title"] for e in j["entries"]), ["One", "Two"])
        self.assertEqual(j["group"], "category")
        self.assertEqual([(g["name"], g["count"]) for g in j["groups"]], [("Camp fire", 1), ("Wedding", 2)])
        code, j = self.cli("library", "list", "--category", "camp fire")
        self.assertEqual([e["title"] for e in j["entries"]], ["One"])
        code, j = self.cli("library", "list", "--style", "rock", "--group", "style")
        self.assertEqual([g["key"] for g in j["groups"]], ["rock"])
        code, j = self.cli("library", "list", "--group", "artist")
        self.assertEqual([(g["key"], g["count"]) for g in j["groups"]], [("oasis", 2), ("", 1)])
        self.assertEqual(self.cli("library", "list", "--group", "tags")[0], 2)
        self.assertEqual(self.cli("library", "list", "--category", "nope")[1]["error"], "category_not_found")
        code, j = self.cli("library", "category", "list")
        self.assertEqual([(c["name"], c["songs"]) for c in j["categories"]], [("Camp fire", 1), ("Wedding", 2)])
        self.assertNotIn("broken", j)
        code, j = self.cli("library", "category", "rename", "camp fire", "Campfire")
        self.assertEqual(j["category"]["name"], "Campfire")
        code, j = self.cli("library", "category", "color", "Campfire", "none")
        self.assertIsNone(j["category"]["color"])
        code, j = self.cli("library", "category", "colour", "Campfire", "#4F86E0")
        self.assertEqual(j["category"]["color"], "#4f86e0")
        self.assertEqual(self.cli("library", "category", "color", "Campfire", "blue")[1]["error"], "invalid_color")
        code, j = self.cli("library", "category", "delete", "Wedding")
        self.assertEqual((j["deleted"], j["songs"]), (wed["id"], 2))
        code, j = self.cli("library", "categories", ids[0], "none")
        self.assertNotIn("categories", j["entry"])
        code, j = self.cli("library", "style", ids[0], "none")
        self.assertNotIn("style", j["entry"])
        self.assertEqual(self.cli("library", "category", "bogus")[0], 2)
        self.assertEqual(self.cli("library", "style", ids[0])[0], 2)
        # a broken file is reported, not repaired
        with open(os.path.join(self.paths.library_dir, "categories.json"), "w", encoding="utf-8") as f:
            f.write("oops")
        code, j = self.cli("library", "category", "list")
        self.assertEqual((j["categories"], j.get("broken")), ([], True))


if __name__ == "__main__":
    unittest.main()
