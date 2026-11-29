"""Fix round 2 of the 1.2.0 library-groups review (agy on 82a7d5b), window side: deleting a category
on a worker thread (M1), group cards cancelling their queued row builds (M2), unprintable collapsed
keys (M4), the Manage categories dialog (lazy colour lists, one count map; M5) and the category index
(L8). Model tests run without a display; widget tests on a private gtk4-broadwayd."""
from __future__ import annotations

import asyncio
import os
import threading
import unittest

from tests.ui_shell.helpers import TempHome, make_services
from tests.ui_shell.test_library_groups import DISPLAY, LibraryPageGroupsTest, add_songs, run


class ModelR2Test(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        from chords import i18n
        i18n.configure_language("en")

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def model(self):
        from ui.model import ChordsModel
        self.services = make_services()
        m = ChordsModel(self.services)
        self.notices = []
        m.notices.listen(lambda n: self.notices.append(n))
        return m

    def blocked_delete(self, m):
        """library.delete_category held on an Event; records the thread it ran on."""
        gate, seen = threading.Event(), []
        real = m.library.delete_category

        def slow(cid):
            seen.append(threading.current_thread())
            gate.wait(5)
            return real(cid)
        m.library.delete_category = slow
        return gate, seen

    def test_delete_category_runs_off_the_loop_once(self):
        m = self.model()
        songs = add_songs(m.library, 3)
        a = m.add_category("Campfire")
        m.set_categories(songs[0].id, [a.id])
        m.set_categories(songs[1].id, [a.id])
        m.set_group_collapsed(f"category:{a.id}", True)
        gate, seen = self.blocked_delete(m)

        async def go():
            first = m.delete_category(a.id)
            second = m.delete_category(a.id)           # asked again while it runs: runs once
            ticks = 0
            for _ in range(5):                         # the loop keeps turning while the songs are written
                await asyncio.sleep(0.01)
                ticks += 1
            self.assertEqual(ticks, 5)
            self.assertTrue(m.deleting_categories)
            self.assertEqual(len(m.categories), 1)     # not done yet
            gate.set()
            return await first, await second
        n1, n2 = run(go())
        self.assertEqual((n1, n2), (2, 0))
        self.assertEqual(len(seen), 1)
        self.assertIsNot(seen[0], threading.main_thread())
        self.assertFalse(m.deleting_categories)
        self.assertEqual(m.categories, [])
        self.assertEqual([e.categories for e in m.all_entries], [(), (), ()])
        self.assertNotIn(f"category:{a.id}", m.collapsed_groups)
        self.assertEqual(self.notices, [])

    def test_two_deletes_run_one_after_the_other(self):
        m = self.model()
        a, b = m.add_category("A"), m.add_category("B")
        running, most = [0], [0]
        real = m.library.delete_category

        def counted(cid):
            running[0] += 1
            most[0] = max(most[0], running[0])
            try:
                threading.Event().wait(0.05)
                return real(cid)
            finally:
                running[0] -= 1
        m.library.delete_category = counted

        async def go():
            return await asyncio.gather(m.delete_category(a.id), m.delete_category(b.id))
        self.assertEqual(run(go()), [0, 0])
        self.assertEqual(most[0], 1)
        self.assertEqual(m.categories, [])

    def test_a_closed_window_is_left_alone(self):
        m = self.model()
        a = m.add_category("A")
        gate, _seen = self.blocked_delete(m)
        refreshed = []

        async def go():
            task = m.delete_category(a.id)
            await asyncio.sleep(0.02)
            m.dispose()
            m.refresh = lambda *a, **k: refreshed.append(1)
            m.set_group_collapsed = lambda *a, **k: refreshed.append(2)
            gate.set()
            return await task
        self.assertEqual(run(go()), 0)
        self.assertEqual(refreshed, [])
        self.assertEqual(m.library.categories(), [])  # the delete itself still finished

    def test_a_failed_delete_says_why(self):
        m = self.model()

        async def go():
            return await m.delete_category("c-000000000000")
        self.assertEqual(run(go()), 0)
        self.assertEqual(len(self.notices), 1)

    def test_unprintable_artist_never_stops_saving(self):
        m = self.model()
        m.set_group_collapsed("artist:band\ta", True)        # e.g. a tab in a tagged artist name
        m.set_group_collapsed("artist:crew", True)
        m.set_group_collapsed("artist:oasis", True)
        self.assertEqual(m.services.settings.read()["library_collapsed_groups"], ["artist:crew", "artist:oasis"])
        self.assertIn("artist:band\ta", m.collapsed_groups)       # folded for this session only
        m.set_group_collapsed("artist:crew", False)
        self.assertEqual(m.services.settings.read()["library_collapsed_groups"], ["artist:oasis"])

    def test_category_index_follows_the_list(self):
        m = self.model()
        a = m.add_category("A")
        self.assertIs(m.category_by_id(a.id), m.categories[0])
        self.assertIsNone(m.category_by_id("c-000000000000"))
        b = m.add_category("B", "#4f86e0")
        self.assertEqual(m.category_by_id(b.id).name, "B")
        m.set_category_color(b.id, "#e0a030")
        self.assertEqual(m.category_by_id(b.id).color, "#e0a030")
        run(m.delete_category.coroutine(m, a.id))
        self.assertIsNone(m.category_by_id(a.id))
        self.assertEqual(m._categories_by_id, {b.id: m.categories[0]})

    def test_counts_come_from_the_facets(self):
        m = self.model()
        songs = add_songs(m.library, 3)
        a, b = m.add_category("A"), m.add_category("B")
        m.set_categories(songs[0].id, [a.id, b.id])
        m.set_categories(songs[1].id, [a.id])
        self.assertEqual(m.category_song_counts(), {a.id: 2, b.id: 1})
        self.assertEqual(m.category_song_counts().get(a.id), m.category_song_count(a.id))


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WidgetsR2Test(unittest.TestCase):
    setUpClass = LibraryPageGroupsTest.setUpClass
    tearDownClass = LibraryPageGroupsTest.tearDownClass
    setUp = LibraryPageGroupsTest.setUp
    tearDown = LibraryPageGroupsTest.tearDown
    run_app = LibraryPageGroupsTest.run_app
    texts = staticmethod(LibraryPageGroupsTest.texts)

    def test_queued_rows_are_cancelled(self):
        def prepare(s):
            add_songs(s.library, 30, artist=lambda i: "Big Band")
            s.settings.set("library_group", "artist")

        async def check(app, page):
            m = app.model
            page.finish_lazy()
            big = page.cards[0]
            self.assertEqual(big.rows_built, 16)
            # folded before the queued build ran: nothing is built into the card opened again
            big._queue_more()
            self.assertNotEqual(big._more_source, 0)
            big.head.emit("clicked")
            self.assertEqual((big._more_source, big._more_pending), (0, False))
            big.head.emit("clicked")
            self.assertEqual(big.rows_built, 16)
            await asyncio.sleep(0.1)
            self.assertEqual(big.rows_built, 16)
            # the list rebuilt (a new song) while a build is queued: the old card is dropped
            big._queue_more()
            add_songs(m.library, 1, artist=lambda i: "Big Band")
            m.refresh()
            self.assertIsNot(page.cards[0], big)
            self.assertTrue(big.disposed)
            self.assertEqual(big._more_source, 0)
            self.assertIsNone(big.scroll)
            await asyncio.sleep(0.1)
            self.assertEqual(big.rows_built, 16)
            big._queue_more()                              # a dropped card queues nothing
            self.assertEqual(big._more_source, 0)
            # the page closed (language switch, quit) while a build is queued
            page.finish_lazy()
            card = page.cards[0]
            card._queue_more()
            self.assertNotEqual(card._more_source, 0)
            page.dispose()
            self.assertEqual(page.cards, [])
            self.assertTrue(card.disposed)
            self.assertEqual(card._more_source, 0)
            await asyncio.sleep(0.1)
            self.assertEqual(card.rows_built, 16)
        self.run_app(check, prepare)

    def test_manage_categories_builds_little(self):
        def prepare(s):
            songs = add_songs(s.library, 3)
            cats = [s.library.add_category(n) for n in ("Campfire", "Wedding", "To learn")]
            s.library.set_categories(songs[0].id, [cats[0].id, cats[1].id])
            s.library.set_categories(songs[1].id, [cats[0].id])

        async def check(app, page):
            from gi.repository import Gtk
            from ui import library_groups as g
            m = app.model

            def no_single_counts(cid):
                raise AssertionError("counted one category at a time")
            m.category_song_count = no_single_counts
            d = g.manage_categories_dialog(app.home, m)
            texts = self.texts(d.holder)
            self.assertIn("2 songs", texts)
            self.assertIn("1 song", texts)
            self.assertIn("0 songs", texts)
            lines = []
            c = d.holder.rows.get_first_child()
            while c is not None:
                lines.append(c)
                c = c.get_next_sibling()
            buttons = [line.get_first_child() for line in lines]
            self.assertEqual(len(buttons), 3)
            for mb in buttons:
                self.assertIsInstance(mb, Gtk.MenuButton)
                self.assertIsNone(mb.get_popover().get_child())      # built when it opens
            m.notify_listeners()                                     # a model change: one map, no rebuild
            self.assertIs(d.holder.rows.get_first_child(), lines[0])
            mb = buttons[0]
            mb.build_colors()
            box = mb.get_popover().get_child()
            self.assertIsNotNone(box)
            n, b = 0, box.get_first_child()
            while b is not None:
                n += 1
                b = b.get_next_sibling()
            self.assertEqual(n, len(g.category_color_choices()))
            mb.build_colors()                                        # once
            self.assertIs(mb.get_popover().get_child(), box)
            # the popover's own "show" builds it
            other = buttons[1].get_popover()
            other.emit("show")
            self.assertIsNotNone(other.get_child())
            # a change re-fills with the new counts
            free = next(e for e in m.all_entries if not e.categories)
            m.set_categories(free.id, [m.categories[2].id])
            self.assertEqual(self.texts(d.holder).count("1 song"), 2)
            self.assertNotIn("0 songs", self.texts(d.holder))
            d.delete(m.categories[0])                                # Campfire: 2 songs
            await asyncio.sleep(0.02)
            self.assertIn("2 songs lose this category", " ".join(self.texts(app.home._dialogs[-1].card)))
            app.home.close_top_dialog()
            d.close()
        self.run_app(check, prepare)


if __name__ == "__main__":
    unittest.main()
