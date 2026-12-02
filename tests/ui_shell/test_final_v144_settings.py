"""1.4.4 Low: opening Settings while an Ask AI question runs starts no new AI helper check (the list
the question answers from would change under it); Refresh works again once the question ends."""
from __future__ import annotations

import asyncio
import unittest

from tests.ui_shell.helpers import broadway_display
from tests.ui_shell import test_ask_ai_helper_selector as selector

DISPLAY = broadway_display()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class SettingsOpenWhileBusyTest(unittest.TestCase):
    setUpClass = selector.AskAiHelperSelectorTest.setUpClass
    tearDownClass = selector.AskAiHelperSelectorTest.tearDownClass
    setUp = selector.AskAiHelperSelectorTest.setUp
    tearDown = selector.AskAiHelperSelectorTest.tearDown
    run_app = selector.AskAiHelperSelectorTest.run_app

    def test_no_helper_check_when_settings_opens_during_a_question(self):
        calls = []

        async def check(app):
            for _ in range(10):                                # the window's own start check ends
                await asyncio.sleep(0.02)
            real = app.model.refresh_ai_helpers

            def counted():
                calls.append(1)
                return real()
            app.model.refresh_ai_helpers = counted
            app.model.asking_coach = True
            self.assertTrue(app.model.ai_busy)
            app.home.open("settings")
            for _ in range(10):
                await asyncio.sleep(0.02)
            page = app.home.pages["settings"]
            self.assertEqual(calls, [])
            self.assertFalse(page._loading)
            self.assertFalse(page.ai_refresh_btn.get_sensitive())
            app.model.asking_coach = False
            app.model.notify_listeners()
            self.assertTrue(page.ai_refresh_btn.get_sensitive())
            page.ai_refresh_btn.emit("clicked")
            for _ in range(10):
                await asyncio.sleep(0.02)
            self.assertEqual(calls, [1])
        self.run_app(check, helpers=[selector.CLAUDE])


if __name__ == "__main__":
    unittest.main()
