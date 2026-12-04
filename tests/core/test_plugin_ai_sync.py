"""The vendored plugin_ai.py is the shared library's e262814 (API 3 maintenance branch api3-maint: 1494f0a + one endpoint per model server), unchanged (plugin_costs.py is not shipped: Chords never imports it).
1.4.12: agy reads the prompt as stream-json on stdin (its -p needs an argument).
1.4.11: prompt-never-in-argv hardening (every CLI helper uses stdin=True, ask_argv rejects {prompt}).
1.4.10: API 3 (no locality promise: destination(), FORWARDING_WARNING, ask(approved=) instead of
require_local=, is_local() only an ordering tier). 1.4.9: the library absorbed Chords 1.4.8's changes
(one request per question without a resend, ollama.service never started, no pi:<provider>/<model> ids).
1.4.3/1.4.4 Lows: hostile inputs (malformed loopback replies stay AskError, a FIFO run-log lock never
blocks, first_json() bounded), run against Chords' own copy."""
from __future__ import annotations

import json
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
LIBRARY_COMMIT = "e262814"
HEADER = "# Vendored from ~/Projects/omarchy-plugin-ai (vendor.py): do not edit here.\n"


class VendoredCopyTest(unittest.TestCase):
    @unittest.skipUnless((SHARED / ".git").is_dir(), "the shared plugin_ai checkout is not here")
    def test_equals_the_library(self):
        for module in ("plugin_ai.py",):
            shared = subprocess.run(["git", "-C", str(SHARED), "show", f"{LIBRARY_COMMIT}:{module}"],
                                    capture_output=True, text=True, check=True).stdout
            self.assertEqual((ROOT / module).read_text(encoding="utf-8"), HEADER + shared, module)

    def test_unused_plugin_costs_is_not_shipped(self):
        self.assertFalse((ROOT / "plugin_costs.py").exists())

    def test_prompts_are_passed_on_stdin_never_in_argv(self):
        for hid, facts in plugin_ai.HELPERS.items():
            self.assertTrue(facts.stdin, f"{hid} must pass prompts on stdin")
            self.assertFalse(any("{prompt}" in tok for tok in facts.argv), f"{hid} must not put prompt in argv")
            argv, stdin_bytes = plugin_ai.ask_argv(hid, f"/usr/bin/{hid}", "SECRET_SONG_PROMPT")
            self.assertFalse(any("SECRET_SONG_PROMPT" in tok for tok in argv), hid)
            if facts.stdin_format == "agy-stream-json":       # agy: one NDJSON user message (1.4.12)
                sent = json.loads(stdin_bytes.decode())["message"]["content"][0]["text"]
                self.assertEqual(sent, "SECRET_SONG_PROMPT", hid)
            else:
                self.assertEqual(stdin_bytes, b"SECRET_SONG_PROMPT", hid)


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


class FirstJsonTest(unittest.TestCase):
    """1.4.4 Low: a too deeply nested agent reply is "no JSON answer" (ValueError), never a
    RecursionError, and broken starting points cannot make the search quadratic."""

    def test_deep_and_broken_replies(self):
        import time
        started = time.monotonic()
        with self.assertRaises(ValueError):
            plugin_ai.first_json('{"a":' * 200000, "chords")
        with self.assertRaises(ValueError):
            plugin_ai.first_json("{x" * 100000 + '{"chords": []}', "chords")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(plugin_ai.first_json('ok {"chords": [1]}', "chords"), {"chords": [1]})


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
