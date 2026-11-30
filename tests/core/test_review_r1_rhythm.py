"""Hostile-input tests for the 1.3.0 review round 1 (agy): the rhythm-pack download (one overall
deadline, slow-drip servers, header caps, URL checks, non-public addresses), the URL sanitizer, the
AI strum cap and the engine's latest-only render worker."""
from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
import unittest
from unittest import mock

from chords import rhythm as R
from chords.rhythm import (
    BUILT_IN_RHYTHM_PRESETS,
    MAX_RHYTHM_HEADER_BYTES,
    MAX_RHYTHM_URL_CHARS,
    RhythmError,
    export_pack_json,
    fetch_rhythm_presets_from_url,
)


class _RawServer:
    """A loopback TCP server that answers every connection with ``handler(conn)``."""

    def __init__(self, handler):
        self.handler = handler
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            conn.settimeout(5)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            self.handler(conn, data)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def url(self, path="/p.json"):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.stop.set()
        self.sock.close()


def _drip(conn, data: bytes, delay: float):
    for b in data:
        conn.sendall(bytes([b]))
        time.sleep(delay)


PACK = export_pack_json("Pack", BUILT_IN_RHYTHM_PRESETS[:1]).encode("utf-8")


class FetchDeadlineTests(unittest.TestCase):
    def fetch(self, url, **kw):
        kw.setdefault("allow_loopback_for_test", True)
        return fetch_rhythm_presets_from_url(url, **kw)

    def test_slow_drip_status_line_and_headers_end_at_the_deadline(self):
        srv = _RawServer(lambda c, _r: _drip(c, b"HTTP/1.1 200 OK\r\n" + b"X-A: b\r\n" * 200, 0.05))
        try:
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url(), timeout=1.0)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 2.5)
        finally:
            srv.close()

    def test_slow_drip_body_ends_at_the_deadline(self):
        def h(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PACK))
            _drip(c, PACK, 0.05)
        srv = _RawServer(h)
        try:
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url(), timeout=1.0)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 2.5)
        finally:
            srv.close()

    def test_slow_drip_chunked_body_ends_at_the_deadline(self):
        def h(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            _drip(c, b"%x\r\n" % len(PACK) + PACK + b"\r\n0\r\n\r\n", 0.05)
        srv = _RawServer(h)
        try:
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url(), timeout=1.0)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 2.5)
        finally:
            srv.close()

    def test_huge_headers_are_refused(self):
        def h(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\n")
            line = b"X-Pad: " + b"a" * 1000 + b"\r\n"
            try:
                for _ in range(MAX_RHYTHM_HEADER_BYTES // len(line) + 20):
                    c.sendall(line)
                c.sendall(b"\r\n" + PACK)
            except OSError:
                pass
        srv = _RawServer(h)
        try:
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url())
            self.assertEqual(cm.exception.code, "response_too_large")
        finally:
            srv.close()

    def test_one_endless_header_line_is_refused(self):
        def h(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\nX-Long: ")
            try:
                for _ in range(200):
                    c.sendall(b"a" * 4096)
            except OSError:
                pass
        srv = _RawServer(h)
        try:
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url())
            self.assertIn(cm.exception.code, ("http_error", "response_too_large"))
        finally:
            srv.close()

    def test_huge_chunked_trailers_are_refused(self):
        def h(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            c.sendall(b"%x\r\n" % len(PACK) + PACK + b"\r\n0\r\n")
            try:
                for _ in range(MAX_RHYTHM_HEADER_BYTES // 1000 + 20):
                    c.sendall(b"X-T: " + b"t" * 995 + b"\r\n")
            except OSError:
                pass
        srv = _RawServer(h)
        try:
            with self.assertRaises(RhythmError) as cm:
                self.fetch(srv.url())
            self.assertEqual(cm.exception.code, "response_too_large")
        finally:
            srv.close()

    def test_chunked_and_close_delimited_bodies_parse(self):
        def chunked(c, _r):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            half = len(PACK) // 2
            c.sendall(b"%x\r\n" % half + PACK[:half] + b"\r\n" + b"%x;ext=1\r\n" % (len(PACK) - half)
                      + PACK[half:] + b"\r\n0\r\n\r\n")
        srv = _RawServer(chunked)
        try:
            self.assertEqual(len(self.fetch(srv.url())), 1)
        finally:
            srv.close()
        srv = _RawServer(lambda c, _r: c.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + PACK))
        try:
            self.assertEqual(len(self.fetch(srv.url())), 1)
        finally:
            srv.close()

    def test_request_is_plain_ascii_with_host_header(self):
        seen = {}

        def h(c, req):
            seen["req"] = req
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PACK) + PACK)
        srv = _RawServer(h)
        try:
            self.fetch(srv.url("/a/b.json?x=1"))
        finally:
            srv.close()
        req = seen["req"].decode("ascii")
        self.assertTrue(req.startswith("GET /a/b.json?x=1 HTTP/1.1\r\n"))
        self.assertIn(f"Host: 127.0.0.1:{srv.port}\r\n", req)

    def test_conflicting_content_length_and_bad_values_are_refused(self):
        for head in (b"Content-Length: 5\r\nContent-Length: 6\r\n", b"Content-Length: -1\r\n",
                     b"Transfer-Encoding: gzip\r\n"):
            srv = _RawServer(lambda c, _r, head=head: c.sendall(b"HTTP/1.1 200 OK\r\n" + head + b"\r\nabcdef"))
            try:
                with self.assertRaises(RhythmError) as cm:
                    self.fetch(srv.url())
                self.assertEqual(cm.exception.code, "http_error", msg=head)
            finally:
                srv.close()

    def test_redirect_to_non_ascii_or_long_url_is_a_rhythm_error(self):
        for loc in ("/ä.json".encode("utf-8"), b"/a b.json", b"/" + b"a" * (MAX_RHYTHM_URL_CHARS + 10),
                    b"https://ex\xc3\xa4mple.com/x"):
            srv = _RawServer(lambda c, _r, loc=loc: c.sendall(b"HTTP/1.1 302 Found\r\nLocation: " + loc
                                                               + b"\r\nContent-Length: 0\r\n\r\n"))
            try:
                with self.assertRaises(RhythmError) as cm:
                    self.fetch(srv.url())
                self.assertEqual(cm.exception.code, "invalid_url", msg=loc)
            finally:
                srv.close()


