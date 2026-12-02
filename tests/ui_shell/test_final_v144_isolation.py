"""1.4.4: the UI test modules that install GLib's asyncio policy put the default one back after
their class, so ``asyncio.run`` works in any module after them (running test_rhythm_page before
test_model failed with "Thread 'MainThread' already has a main context")."""
from __future__ import annotations

import asyncio
import unittest
import warnings

from tests.ui_shell import (test_review_widgets, test_rhythm_page, test_rhythm_review_r1_ui, test_tuner_page,
                            test_widgets)
from tests.ui_shell.helpers import broadway_display

DISPLAY = broadway_display()


def _policy_name() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return type(asyncio.get_event_loop_policy()).__name__


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class PolicyIsolationTest(unittest.TestCase):
    CLASSES = (test_rhythm_page.RhythmPageTests, test_rhythm_review_r1_ui.RhythmReviewR1UiTests,
               test_tuner_page.TunerWindowTests, test_widgets.WindowTest, test_review_widgets.ReviewWindowTest)

    def test_each_class_puts_the_default_policy_back(self):
        for cls in self.CLASSES:
            with self.subTest(cls=cls.__name__):
                cls.setUpClass()
                self.assertEqual(_policy_name(), "GLibEventLoopPolicy")
                cls.doClassCleanups()
                cls.tearDownClass()
                self.assertNotEqual(_policy_name(), "GLibEventLoopPolicy")

                async def answer():
                    return 42
                self.assertEqual(asyncio.run(answer()), 42)

    def test_run_helper_puts_the_default_policy_back(self):
        # used by the rhythm review r1–r4 modules
        self.assertIsNone(test_rhythm_review_r1_ui._run(asyncio.sleep(0)))
        self.assertNotEqual(_policy_name(), "GLibEventLoopPolicy")

        async def answer():
            return 42
        self.assertEqual(asyncio.run(answer()), 42)

if __name__ == "__main__":
    unittest.main()
