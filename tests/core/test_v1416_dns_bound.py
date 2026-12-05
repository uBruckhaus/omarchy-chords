"""1.4.16 (HANCORE Medium 3, DNS half): rhythm download DNS lookups are bounded for the whole
process (every dialog and download together); a lookup that timed out keeps its place until its
thread really ends, and a lookup without a free place fails at once without resolving."""
from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from chords import rhythm as R


class DnsBoundTests(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.started = 0
        self.lock = threading.Lock()

    def tearDown(self):
        self.release.set()
        deadline = time.monotonic() + 3
        # every hanging lookup thread has ended (its place is free again) before the next test
        while time.monotonic() < deadline:
            if R._DNS_SLOTS.acquire(blocking=False):
                taken = 1
                while taken < R.MAX_RHYTHM_DNS_LOOKUPS and R._DNS_SLOTS.acquire(blocking=False):
                    taken += 1
                for _ in range(taken):
                    R._DNS_SLOTS.release()
                if taken == R.MAX_RHYTHM_DNS_LOOKUPS:
                    return
            time.sleep(0.01)

    def _hanging(self, host, port, type=0):  # noqa: A002 - getaddrinfo's own keyword
        with self.lock:
            self.started += 1
        self.release.wait(5)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    def test_timed_out_lookups_hold_their_place_until_their_thread_ends(self):
        with mock.patch.object(R.socket, "getaddrinfo", self._hanging):
            for _ in range(R.MAX_RHYTHM_DNS_LOOKUPS):
                with self.assertRaises(R.RhythmError) as err:
                    R._resolve_host("example.org", 443, 0.05)
                self.assertEqual(err.exception.code, "timeout")
            # all places are held by lookups that are still running: no new lookup starts
            with self.assertRaises(R.RhythmError) as err:
                R._resolve_host("example.org", 443, 0.05)
            self.assertEqual(err.exception.code, "busy")
            self.assertEqual(self.started, R.MAX_RHYTHM_DNS_LOOKUPS)
            # once the hanging lookups really ended, lookups work again
            self.release.set()
            deadline = time.monotonic() + 3
            while True:
                try:
                    infos = R._resolve_host("example.org", 443, 1.0)
                    break
                except R.RhythmError as e:
                    if e.code != "busy" or time.monotonic() > deadline:
                        raise
                    time.sleep(0.01)
            self.assertTrue(infos)

    def test_the_bound_is_shared_by_all_callers(self):
        """Two dialogs each starting a download on its own thread share the same places."""
        errors = []

        def dialog():
            try:
                R._resolve_host("example.org", 443, 0.05)
            except R.RhythmError as e:
                errors.append(e.code)

        with mock.patch.object(R.socket, "getaddrinfo", self._hanging):
            threads = [threading.Thread(target=dialog) for _ in range(R.MAX_RHYTHM_DNS_LOOKUPS + 3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(3)
            self.assertLessEqual(self.started, R.MAX_RHYTHM_DNS_LOOKUPS)
            self.assertEqual(errors.count("busy"), len(threads) - self.started)

    def test_a_finished_lookup_frees_its_place(self):
        with mock.patch.object(R.socket, "getaddrinfo", lambda h, p, type=0: [(2, 1, 6, "", ("93.184.216.34", p))]):
            for _ in range(R.MAX_RHYTHM_DNS_LOOKUPS * 3):
                self.assertTrue(R._resolve_host("example.org", 443, 1.0))


if __name__ == "__main__":
    unittest.main()
