"""Library filter and groups in the window (docs/library-groups.md): the model (genre → style on import,
AI style, remembered filters, grouping, collapsed cards, categories) without a display, and the Library
page offscreen on a private gtk4-broadwayd (drop-downs, group cards, a card's own scroll, the dialogs,
a 1 000-song library)."""
from __future__ import annotations

import asyncio
import os
import time
import unittest
import warnings
from pathlib import Path

from tests.ui_shell.helpers import FakeAi, FakeEngine, TempHome, broadway_display, make_services


def add_songs(lib, n, artist=lambda i: f"Artist {i % 7}", style=lambda i: None):
    from chords.library import SongSource, SourceKind
    out = []
    for i in range(n):
        out.append(lib.add(title=f"Song {i:04d}", artist=artist(i), source=SongSource(kind=SourceKind.paste),
                           style=style(i)))
    return out


def run(coro):
    """A plain asyncio loop (also while a GLib policy is set by a window test)."""
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(coro)


class ModelGroupsTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self, engine=None, ai=None):
        from ui.model import ChordsModel
        self.services = make_services(engine, ai)
        m = ChordsModel(self.services)
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        return m

    def test_genre_tag_becomes_the_style_on_import(self):
        async def go():
            engine = FakeEngine()
            engine.genre = "Hard Rock"
            m = self.model(engine)
            p = Path(self.home.dir) / "song.mp3"
            p.write_bytes(b"ID3" + b"\0" * 128)
            await m.import_file(str(p))
            self.assertEqual(m.all_entries[0].style, "rock")
            engine.genre = "Polka"
            q = Path(self.home.dir) / "two.mp3"
            q.write_bytes(b"ID3" + b"\0" * 128)
            await m.import_file(str(q))
            self.assertEqual(sorted(e.style for e in m.all_entries), ["Polka", "rock"])
            engine.genre = None
            r = Path(self.home.dir) / "three.mp3"
            r.write_bytes(b"ID3" + b"\0" * 128)
            await m.import_file(str(r))
            self.assertEqual(sum(1 for e in m.all_entries if e.style is None), 1)
            m.dispose()
        run(go())

    def test_ai_song_gets_the_ai_style(self):
        async def go():
            ai = FakeAi()
            ai.style = "folk"
            m = self.model(ai=ai)
            m.ai_helpers = [{"id": "claude", "name": "Claude", "ready": True}]
            m.services.settings.set("ai_enabled", True)
            await m.ask_ai_for_song("Wonderwall - Oasis")
            await asyncio.sleep(0)
            self.assertEqual([e.style for e in m.all_entries], ["folk"])
            m.dispose()
        run(go())

    def test_filters_groups_and_collapsed_are_remembered(self):
        m = self.model()
        lib = m.library
        camp = lib.add_category("Campfire")
        songs = add_songs(lib, 6, artist=lambda i: ["Oasis", "oasis", "", "Crew", "Oasis", "Crew"][i],
                          style=lambda i: ["rock", None, "folk", "Rock", "Sea shanty", None][i])
        lib.set_categories(songs[0].id, [camp.id])
        lib.set_categories(songs[3].id, [camp.id])
        m.refresh()
        self.assertEqual([(f.name, f.count) for f in m.facets["artists"]], [("Crew", 2), ("Oasis", 3)])
        m.set_library_filter(artist="OASIS")
        self.assertEqual(len(m.entries), 3)
        m.set_library_filter(style="rock")
        self.assertEqual([e.title for e in m.entries], ["Song 0000"])
        m.set_query("zzz")
        self.assertEqual(m.entries, [])
        self.assertTrue(m.filtering)
        m.set_query("")
        m.set_library_filter(artist="", style="")
        m.set_library_filter(category=camp.id)
        self.assertEqual(sorted(e.title for e in m.entries), ["Song 0000", "Song 0003"])
        m.set_filter(tag="none-such")
        s = m.services.settings.read()
        self.assertEqual((s["library_filter_artist"], s["library_filter_style"], s["library_filter_category"]),
                         ("", "", camp.id))
        m.set_filter(clear_tag=True)
        m.set_group_by("artist")
        self.assertEqual(m.services.settings.read()["library_group"], "artist")
        self.assertEqual([g.name for g in m.groups], ["Crew", "Oasis"])
        m.set_library_filter(category="")
        self.assertEqual([g.name for g in m.groups], ["Crew", "Oasis", ""])
        m.set_group_collapsed(m.groups[0], True)
        m.set_group_collapsed("artist:" + "x" * 400, True)     # too long to keep: this session only
        self.assertTrue(m.is_group_collapsed(m.groups[0]))
        self.assertEqual(m.services.settings.read()["library_collapsed_groups"], ["artist:crew"])
        # a new model (the next start) has them back
        from ui.model import ChordsModel
        m2 = ChordsModel(m.services)
        self.assertEqual(m2.group_by.value, "artist")
        self.assertTrue(m2.is_group_collapsed(m2.groups[0]))
        # a remembered value no song has any more is cleared (and saved cleared)
        m2.set_library_filter(category=camp.id)
        run(m2.delete_category.coroutine(m2, camp.id))
        self.assertEqual(m2.filter_category, "")
        self.assertEqual(m2.services.settings.read()["library_filter_category"], "")
        self.assertEqual(len(m2.entries), 6)

    def test_collapsed_list_keeps_the_newest_500(self):
        m = self.model()
        for i in range(505):
            m.set_group_collapsed(f"artist:a{i}", True)
        kept = m.services.settings.read()["library_collapsed_groups"]
        self.assertEqual(len(kept), 500)
        self.assertEqual(kept[0], "artist:a5")
        m.set_group_collapsed("artist:a504", False)
        self.assertNotIn("artist:a504", m.services.settings.read()["library_collapsed_groups"])

    def test_category_changes_through_the_model(self):
        m = self.model()
        e = add_songs(m.library, 1)[0]
        a = m.add_category("Campfire")
        self.assertIsNone(m.add_category("campfire"))
        self.assertIn("already", self.notices[-1].text)
        b = m.add_category("Wedding", "#4f86e0")
        m.set_categories(e.id, [a.id, b.id])
        self.assertEqual(m.category_song_count(a.id), 1)
        m.move_category(b.id, -1)
        self.assertEqual([c.name for c in m.categories], ["Wedding", "Campfire"])
        self.assertTrue(m.rename_category(a.id, "Camp"))
        m.set_category_color(a.id, "#e0a030")
        self.assertEqual(m.category_by_id(a.id).color, "#e0a030")
        self.assertEqual(run(m.delete_category.coroutine(m, a.id)), 1)
        self.assertEqual(m.all_entries[0].categories, (b.id,))
        m.set_style(e.id, "Sea shanty")
        self.assertEqual(m.all_entries[0].style, "Sea shanty")
        m.set_style(e.id, "x" * 41)
        self.assertIn("1 to 40", self.notices[-1].text)


