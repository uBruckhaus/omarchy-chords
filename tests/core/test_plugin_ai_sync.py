"""1.4.3 Low: the vendored plugin_ai.py is the shared library's e807040 (malformed local replies stay
AskError, a FIFO run-log lock never blocks, …); hostile inputs from that change, run against Chords'
own copy."""
from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import plugin_ai

ROOT = Path(__file__).resolve().parents[2]
SHARED = Path("/mnt/Data/Projects/omarchy-plugin-ai")
HEADER = "# Vendored from ~/Projects/omarchy-plugin-ai (vendor.py): do not edit here.\n"


class VendoredCopyTest(unittest.TestCase):
    @unittest.skipUnless((SHARED / ".git").is_dir(), "the shared plugin_ai checkout is not here")
    def test_same_as_shared_e807040(self):
        shared = subprocess.run(["git", "-C", str(SHARED), "show", "e807040:plugin_ai.py"], capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual((ROOT / "plugin_ai.py").read_text(encoding="utf-8"), HEADER + shared)


class MalformedLocalReplyTest(unittest.TestCase):
    """A bad reply from a local port is an AskError (or no JSON), never ValueError/RecursionError."""

    def reply(self, data: bytes):
        a, b = socket.socketpair()

        def serve():
            try:
                b.sendall(data)
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()
        try:
            with mock.patch.object(plugin_ai, "port_is_trusted", lambda port, **_kw: True), \
                    mock.patch.object(plugin_ai, "_connect", lambda port, timeout: a):
                return plugin_ai.local_http("GET", 8080, "/v1/models")
        finally:
            b.close()

    def test_superscript_status_and_length(self):
        with self.assertRaises(plugin_ai.AskError):
            self.reply("HTTP/1.1 2²0 OK\r\n\r\n{}".encode("latin-1"))
        self.assertEqual(self.reply("HTTP/1.1 200 OK\r\nContent-Length: ²\r\n\r\n{}".encode("latin-1")), (200, {}))
        self.assertEqual(self.reply(b"HTTP/1.1 200 OK\r\nContent-Length: " + b"9" * 5000 + b"\r\n\r\n{}"), (200, {}))

    def test_deep_json(self):
        self.assertEqual(self.reply(b"HTTP/1.1 200 OK\r\n\r\n" + b"[" * 100000), (200, None))


class RunLogLockTest(unittest.TestCase):
    def test_fifo_lock_never_blocks_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "runs.json"
            os.mkfifo(path.with_suffix(".lock"))          # hostile: no reader would ever come
            done = threading.Event()

            def go():
                plugin_ai.record("chords", "t", "claude", None, True, path=path)
                done.set()
            threading.Thread(target=go, daemon=True).start()
            self.assertTrue(done.wait(5), "record() blocked on a FIFO lock")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
