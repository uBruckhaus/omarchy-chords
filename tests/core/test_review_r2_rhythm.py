"""Hostile-input tests for the 1.3.0 review round 2 (agy): an HTTPS server dripping its TLS handshake
or one TLS record byte by byte still ends at the download's deadline (the watchdog), plus the URL and
header edge cases (port 0, a repeated Transfer-Encoding, local names with a trailing dot)."""
from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest

from chords.rhythm import BUILT_IN_RHYTHM_PRESETS, RhythmError, export_pack_json, fetch_rhythm_presets_from_url
from tests.core.test_review_r1_rhythm import _RawServer

PACK = export_pack_json("Pack", BUILT_IN_RHYTHM_PRESETS[:1]).encode("utf-8")


def _make_cert(folder: str):
    """A throwaway self-signed certificate for 127.0.0.1 (None without the openssl tool)."""
    exe = shutil.which("openssl")
    if exe is None:
        return None
    key, cert = os.path.join(folder, "k.pem"), os.path.join(folder, "c.pem")
    r = subprocess.run([exe, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=127.0.0.1",
                        "-addext", "subjectAltName=IP:127.0.0.1"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return (cert, key) if r.returncode == 0 else None


class _TlsDripServer:
    """A loopback TLS server (memory BIOs, so every encrypted byte is under the test's control): the
    handshake runs normally, then the whole answer — one TLS record — is sent ``delay`` s per byte."""

    def __init__(self, cert: str, key: str, answer: bytes, delay: float):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.answer, self.delay = answer, delay
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        self.sock.settimeout(0.2)
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _pump_in(self, conn, inc):
        data = conn.recv(65536)
        if not data:
            raise OSError("closed")
        inc.write(data)

    def _one(self, conn):
        try:
            conn.settimeout(5)
            inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
            obj = self.ctx.wrap_bio(inc, out, server_side=True)
            while True:
                try:
                    obj.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    pending = out.read()
                    if pending:
                        conn.sendall(pending)
                    self._pump_in(conn, inc)
            pending = out.read()
            if pending:
                conn.sendall(pending)
            req = b""
            while b"\r\n\r\n" not in req:
                try:
                    req += obj.read(65536)
                except ssl.SSLWantReadError:
                    pending = out.read()
                    if pending:
                        conn.sendall(pending)
                    self._pump_in(conn, inc)
            obj.write(self.answer)
            record = out.read()
            for i in range(len(record)):
                if self.stop.is_set():
                    break
                conn.sendall(record[i:i + 1])
                if self.delay:
                    time.sleep(self.delay)
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.sock.close()


class TlsDeadlineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="chords-tls-")
        cls.pair = _make_cert(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def client_ctx(self):
        if self.pair is None:
            self.skipTest("openssl tool not available")
        ctx = ssl.create_default_context(cafile=self.pair[0])
        return ctx

    def answer(self) -> bytes:
        return b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(PACK) + PACK

    def test_tls_download_works(self):
        ctx = self.client_ctx()
        srv = _TlsDripServer(*self.pair, self.answer(), 0)
        try:
            got = fetch_rhythm_presets_from_url(f"https://127.0.0.1:{srv.port}/p.json",
                                                allow_loopback_for_test=True, ssl_context=ctx)
            self.assertEqual(len(got), 1)
        finally:
            srv.close()

    def test_tls_record_dripped_byte_by_byte_ends_at_the_deadline(self):
        ctx = self.client_ctx()
        srv = _TlsDripServer(*self.pair, self.answer(), 0.05)    # ~6 KiB record → minutes undripped
        try:
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                fetch_rhythm_presets_from_url(f"https://127.0.0.1:{srv.port}/p.json",
                                              allow_loopback_for_test=True, ssl_context=ctx, timeout=1.5)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            srv.close()

    def test_tls_handshake_dripped_byte_by_byte_ends_at_the_deadline(self):
        # a TLS record header promising 16 KiB of handshake, then one byte at a time
        def h(c, _r=None):
            try:
                c.sendall(b"\x16\x03\x03\x40\x00")
                for _ in range(2000):
                    c.sendall(b"\x00")
                    time.sleep(0.05)
            except OSError:
                pass

        class HandshakeDrip(_RawServer):
            def _one(self, conn):                # the client speaks first (ClientHello): answer at once
                try:
                    conn.settimeout(5)
                    conn.recv(4096)
                    self.handler(conn)
                except OSError:
                    pass
                finally:
                    conn.close()
        srv = HandshakeDrip(h)
        try:
            t0 = time.monotonic()
            with self.assertRaises(RhythmError) as cm:
                fetch_rhythm_presets_from_url(f"https://127.0.0.1:{srv.port}/p.json",
                                              allow_loopback_for_test=True, timeout=1.0)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 2.5)
        finally:
            srv.close()

    def test_watchdog_alone_ends_a_blocking_tls_read(self):
        # With socket timeouts switched off (a runtime whose TLS layer restarts them per byte would
        # behave like this), only the watchdog can end the dripped record at the deadline.
        from unittest import mock
        ctx = self.client_ctx()
        srv = _TlsDripServer(*self.pair, self.answer(), 0.05)
        blocking = lambda sock, _t: socket.socket.settimeout(sock, None)   # noqa: E731
        try:
            with mock.patch.object(ssl.SSLSocket, "settimeout", blocking):
                t0 = time.monotonic()
                with self.assertRaises(RhythmError) as cm:
                    fetch_rhythm_presets_from_url(f"https://127.0.0.1:{srv.port}/p.json",
                                                  allow_loopback_for_test=True, ssl_context=ctx, timeout=1.5)
            self.assertEqual(cm.exception.code, "timeout")
            self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            srv.close()

    def test_watchdog_wakes_a_blocked_recv(self):
        from chords.rhythm import _DeadlineWatchdog
        a, b = socket.socketpair()
        try:
            a.settimeout(None)
            w = _DeadlineWatchdog(0.3)
            w.watch(a)
            t0 = time.monotonic()
            self.assertEqual(a.recv(10), b"")          # woken by the shutdown, not by data
            self.assertLess(time.monotonic() - t0, 1.5)
            self.assertTrue(w.fired)
            w2 = _DeadlineWatchdog(0)                  # already fired: a socket handed over later is cut too
            time.sleep(0.05)
            c, d = socket.socketpair()
            w2.watch(c)
            self.assertEqual(c.recv(10), b"")
            c.close()
            d.close()
        finally:
            a.close()
            b.close()

    def test_watchdog_after_success_is_cancelled(self):
        ctx = self.client_ctx()
        srv = _TlsDripServer(*self.pair, self.answer(), 0)
        try:
            before = threading.active_count()
            for _ in range(3):
                fetch_rhythm_presets_from_url(f"https://127.0.0.1:{srv.port}/p.json",
                                              allow_loopback_for_test=True, ssl_context=ctx, timeout=30)
            time.sleep(0.1)
            self.assertLessEqual(threading.active_count(), before + 2)   # no 30 s timers left behind
        finally:
            srv.close()


class UrlEdgeTests(unittest.TestCase):
    def test_port_zero_and_local_names_with_a_trailing_dot(self):
        with self.assertRaises(RhythmError) as cm:
            fetch_rhythm_presets_from_url("https://example.com:0/p.json")
        self.assertEqual(cm.exception.code, "invalid_url")
        for host in ("localhost.", "foo.localhost.", "printer.local.", "meta.internal.", "LOCALHOST."):
            with self.assertRaises(RhythmError, msg=host) as cm:
                fetch_rhythm_presets_from_url(f"https://{host}/p.json")
            self.assertEqual(cm.exception.code, "blocked_host", msg=host)

    def test_repeated_transfer_encoding_is_refused(self):
        body = b"%x\r\n" % len(PACK) + PACK + b"\r\n0\r\n\r\n"
        srv = _RawServer(lambda c, _r: c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip\r\n"
                                                 b"Transfer-Encoding: chunked\r\n\r\n" + body))
        try:
            with self.assertRaises(RhythmError) as cm:
                fetch_rhythm_presets_from_url(srv.url(), allow_loopback_for_test=True)
            self.assertEqual(cm.exception.code, "http_error")
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
