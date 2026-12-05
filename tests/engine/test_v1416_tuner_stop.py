"""1.4.16 (agy round 1, Medium b): a second ``tuner_stop`` while the first one is still pending is
not answered before the microphone is closed (the engine used to answer it at once with
``stopped: false`` while the first stop was still closing the microphone)."""

import time
import unittest

from .helpers import Harness, rmtree, temp_dir
from .test_tuner_tone import GatedBackend, TunerFactory


class SecondStopWaitsTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("tuner-v1416")
        self.h = None

    def tearDown(self):
        if self.h is not None:
            self.h.engine.close(2.0)
        rmtree(self.dir)

    def has_reply(self, rid) -> bool:
        with self.h.lock:
            return any("event" not in v and v.get("id") == rid for v in self.h.lines)

    def test_a_second_stop_is_answered_only_after_the_microphone_closed(self):
        be = GatedBackend()
        self.h = h = Harness(tuner_backend_factory=TunerFactory(be))
        h.send({"id": 1, "cmd": "tuner_start"})
        self.assertTrue(h.reply(1, 10.0)["ok"])
        h.send({"id": 2, "cmd": "tuner_stop"})
        self.assertTrue(be.in_stop.wait(5.0))          # the microphone is still closing
        h.send({"id": 3, "cmd": "tuner_stop"})
        time.sleep(0.2)
        self.assertFalse(self.has_reply(3), "a second stop was answered while the microphone was open")
        self.assertFalse(self.has_reply(2))
        be.release.set()
        self.assertEqual(h.reply(2, 10.0), {"id": 2, "ok": True, "stopped": True})
        self.assertEqual(h.reply(3, 10.0), {"id": 3, "ok": True, "stopped": True})
        self.assertFalse(h.engine.tuner_active())
        # with no tuner running, a stop is answered at once
        h.send({"id": 4, "cmd": "tuner_stop"})
        self.assertEqual(h.reply(4, 5.0), {"id": 4, "ok": True, "stopped": False})


if __name__ == "__main__":
    unittest.main()
