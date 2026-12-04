"""1.4.3/1.4.4 Lows: the vendored plugin_ai.py is the shared library's 1f1692f (1.4.8: plus one local
changes, _ask_server() sends once without the 503 resend loop and never starts ollama.service; 1.4.3: e807040,
malformed local replies stay AskError, a FIFO run-log lock never blocks, …; 1.4.4: first_json()
bounded, RecursionError is no answer); hostile inputs from those changes, run against Chords' own
copy."""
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
HEADER = ("# Vendored from ~/Projects/omarchy-plugin-ai (vendor.py): do not edit here.\n"
          "# Chords 1.4.8 (review #16363): _ask_server() sends once, without the 503 resend loop, and never\n"
          "# starts ollama.service (_prepare_local(start=False)).\n")
# 1.4.8: the one local change until the shared library has it: one request, never a resend.
RESEND_LOOP = """    deadline = time.monotonic() + timeout
    before = _prepare_local(local, env, stopped)
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise AskError("no answer in time")
            code, data = local_http("POST", port, path, body, timeout=left, cancel=stopped)
            if code != 503:                      # 503: still loading the model
                break
            time.sleep(1)
    finally:
        _remember(local, before)
"""
ONE_SEND = """    # A direct Ollama question never starts ollama.service: Ollama that is down is an error (Chords 1.4.8)
    before = _prepare_local(local, env, stopped, start=kind != "ollama")
    try:
        # Exactly one request: a failure (also 503 "still loading") is an error, never a second send.
        code, data = local_http("POST", port, path, body, timeout=timeout, cancel=stopped)
    finally:
        _remember(local, before)
    if code == 503:
        raise AskError(f"{LOCAL_NAMES[kind]} is still loading the model: ask again in a moment")
"""

PREPARE_OLD = """def _prepare_local(m: LocalModel, env: dict, stopped) -> bool | None:
    \"\"\"Make sure the model's server listens (starting its unit if needed); whether the model was
    loaded before (False: this ask loads it).\"\"\"
    trusted, kind = port_is_trusted(m.port), _kind_of_port(m.port)
    if trusted is False:
        raise AskError(f"port {m.port} is not your model server")
    if trusted:
        return _loaded(kind, m.port, m.model) if kind else None
    if kind is None:
        raise AskError(f"the local model server ({m.provider}) is not running")
"""
PREPARE_NEW = """def _prepare_local(m: LocalModel, env: dict, stopped, start: bool = True) -> bool | None:
    \"\"\"Make sure the model's server listens (starting its unit if needed; start=False: never, a server
    that is down is an error); whether the model was loaded before (False: this ask loads it).\"\"\"
    trusted, kind = port_is_trusted(m.port), _kind_of_port(m.port)
    if trusted is False:
        raise AskError(f"port {m.port} is not your model server")
    if trusted:
        return _loaded(kind, m.port, m.model) if kind else None
    if kind is None or not start:
        raise AskError(f"{LOCAL_NAMES.get(kind) or f'the local model server ({m.provider})'} is not running")
"""
LOCAL_CHANGES = ((RESEND_LOOP, ONE_SEND), (PREPARE_OLD, PREPARE_NEW))


class VendoredCopyTest(unittest.TestCase):
    @unittest.skipUnless((SHARED / ".git").is_dir(), "the shared plugin_ai checkout is not here")
    def test_same_as_shared_1f1692f(self):
        shared = subprocess.run(["git", "-C", str(SHARED), "show", "1f1692f:plugin_ai.py"], capture_output=True,
                                text=True, check=True).stdout
        for old, new in LOCAL_CHANGES:
            self.assertEqual(shared.count(old), 1)
            shared = shared.replace(old, new)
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
