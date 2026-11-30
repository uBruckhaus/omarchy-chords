"""1.3.1 (agy round 3): the download watchdog never touches a socket number after it was closed
(unwatch before every close, shutdown under the lock, cleared on cancel)."""
from __future__ import annotations

import socket
import time
import unittest
from unittest import mock

from chords import rhythm as R
from tests.core.test_review_r1_rhythm import PACK, _RawServer


class WatchdogCloseRaceTests(unittest.TestCase):
    def test_an_unwatched_socket_is_left_alone_when_the_timer_fires(self):
        a, b = socket.socketpair()
        try:
            w = R._DeadlineWatchdog(0.15)
            w.watch(a)
            w.unwatch(a)
            time.sleep(0.35)
            self.assertTrue(w.fired)
            b.sendall(b"x")
            a.settimeout(1)
            self.assertEqual(a.recv(1), b"x")            # still open both ways: never shut down
        finally:
            a.close()
            b.close()

    def test_unwatch_of_another_socket_keeps_the_watched_one(self):
        a, b = socket.socketpair()
        c, d = socket.socketpair()
        try:
            w = R._DeadlineWatchdog(0.15)
            w.watch(a)
            w.unwatch(c)
            a.settimeout(2)
            self.assertEqual(a.recv(1), b"")             # a is still watched and gets cut
        finally:
            for s in (a, b, c, d):
                s.close()

    def test_cancel_forgets_the_socket_and_shutdown_runs_under_the_lock(self):
        a, b = socket.socketpair()
        try:
            w = R._DeadlineWatchdog(30)
            w.watch(a)
            w.cancel()
            self.assertIsNone(w._sock)
            held = []
            w2 = R._DeadlineWatchdog(0.05)
            real = R._DeadlineWatchdog._kill
            with mock.patch.object(R._DeadlineWatchdog, "_kill",
                                   staticmethod(lambda s: (held.append(w2._lock.locked()), real(s)))):
                w2.watch(a)
                time.sleep(0.3)
            self.assertEqual(held, [True])
        finally:
            a.close()
            b.close()

    def test_every_socket_is_unwatched_before_it_is_closed(self):
        events = []
        real_unwatch = R._DeadlineWatchdog.unwatch

        def unwatch(self, sock):
            events.append(("unwatch", sock.fileno()))
            return real_unwatch(self, sock)
        hops = {"n": 0}

        def h(c, _r):
            hops["n"] += 1
            if hops["n"] == 1:
                c.sendall(b"HTTP/1.1 302 Found\r\nLocation: /p.json\r\nContent-Length: 0\r\n\r\n")
            else:
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PACK) + PACK)
        srv = _RawServer(h)
        try:
            with mock.patch.object(R._DeadlineWatchdog, "unwatch", unwatch):
                got = R.fetch_rhythm_presets_from_url(srv.url("/start"), allow_loopback_for_test=True)
            self.assertEqual(len(got), 1)
            unwatched = [e for e in events if e[0] == "unwatch"]
            self.assertEqual(len(unwatched), 2)                    # one per hop
            self.assertTrue(all(fd >= 0 for _k, fd in unwatched))  # still open when unwatched
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
