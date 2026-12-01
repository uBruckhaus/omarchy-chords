"""1.4.3 Lows: a setting that cannot be saved puts every Settings drop-down (and the Ask AI page's
Helper) back on the stored value; Settings › AI › Refresh is greyed out and ignored while an Ask AI
question runs; the CHANGELOG names only agents plugin_ai knows."""
from __future__ import annotations

import asyncio
import os
import re
import unittest

from tests.ui_shell.helpers import ROOT, TempHome, broadway_display, make_services
from tests.ui_shell.test_ask_ai_helper_selector import CLAUDE, CODEX, AskAiHelperSelectorTest

DISPLAY = broadway_display()


def _dropdowns(widget) -> list:
    from gi.repository import Gtk
    out = []

    def walk(w):
        if isinstance(w, Gtk.DropDown):
            out.append(w)
        c = w.get_first_child()
        while c is not None:
            walk(c)
            c = c.get_next_sibling()
    walk(widget)
    return out


def _dropdown_with(page, value):
    for dd in _dropdowns(page.widget):
        if value in (getattr(dd, "values", None) or []):
            return dd
    raise AssertionError(f"no drop-down offers {value!r}")


def _shown(dd):
    return dd.values[dd.get_selected()]


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class SettingsLowsTest(unittest.TestCase):
    setUpClass = AskAiHelperSelectorTest.setUpClass
    tearDownClass = AskAiHelperSelectorTest.tearDownClass
    setUp = AskAiHelperSelectorTest.setUp
    tearDown = AskAiHelperSelectorTest.tearDown
    run_app = AskAiHelperSelectorTest.run_app

    def test_failed_save_snaps_every_drop_down_back(self):
        async def check(app):
            app.home.open("settings")
            await asyncio.sleep(0.05)
            page = app.home.pages["settings"]
            notes = []
            app.model.notices.listen(lambda n: notes.append(n.text))
            real_set = app.services.settings.set

            def disk_full(key, value):
                raise OSError(28, "No space left on device")
            app.services.settings.set = disk_full
            try:
                for key, stored, wanted in (("note_names", "letters", "solfege"), ("paper", "a4", "letter"),
                                            ("note_capture", "max", "standard"),
                                            ("timeline_seconds", 8, 16), ("corners", "desktop", "square")):
                    dd = _dropdown_with(page, wanted)
                    dd.set_selected(dd.values.index(wanted))
                    for _ in range(10):
                        await asyncio.sleep(0.02)
                    self.assertEqual(_shown(_dropdown_with(page, wanted)), stored, key)
                    self.assertEqual(app.services.settings.read()[key], stored, key)
                self.assertIn("Could not save the setting.", notes)
            finally:
                app.services.settings.set = real_set
            # saving works again: the choice stays
            dd = _dropdown_with(page, "solfege")
            dd.set_selected(dd.values.index("solfege"))
            for _ in range(10):
                await asyncio.sleep(0.02)
            self.assertEqual(_shown(_dropdown_with(page, "solfege")), "solfege")
            self.assertEqual(app.services.settings.read()["note_names"], "solfege")
        self.run_app(check)

    def test_failed_save_puts_the_ask_ai_helper_back(self):
        async def check(app):
            app.home.open("askAi")
            await asyncio.sleep(0.05)
            page = app.home.pages["askAi"]
            dd = page.helper_dropdown

            def disk_full(key, value):
                raise OSError(28, "No space left on device")
            app.services.settings.set = disk_full
            dd.set_selected(dd.values.index("codex"))
            await asyncio.sleep(0.05)
            self.assertEqual(_shown(dd), "")                     # Automatic, as stored
            self.assertFalse(app.set_setting("ai_helper", "codex"))
        self.run_app(check, helpers=[CLAUDE, CODEX])

    def test_refresh_is_off_while_a_question_runs(self):
        calls = []

        async def check(app):
            app.home.open("settings")
            for _ in range(10):
                await asyncio.sleep(0.02)
            page = app.home.pages["settings"]
            btn = page.ai_refresh_btn
            self.assertIsNotNone(btn)
            self.assertTrue(btn.get_sensitive())
            real = app.model.refresh_ai_helpers

            def counted():
                calls.append(1)
                return real()
            app.model.refresh_ai_helpers = counted
            app.model.asking_coach = True
            app.model.notify_listeners()
            self.assertFalse(page.ai_refresh_btn.get_sensitive())
            page.ai_refresh_btn.emit("clicked")               # a click that slips through does nothing
            page._on_refresh_clicked()
            await asyncio.sleep(0.05)
            self.assertEqual(calls, [])
            app.model.asking_coach = False
            app.model.notify_listeners()
            self.assertTrue(page.ai_refresh_btn.get_sensitive())
            page.ai_refresh_btn.emit("clicked")
            for _ in range(10):
                await asyncio.sleep(0.02)
            self.assertEqual(calls, [1])
        self.run_app(check, helpers=[CLAUDE])


class SetSettingResultTest(unittest.TestCase):
    def test_model_set_setting_reports_a_failed_save(self):
        with TempHome():
            from chords import i18n
            i18n.configure_language("en")
            from ui.model import ChordsModel
            services = make_services()
            m = ChordsModel(services)

            def boom(*_a):
                raise OSError("disk full")
            real = services.settings.set
            services.settings.set = boom
            self.assertFalse(m.set_setting("paper", "letter"))
            services.settings.set = real
            self.assertTrue(m.set_setting("paper", "letter"))
            m.on_setting = lambda _k, _v: False                # the window's set_setting failed
            self.assertFalse(m.set_setting("paper", "a4"))
            m.on_setting = lambda _k, _v: None                 # an older on_setting without a result
            self.assertTrue(m.set_setting("paper", "a4"))
            m.dispose()


class ChangelogAgentsTest(unittest.TestCase):
    def test_example_agents_are_plugin_ai_helpers(self):
        import plugin_ai
        names = {facts.name for facts in plugin_ai.HELPERS.values()}
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        found = list(re.finditer(r"every ready CLI agent \(e\.g\. ([^)]*)\)", text))
        self.assertTrue(found)
        for m in found:
            for name in (n.strip() for n in m.group(1).split(",")):
                self.assertIn(name, names, f"CHANGELOG names {name!r}, plugin_ai has no such helper")


if __name__ == "__main__":
    unittest.main()