class UrlAndAddressTests(unittest.TestCase):
    def test_initial_url_checks(self):
        bad = [
            "https://example.com/" + "a" * MAX_RHYTHM_URL_CHARS,
            "https://exämple.com/p.json",
            "https://example.com/p ack.json",
            "https://example.com/p\tack.json",
            "https://example.com/p\x00.json",
            "https://example.com/p\nack.json",
            "",
            "   ",
        ]
        for u in bad:
            with self.assertRaises(RhythmError, msg=repr(u)) as cm:
                fetch_rhythm_presets_from_url(u)
            self.assertEqual(cm.exception.code, "invalid_url", msg=repr(u))
        with self.assertRaises(RhythmError):
            fetch_rhythm_presets_from_url(None)            # type: ignore[arg-type]

    def test_non_public_addresses_are_blocked(self):
        blocked = ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::808:808", "64:ff9b:1::1",
                   "2002:7f00:1::1", "2002:808:808::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
                   "2001:db8::1", "100::1", "198.51.100.7", "203.0.113.9", "192.0.2.1", "::ffff:10.0.0.1",
                   "::ffff:169.254.169.254", "100.64.0.1", "fd00::1", "ff02::1", "::", "0.0.0.0"]
        for a in blocked:
            self.assertTrue(R._is_blocked_ip(ipaddress.ip_address(a)), msg=a)
        for a in ("8.8.8.8", "159.195.152.32", "2a03:4000:6d:3e7a::25:5642", "::ffff:8.8.8.8"):
            self.assertFalse(R._is_blocked_ip(ipaddress.ip_address(a)), msg=a)
        for host in ("[64:ff9b::7f00:1]", "[2002:7f00:1::1]", "198.51.100.7"):
            with self.assertRaises(RhythmError) as cm:
                fetch_rhythm_presets_from_url(f"https://{host}/p.json")
            self.assertEqual(cm.exception.code, "blocked_host", msg=host)

    def test_dns_answers_are_all_judged(self):
        good = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        nat64 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::7f00:1", 443, 0, 0))
        junk = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 443))
        for infos in ([good, nat64], [good, junk]):
            with mock.patch.object(socket, "getaddrinfo", return_value=infos):
                with self.assertRaises(RhythmError) as cm:
                    fetch_rhythm_presets_from_url("https://packs.example.com/p.json")
            self.assertEqual(cm.exception.code, "blocked_host")

    def test_dns_lookup_is_bounded_by_the_deadline(self):
        def slow(*_a, **_k):
            time.sleep(3)
            return []
        with mock.patch.object(socket, "getaddrinfo", side_effect=slow):
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                fetch_rhythm_presets_from_url("https://packs.example.com/p.json", timeout=0.4)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 1.5)

    def test_source_url_sanitizer_refuses_blanks_and_controls(self):
        for raw in ("https://ex.com/a\tb", "https://ex.com/a b", "https://ex.com/a\x7f", "https://ex.com/ä",
                    "https://ex.com/a\x00", "https://ex.com/" + "a" * MAX_RHYTHM_URL_CHARS):
            self.assertIsNone(R._sanitize_https_url(raw), msg=repr(raw))
        self.assertEqual(R._sanitize_https_url("  https://ex.com/a.json "), "https://ex.com/a.json")
        doc = json.loads(PACK)
        doc["presets"][0]["source_url"] = "https://ex.com/a\nb"
        got = R.parse_rhythm_import_json(json.dumps(doc), default_source=R.RhythmSource.WEB)
        self.assertIsNone(got[0].source_url)