def count_children(box) -> int:
    n, c = 0, box.get_first_child()
    while c is not None:
        n += 1
        c = c.get_next_sibling()
    return n


DISPLAY = broadway_display()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class LibraryPageGroupsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["CHORDS_OFFSCREEN"] = "1"
        os.environ["CHORDS_NO_ANIMATION"] = "1"
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk  # noqa: F401
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from gi.events import GLibEventLoopPolicy
            asyncio.set_event_loop_policy(GLibEventLoopPolicy())

    @classmethod
    def tearDownClass(cls):
        # later test modules use asyncio.run(): no GLib policy left behind
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(None)
        os.environ.pop("CHORDS_OFFSCREEN", None)

    def setUp(self):
        self.home_dir = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home_dir.__exit__(None, None, None)

    def run_app(self, check, prepare=None, timeout=60):
        from gi.repository import GLib
        from ui.app import ChordsApp
        os.environ["CHORDS_APP_ID"] = f"org.omarchy.chords.test{os.getpid()}"
        services = make_services()
        services.settings.set("launcher_entry", False)
        if prepare is not None:
            prepare(services)
        app = ChordsApp(words=[], services=services)
        result = {}

        async def go():
            try:
                for _ in range(10):
                    await asyncio.sleep(0.02)
                r = check(app, app.home.pages["library"])
                if asyncio.iscoroutine(r):
                    await r
            except BaseException as e:  # noqa: BLE001
                result["error"] = e
            finally:
                app.window.set_visible(False)
                app.quit()

        app.connect("activate", lambda *_a: GLib.idle_add(lambda: (asyncio.ensure_future(go()), False)[1]))
        GLib.timeout_add_seconds(timeout, lambda: (result.setdefault("error", TimeoutError("app hung")), app.quit())[1])
        app.run([])
        if "error" in result:
            raise result["error"]

    @staticmethod
    def texts(widget) -> list[str]:
        from gi.repository import Gtk
        out, stack = [], [widget]
        while stack:
            w = stack.pop()
            if isinstance(w, Gtk.Label):
                out.append(w.get_label())
            c = w.get_last_child()
            while c is not None:
                stack.append(c)
                c = c.get_prev_sibling()
        return out

    def test_drop_downs_filter_and_group(self):
        def prepare(s):
            camp = s.library.add_category("Campfire", color="#e0a030")
            songs = add_songs(s.library, 5, artist=lambda i: ["Oasis", "Crew", "Oasis", "", "Crew"][i],
                              style=lambda i: ["rock", "soul", None, "rock", "Sea shanty"][i])
            s.library.set_categories(songs[0].id, [camp.id])

        async def check(app, page):
            m = app.model
            bar = page.filter_bar
            self.assertIsNotNone(bar)
            self.assertEqual([fm.text.get_label() for fm in bar.menus],
                             ["Artist: All", "Style: All", "Category: All", "Group by: None"])
            artists = bar.menus[0].items()
            self.assertEqual([(v, t, n) for v, t, n, _c, _on in artists], [("", "All", None), ("crew", "Crew", 2),
                                                                           ("oasis", "Oasis", 2)])
            styles = [t for _v, t, *_r in bar.menus[1].items()]
            self.assertEqual(styles, ["All", "Rock", "Sea shanty", "Soul / R&B"])
            cats = bar.menus[2].items()
            self.assertEqual(cats[1][:4], (m.categories[0].id, "Campfire", 1, "#e0a030"))
            self.assertIsNone(cats[-2])
            self.assertEqual(cats[-1][1], "Manage categories…")
            bar.menus[0].on_selected("oasis")
            await asyncio.sleep(0.05)
            self.assertEqual(page.filter_bar.menus[0].text.get_label(), "Artist: Oasis")
            self.assertEqual(len(m.entries), 2)
            self.assertTrue(page.filter_bar.menus[0].widget.has_css_class("chords-filter-on"))
            page.filter_bar.menus[0].on_selected("")
            page.filter_bar.menus[3].on_selected("style")
            await asyncio.sleep(0.05)
            names = [c.group.name for c in page.cards]
            self.assertEqual(names, ["rock", "Sea shanty", "soul", ""])
            self.assertIn("No style", self.texts(page.cards[-1].head))
            self.assertIn("Soul / R&B", self.texts(page.cards[2].head))
            # the Category menu's last entry opens Manage categories…
            page.filter_bar.menus[2].on_selected(":manage")
            await asyncio.sleep(0.05)
            self.assertTrue(app.home.dialog_open)
            app.home.close_top_dialog()
            # the popover list is built when it opens
            fm = page.filter_bar.menus[0]
            fm._fill()
            self.assertIn("Crew", self.texts(fm.popover))
        self.run_app(check, prepare)

    def test_group_cards_collapse_and_are_remembered(self):
        def prepare(s):
            add_songs(s.library, 9, artist=lambda i: "Oasis" if i < 3 else "Crew")
            s.settings.set("library_group", "artist")

        async def check(app, page):
            m = app.model
            page.finish_lazy()
            crew, oasis = page.cards
            self.assertEqual((crew.group.name, len(crew.group.entries)), ("Crew", 6))
            self.assertEqual(crew.rows_built, 6)
            self.assertIsNone(crew.scroll)                     # 8 rows or fewer: no own scroll
            crew.head.emit("clicked")
            self.assertTrue(crew.collapsed)
            self.assertEqual(crew.rows_built, 0)
            self.assertIsNone(crew.body.get_first_child())
            self.assertFalse(crew.body.get_visible())
            self.assertEqual(m.services.settings.read()["library_collapsed_groups"], ["artist:crew"])
            # a rebuilt page (e.g. a new song) keeps it folded and builds no rows for it
            add_songs(m.library, 1, artist=lambda i: "Oasis")
            m.refresh()
            page.finish_lazy()
            crew2 = page.cards[0]
            self.assertIsNot(crew2, crew)
            self.assertTrue(crew2.collapsed)
            self.assertFalse(crew2.built)
            self.assertEqual(page.cards[1].rows_built, 4)
            crew2.head.emit("clicked")
            self.assertEqual(crew2.rows_built, 6)
            self.assertEqual(m.services.settings.read()["library_collapsed_groups"], [])
        self.run_app(check, prepare)

    def test_a_big_group_scrolls_inside_its_card(self):
        def prepare(s):
            add_songs(s.library, 30, artist=lambda i: "Big Band")
            add_songs(s.library, 2, artist=lambda i: "Duo")
            s.settings.set("library_group", "artist")

        async def check(app, page):
            from gi.repository import Gtk
            from ui.library_groups import ROW_EXTENT, VISIBLE_ROWS
            app.window.set_default_size(1000, 1400)
            page.finish_lazy()
            big = page.cards[0]
            self.assertEqual(len(big.group.entries), 30)
            self.assertIsInstance(big.scroll, Gtk.ScrolledWindow)
            self.assertEqual(big.rows_built, 16)                       # 8 in view + 8 ahead
            self.assertEqual(big.scroll.get_max_content_height(), VISIBLE_ROWS * ROW_EXTENT)
            self.assertEqual(big.scroll.get_min_content_height(), VISIBLE_ROWS * ROW_EXTENT)
            child = app.window.get_child()
            for _ in range(4):
                child.measure(Gtk.Orientation.VERTICAL, 1000)
                child.allocate(1000, 1400, -1, None)
                await asyncio.sleep(0.05)
            adj = big.scroll.get_vadjustment()
            self.assertGreater(adj.get_upper(), adj.get_page_size())   # more rows than the card shows
            self.assertLessEqual(adj.get_page_size(), VISIBLE_ROWS * ROW_EXTENT + 1)
            self.assertEqual(page.cards[1].rows_built, 2)
            # scrolling to the end builds the rest
            for _ in range(10):
                adj.set_value(adj.get_upper() - adj.get_page_size())
                await asyncio.sleep(0.03)
                for _ in range(2):
                    child.measure(Gtk.Orientation.VERTICAL, 1000)
                    child.allocate(1000, 1400, -1, None)
            self.assertEqual(big.rows_built, 30)
        self.run_app(check, prepare)

    def test_a_1000_song_library_builds_quickly(self):
        def prepare(s):
            from chords.library import LibraryEntry, SongSource, SourceKind
            from datetime import datetime, timezone
            lib = s.library
            camp = lib.add_category("Campfire")
            # written directly (1 000 adds through the lock would only slow the test)
            for i in range(1000):
                e = LibraryEntry(id=f"s{i:04d}", title=f"Song {i:04d}", artist=f"Artist {i % 120}",
                                 source=SongSource(kind=SourceKind.paste), added_at=datetime.now(timezone.utc),
                                 style=["rock", "folk", None][i % 3], categories=(camp.id,) if i % 4 == 0 else ())
                lib._write_entry(e)
            s.settings.set("library_group", "artist")

        async def check(app, page):
            m = app.model
            self.assertEqual(len(m.all_entries), 1000)
            for group in ("style", "category", "none", "artist"):
                t = time.perf_counter()
                m.set_group_by(group)
                spent = time.perf_counter() - t
                self.assertLess(spent, 1.5, f"{group}: {spent:.2f} s")
                built = sum(c.rows_built for c in page.cards) if group != "none" else count_children(page.list)
                self.assertLessEqual(built, 60, group)                 # the rest follows lazily
            # a group of 500 songs builds only the rows its own scroll area shows (and some ahead)
            m.set_group_by("category")
            page.finish_lazy()
            from gi.repository import Gtk
            child = app.window.get_child()
            for _ in range(4):
                child.measure(Gtk.Orientation.VERTICAL, 1000)
                child.allocate(1000, 1400, -1, None)
                await asyncio.sleep(0.05)
            none_card = page.cards[-1]
            self.assertEqual(len(none_card.group.entries), 750)
            self.assertEqual(none_card.rows_built, 16)
            # a search over 1 000 songs in memory
            t = time.perf_counter()
            m.set_query("Song 09")
            self.assertLess(time.perf_counter() - t, 1.0)
            self.assertEqual(len(m.entries), 100)
            m.set_query("")
            m.set_group_by("none")
            page.finish_lazy()
            self.assertEqual(count_children(page.list), 1000)
        self.run_app(check, prepare, timeout=120)

    def test_style_and_categories_dialogs(self):
        def prepare(s):
            s.library.add_category("Campfire")
            add_songs(s.library, 1, artist=lambda i: "Oasis")

        async def check(app, page):
            m = app.model
            e = m.all_entries[0]
            from ui import library_groups as g
            d = g.style_dialog(app.home, e.style, lambda st: m.set_style(e.id, st))
            d.chips["folk"].set_active(True)
            self.assertTrue(d.chips["folk"].get_active())
            self.assertFalse(d.chips[None].get_active())
            d.save()
            self.assertEqual(m.all_entries[0].style, "folk")
            d = g.style_dialog(app.home, "folk", lambda st: m.set_style(e.id, st))
            d.own.set_text("Sea shanty")
            self.assertFalse(d.chips["folk"].get_active())
            d.save()
            self.assertEqual(m.all_entries[0].style, "Sea shanty")
            d = g.style_dialog(app.home, "Sea shanty", lambda st: m.set_style(e.id, st))
            self.assertEqual(d.own.get_text(), "Sea shanty")
            d.chips[None].set_active(True)
            self.assertEqual(d.own.get_text(), "")
            d.save()
            self.assertIsNone(m.all_entries[0].style)

            d = g.categories_dialog(app.home, m, (), lambda ids: m.set_categories(e.id, ids))
            camp = m.categories[0]
            d.checks[camp.id].set_active(True)
            d.name.set_text("To learn")
            d.create()
            self.assertEqual(len(m.categories), 2)
            d.save()
            self.assertEqual(m.all_entries[0].categories, tuple(c.id for c in m.categories))
            await asyncio.sleep(0.05)
            row_texts = self.texts(page.list)
            self.assertIn("Campfire", row_texts)
            self.assertIn("To learn", row_texts)

            d = g.manage_categories_dialog(app.home, m)
            d.name.set_text("Wedding")
            d.add()
            self.assertEqual([c.name for c in m.categories], ["Campfire", "To learn", "Wedding"])
            self.assertIn("Wedding", self.texts(d.holder))
            m.move_category(m.categories[2].id, -2)
            self.assertEqual(self.texts(d.holder).index("Wedding") < self.texts(d.holder).index("Campfire"), True)
            d.delete(m.categories[1])          # Campfire, one song: asks first
            await asyncio.sleep(0.02)
            confirm = app.home._dialogs[-1]
            self.assertIn("1 song loses this category", " ".join(self.texts(confirm.card)))
            self.assertIn("Delete the category “Campfire”?", self.texts(confirm.card))
            confirm.yes()                          # deletes on a worker thread
            for _ in range(100):
                if len(m.categories) == 2:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual([c.name for c in m.categories], ["Wedding", "To learn"])
            self.assertEqual(len(m.all_entries[0].categories), 1)
            d.close()
            m.add_category("Late")                 # the closed dialog stops listening
            self.assertNotIn(d._changed if hasattr(d, "_changed") else None, m._listeners)
        self.run_app(check, prepare)


if __name__ == "__main__":
    unittest.main()
