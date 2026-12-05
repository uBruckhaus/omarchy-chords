"""1.4.18 (#16363 review, Medium on 6f6929c): closing the window no longer clears the bar icon while the
engine process may still run. `EngineClient.dispose_sync` returns the (pid, start time) of an engine it
could not confirm reaped; `do_shutdown` then writes `"microphone": true` with that pid and start time
(`pidfile.engine_left_status`) instead of an idle status. The bar icon's existing /proc/<pid>/stat check
keeps it green while that process lives and plain once it is gone or the pid was reused. No window, no
display, temporary HOME only; the bar's QML functions run in qjs when it is installed."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.ui_shell.helpers import FakeEngine, TempHome, make_services

ROOT = Path(__file__).resolve().parents[2]


def _starttime(pid):
    text = Path(f"/proc/{pid}/stat").read_text()
    return text[text.rfind(")") + 2:].split()[19]


class _Stdin:
    def fileno(self):
        r, w = os.pipe()
        os.close(r)
        self._w = w
        return w

    def write(self, _data):
        pass

    def flush(self):
        pass

    def close(self):
        w = getattr(self, "_w", None)
        if w is not None:
            os.close(w)
            self._w = None


class _Proc:
    """A stand-in process: `reaped` False = every wait times out (it ignores TERM and KILL)."""

    def __init__(self, reaped):
        self.pid = os.getpid()            # a live process, so /proc/<pid>/stat has a start time
        self.reaped = reaped
        self.returncode = None
        self.stdin = _Stdin()
        self.signals = []

    def terminate(self):
        self.signals.append("term")

    def kill(self):
        self.signals.append("kill")

    def wait(self, timeout=None):
        if not self.reaped:
            raise subprocess.TimeoutExpired("engine", timeout)
        self.returncode = -9
        return -9

    def poll(self):
        return self.returncode


class DisposeSyncTests(unittest.TestCase):
    def client(self, proc):
        from ui.core_bridge import EngineClient
        c = EngineClient(["/nonexistent-chords-engine"])
        c._proc = proc
        return c

    def test_an_engine_that_does_not_end_is_reported_with_pid_and_start_time(self):
        proc = _Proc(reaped=False)
        left = self.client(proc).dispose_sync()
        self.assertEqual(proc.signals, ["term", "kill"])
        self.assertEqual(left, (os.getpid(), _starttime(os.getpid())))

    def test_a_reaped_engine_reports_nothing(self):
        self.assertIsNone(self.client(_Proc(reaped=True)).dispose_sync())

    def test_no_engine_reports_nothing(self):
        from ui.core_bridge import EngineClient
        self.assertIsNone(EngineClient(["/nonexistent-chords-engine"]).dispose_sync())

    def test_an_engine_reaped_meanwhile_reports_nothing(self):
        proc = _Proc(reaped=False)
        proc.pid = 2 ** 22 + 1             # above pid_max: no /proc entry, as after the reader reaped it
        self.assertIsNone(self.client(proc).dispose_sync())

    def test_a_second_dispose_still_reports_the_engine(self):
        c = self.client(_Proc(reaped=False))
        first = c.dispose_sync()
        self.assertEqual(c.dispose_sync(), first)


class LeftEngine(FakeEngine):
    def __init__(self, left):
        super().__init__()
        self.left = left

    def dispose_sync(self):
        self.calls.append(("dispose", {}))
        return self.left


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.home = TempHome().__enter__()

    def tearDown(self):
        self.home.__exit__(None, None, None)

    def dispose_with(self, engine):
        from ui.model import ChordsModel
        m = ChordsModel(make_services(engine))
        m.engine  # noqa: B018 - the engine exists (started by a request)
        m.dispose()
        return m

    def test_the_engine_left_running_is_kept(self):
        m = self.dispose_with(LeftEngine((4242, "123")))
        self.assertEqual(m.engine_left_running, (4242, "123"))

    def test_a_reaped_engine_leaves_nothing(self):
        self.assertIsNone(self.dispose_with(LeftEngine(None)).engine_left_running)
        self.assertIsNone(self.dispose_with(FakeEngine()).engine_left_running)


class StatusTests(unittest.TestCase):
    def test_engine_left_status_keeps_the_microphone_on_for_that_process(self):
        import pidfile
        status = pidfile.engine_left_status(4242, "123")
        self.assertIs(status["running"], True)
        self.assertIs(status["microphone"], True)
        self.assertEqual((status["pid"], status["starttime"]), (4242, "123"))
        for key in ("visible", "playing", "busy", "listening"):
            self.assertIs(status[key], False, key)
        json.dumps(status)


class AppWiringTests(unittest.TestCase):
    """ui/app.py (GTK, so read as source, never imported)."""

    @staticmethod
    def function_source(name):
        text = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(text, node)
        raise AssertionError(name)

    def test_shutdown_writes_the_engine_left_running_instead_of_idle(self):
        src = self.function_source("do_shutdown")
        self.assertIn("engine_left_running", src)
        self.assertIn("self.write_status(force_stop=True, engine_left=left)", src)
        self.assertLess(src.index("self.model.dispose()"), src.index("engine_left_running"))

    def test_write_status_uses_the_engine_status_and_writes_nothing_after_it(self):
        src = self.function_source("write_status")
        self.assertIn("pidfile.engine_left_status(*engine_left)", src)
        self.assertIn("self._status_final", src)

    def test_the_status_file_is_never_deleted(self):
        text = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"status_file\(\)\)?\.unlink|os\.(remove|unlink)\([^)]*status")


QJS = shutil.which("qjs")


@unittest.skipUnless(QJS, "qjs is not installed")
class BarCheckTests(unittest.TestCase):
    """BarWidget.qml's own readStatus/readProc/live, run in qjs with a stub `root`."""

    @staticmethod
    def js_function(src, name):
        start = src.index(f"function {name}(")
        depth, i = 0, src.index("{", start)
        while True:
            depth += {"{": 1, "}": -1}.get(src[i], 0)
            i += 1
            if depth == 0:
                return src[start:i]

    def run_bar(self, status, stat):
        """`stat`: the text of /proc/<pid>/stat, or None when it cannot be read."""
        qml = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")
        live = re.search(r"readonly property bool live: (.*)", qml).group(1)
        active = re.search(r"active: (root\.live && .*)", qml).group(1)
        script = "\n".join([
            "const root = {statusPid: '', statusStart: '', processAlive: true};",
            "const procFile = {reload() {}};",
            self.js_function(qml, "readStatus").replace("function readStatus", "function readStatus_"),
            self.js_function(qml, "readProc").replace("function readProc", "function readProc_"),
            "root.readProc = readProc_;",
            f"readStatus_({json.dumps(json.dumps(status))});",
            (f"readProc_({json.dumps(stat)});" if stat is not None else "root.processAlive = false;"),
            f"root.live = {live};",
            f"console.log(JSON.stringify({{active: !!({active}), microphone: root.microphone}}));",
        ])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "bar.js"
            path.write_text(script, encoding="utf-8")
            out = subprocess.run([QJS, str(path)], capture_output=True, text=True, timeout=10, check=True)
        return json.loads(out.stdout)

    @staticmethod
    def stat(start):
        fields = ["S"] + ["0"] * 18 + [start] + ["0"] * 10
        return "4242 (chords-engine) " + " ".join(fields) + "\n"

    def engine_status(self):
        import pidfile
        return pidfile.engine_left_status(4242, "123")

    def test_green_while_the_engine_lives(self):
        self.assertEqual(self.run_bar(self.engine_status(), self.stat("123")), {"active": True, "microphone": True})

    def test_plain_once_the_engine_is_gone(self):
        self.assertFalse(self.run_bar(self.engine_status(), None)["active"])

    def test_plain_when_the_pid_was_reused(self):
        self.assertFalse(self.run_bar(self.engine_status(), self.stat("999"))["active"])

    def test_a_fresh_idle_status_is_plain(self):
        idle = {"running": True, "microphone": False, "pid": 4242, "starttime": "123"}
        self.assertFalse(self.run_bar(idle, self.stat("123"))["active"])


if __name__ == "__main__":
    unittest.main()