class AiStrumCapTests(unittest.TestCase):
    def test_huge_ai_strum_is_sliced(self):
        from chords.ai.prompts import _parse_ai_rhythm_preset
        for strum in ("D " * 100000, ["D"] * 100000, "DU" * 100000):
            p = _parse_ai_rhythm_preset({"name": "Big", "bpm": 100, "time_signature": "4/4", "strum": strum})
            if p is not None:
                self.assertLessEqual(len(p.steps), 192)


class LatestOnlyWorkerTests(unittest.TestCase):
    def test_a_burst_renders_the_first_and_the_newest_on_one_thread(self):
        from engine.rhythm import _LatestOnlyWorker
        w = _LatestOnlyWorker("test-render")
        gate = threading.Event()
        ran, threads = [], set()

        def job(i):
            def run():
                threads.add(threading.get_ident())
                if i == 0:
                    gate.wait(2)
                ran.append(i)
            return run
        before = threading.active_count()
        for i in range(50):
            w.submit(job(i))
        self.assertLessEqual(threading.active_count(), before + 1)
        gate.set()
        deadline = time.monotonic() + 2
        while len(ran) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(ran, [0, 49])
        self.assertEqual(len(threads), 1)

    def test_a_failing_job_does_not_end_the_worker(self):
        from engine.rhythm import _LatestOnlyWorker
        w = _LatestOnlyWorker("test-render")
        done = threading.Event()

        def boom():
            raise RuntimeError("render failed")
        with mock.patch("sys.stderr"):
            w.submit(boom)
            time.sleep(0.05)
            w.submit(done.set)
            self.assertTrue(done.wait(2))


if __name__ == "__main__":
    unittest.main()
