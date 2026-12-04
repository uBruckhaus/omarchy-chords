"""1.4.10 (review #16363, Medium a): the Sheet's Ask AI menu names where its two direct sends ("Beginner tips
and strumming", "Check the detected chords") go and shows the forwarding warning above them, filled again
each time the menu opens. Offscreen (a private gtk4-broadwayd), never the user's desktop."""
import unittest

from tests.ui_sheet.helpers import (HAS_DISPLAY, FakeTipsAi, GLibLoop, TempHome, add_audio_song, find, make_model,
                                    window_with)

WARN = "may pass your question on to other services (for example a cloud model); Chords cannot check this."


@unittest.skipUnless(HAS_DISPLAY, "no offscreen display")
class SheetSendNoticeTest(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()
        self.loop = GLibLoop().__enter__()
        self.model, self.services = make_model()
        self.model.services.ai = FakeTipsAi()
        self.win = None

    def tearDown(self):
        if self.win is not None:
            self.win.destroy()
            self.loop.pump(.02)
        self.model.dispose()
        self.loop.__exit__()
        self.home.__exit__()

    def test_menu_names_the_destination_and_warns_before_the_sends(self):
        from ui.sheet_page import SheetPage
        self.services.settings.set("ai_enabled", True)
        entry = add_audio_song(self.services.library)
        self.loop.run(self.model.open(entry.id))
        self.model.ai_helpers = [{"id": "llama:gemma", "name": "a name that says local", "kind": "local",
                                  "tokens": "free", "ready": True}]
        page = SheetPage(self.model)
        self.win = window_with(page.widget)
        self.loop.pump(.3)
        notice = find(page.ai_menu, "sheet-ai-send-notice")
        self.assertIsNotNone(notice)
        self.assertEqual(notice.get_label(), f"Ask AI sends to llama-server · gemma at 127.0.0.1:8080. "
                                             f"llama-server · gemma {WARN}")
        # the notice is the first thing in the menu, above both sends
        col = page.ai_menu.get_child()
        self.assertIs(col.get_first_child(), notice)
        self.assertIsNotNone(find(page.ai_menu, "ai-tips"))
        # the helper changes while the page is open: the menu says the new destination when it opens
        self.model.ai_helpers = [{"id": "claude", "name": "Claude Code", "kind": "agent", "tokens": "plan",
                                  "ready": True}]
        page.ai_menu.emit("show")
        self.assertEqual(notice.get_label(), f"Ask AI sends to Claude Code. Claude Code {WARN}")
        # the chosen helper is not ready: the menu says so (Ask AI never switches to another one)
        self.services.settings.set("ai_helper", "llama:gemma")
        page.ai_menu.emit("show")
        self.assertIn("is not available", notice.get_label())


if __name__ == "__main__":
    unittest.main()
