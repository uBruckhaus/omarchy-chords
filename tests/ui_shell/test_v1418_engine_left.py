"""1.4.18 (#16363 review, Medium on 6f6929c): closing the window no longer clears the bar icon while the
engine process may still run, and a new window does not clear it either. `EngineClient.dispose_sync`
returns the (pid, start time) of an engine it could not confirm reaped; `do_shutdown` writes it as
`"left_engine": {"microphone": true, "pid", "starttime"}` (`pidfile.left_engine_entry`) instead of
dropping it, and a new window carries that entry over into its own status while /proc/<pid>/stat still has
that start time (`pidfile.carried_left_engine`, `pidfile.alive_left_engine`). BarWidget.qml checks the entry
with the same /proc read on the same timer and stays green while that process lives. No window, no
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


DEAD_PID = 2 ** 22 + 1                   # above pid_max: never a process


class StatusTests(unittest.TestCase):
    def entry(self, pid=None, start=None):
        import pidfile
        pid = os.getpid() if pid is None else pid
        return pidfile.left_engine_entry(pid, _starttime(os.getpid()) if start is None else start)

    def test_entry_keeps_the_microphone_on_for_that_process(self):
        import pidfile
        self.assertEqual(pidfile.left_engine_entry(4242, "123"), {"microphone": True, "pid": 4242, "starttime": "123"})

    def test_alive_only_with_the_same_start_time(self):
        import pidfile
        live = self.entry()
        self.assertEqual(pidfile.alive_left_engine(live), live)
        self.assertIsNone(pidfile.alive_left_engine(self.entry(start="1")))          # pid reused
        self.assertIsNone(pidfile.alive_left_engine(self.entry(pid=DEAD_PID)))       # gone
        for bad in (None, {}, "x", {"pid": "1", "starttime": "2"}, {"pid": True, "starttime": "2"},
                    {"pid": os.getpid(), "starttime": ""}, {"pid": -1, "starttime": "2"}):
            self.assertIsNone(pidfile.alive_left_engine(bad), bad)

    def carried(self, content):
        import pidfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "chords-status.json"
            if content is not None:
                path.write_text(content, encoding="utf-8")
            return pidfile.carried_left_engine(path)

    def test_a_new_window_carries_a_live_left_engine(self):
        live = self.entry()
        self.assertEqual(self.carried(json.dumps({"running": False, "left_engine": live})), live)

    def test_a_new_window_drops_a_gone_or_reused_one(self):
        self.assertIsNone(self.carried(json.dumps({"left_engine": self.entry(pid=DEAD_PID)})))
        self.assertIsNone(self.carried(json.dumps({"left_engine": self.entry(start="1")})))
        for content in (None, "", "not json", "[]", json.dumps({"running": True}),
                        json.dumps({"left_engine": self.entry()}) + " " * 70000):
            self.assertIsNone(self.carried(content))


class AppWiringTests(unittest.TestCase):
    """ui/app.py (GTK, so read as source, never imported)."""

    @staticmethod
    def function_source(name):
        text = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(text, node)
        raise AssertionError(name)

    def test_shutdown_passes_the_engine_left_running(self):
        src = self.function_source("do_shutdown")
        self.assertIn("engine_left_running", src)
        self.assertIn("self.write_status(force_stop=True, engine_left=left)", src)
        self.assertLess(src.index("self.model.dispose()"), src.index("engine_left_running"))

    def test_every_status_carries_the_left_engine(self):
        src = self.function_source("write_status")
        # the first write reads what the last window left, before it replaces the file
        self.assertIn("pidfile.carried_left_engine(path)", src)
        self.assertLess(src.index("pidfile.carried_left_engine(path)"), src.index("atomic_private_write"))
        self.assertIn("pidfile.alive_left_engine(", src)
        self.assertIn("pidfile.left_engine_entry(*engine_left)", src)
        self.assertIn('"left_engine": left', src)
        self.assertIn("self._status_final", src)

    def test_the_status_file_is_never_deleted(self):
        text = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"status_file\(\)\)?\.unlink|os\.(remove|unlink)\([^)]*status")


QJS = shutil.which("qjs")


@unittest.skipUnless(QJS, "qjs is not installed")
class BarCheckTests(unittest.TestCase):
    """BarWidget.qml's own readStatus/readProc/readLeftProc and its `live`/`active`, run in qjs."""

    @staticmethod
    def js_function(src, name):
        start = src.index(f"function {name}(")
        depth, i = 0, src.index("{", start)
        while True:
            depth += {"{": 1, "}": -1}.get(src[i], 0)
            i += 1
            if depth == 0:
                return src[start:i]

    def run_bar(self, status, window_stat, engine_stat):
        """`*_stat`: the text of /proc/<pid>/stat of the window / the left engine, None = unreadable."""
        qml = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")
        live = re.search(r"readonly property bool live: (.*)", qml).group(1)
        active = re.search(r"\n    active: (.*)", qml).group(1)
        tip = re.search(r"tooltipText: (.*?)\n\n", qml, re.S).group(1)

        # an unreadable /proc file is what onLoadFailed handles: that process counts as gone
        window_js = f"root.readProc({json.dumps(window_stat)});" if window_stat is not None else "root.processAlive = false;"
        engine_js = f"root.readLeftProc({json.dumps(engine_stat)});" if engine_stat is not None else "root.leftAlive = false;"
        script = "\n".join([
            "const root = {statusPid: '', statusStart: '', processAlive: true, leftPid: '', leftStart: '',",
            "              leftAlive: false, t: (k, a) => k};",
            "const procFile = {reload() {}}; const leftProcFile = {reload() {}};",
            "root.readStatus = " + self.js_function(qml, "readStatus").replace("function readStatus", "function"),
            "root.readProc = " + self.js_function(qml, "readProc").replace("function readProc", "function"),
            "root.readLeftProc = " + self.js_function(qml, "readLeftProc").replace("function readLeftProc", "function"),
            f"root.readStatus({json.dumps(json.dumps(status))});",
            f"if (root.statusPid !== '') {{ {window_js} }}",
            f"if (root.leftPid !== '') {{ {engine_js} }}",
            f"root.live = {live};",
            f"console.log(JSON.stringify({{active: !!({active}), tip: {tip}}}));",
        ])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "bar.js"
            path.write_text(script, encoding="utf-8")
            out = subprocess.run([QJS, str(path)], capture_output=True, text=True, timeout=10, check=True)
        return json.loads(out.stdout)

    @staticmethod
    def stat(pid, start):
        fields = ["S"] + ["0"] * 18 + [start] + ["0"] * 10
        return f"{pid} (x) " + " ".join(fields) + "\n"

    @staticmethod
    def window(**kw):
        status = {"running": True, "visible": True, "playing": False, "busy": False, "listening": False,
                  "microphone": False, "title": "", "pid": 1000, "starttime": "50"}
        status.update(kw)
        return status

    def left(self, **kw):
        import pidfile
        return self.window(left_engine=pidfile.left_engine_entry(4242, "123"), **kw)

    def test_green_while_the_left_engine_lives_under_an_idle_window(self):
        r = self.run_bar(self.left(), self.stat(1000, "50"), self.stat(4242, "123"))
        self.assertEqual(r, {"active": True, "tip": "microphone"})

    def test_green_while_the_left_engine_lives_after_the_window_ended(self):
        r = self.run_bar(self.left(running=False), None, self.stat(4242, "123"))
        self.assertEqual(r, {"active": True, "tip": "microphone"})

    def test_plain_once_the_left_engine_is_gone(self):
        self.assertFalse(self.run_bar(self.left(), self.stat(1000, "50"), None)["active"])

    def test_plain_when_the_left_engines_pid_was_reused(self):
        self.assertFalse(self.run_bar(self.left(), self.stat(1000, "50"), self.stat(4242, "999"))["active"])

    def test_the_windows_own_microphone_still_shows(self):
        r = self.run_bar(self.window(microphone=True), self.stat(1000, "50"), None)
        self.assertEqual(r, {"active": True, "tip": "microphone"})

    def test_an_idle_window_is_plain(self):
        self.assertFalse(self.run_bar(self.window(), self.stat(1000, "50"), None)["active"])

    def test_the_left_engine_is_checked_on_the_same_timer(self):
        qml = (ROOT / "BarWidget.qml").read_text(encoding="utf-8")
        timer = qml[qml.index("Timer {"):qml.index("BarIconButton {")]
        self.assertIn("leftProcFile.reload()", timer)
        self.assertEqual(qml.count("Timer {"), 1)


class ShutdownOrderTests(unittest.TestCase):
    """agy r1 Medium: a signal or a kill during the blocking `dispose_sync` must not leave the bar plain
    while the engine lives: the running engine is in the status before anything blocks or resets the
    signals, and the signals are ignored for the rest of the shutdown."""

    def test_the_running_engine_is_reported_by_the_client(self):
        from ui.core_bridge import EngineClient
        c = EngineClient(["/nonexistent-chords-engine"])
        self.assertIsNone(c.process_identity())
        c._proc = _Proc(reaped=False)
        self.assertEqual(c.process_identity(), (os.getpid(), _starttime(os.getpid())))
        c._proc.returncode = 0                        # exited and reaped
        self.assertIsNone(c.process_identity())
        c._proc = _Proc(reaped=False)
        c._proc.pid = DEAD_PID
        self.assertIsNone(c.process_identity())

    def test_the_model_passes_it_on(self):
        from ui.model import ChordsModel

        class Running(FakeEngine):
            def process_identity(self):
                return (4242, "123")
        with TempHome():
            m = ChordsModel(make_services(Running()))
            self.assertIsNone(m.engine_process())     # no engine made yet
            m.engine  # noqa: B018
            self.assertEqual(m.engine_process(), (4242, "123"))
            m.dispose()
            m2 = ChordsModel(make_services(FakeEngine()))
            m2.engine  # noqa: B018
            self.assertIsNone(m2.engine_process())    # a stand-in without it
            m2.dispose()

    def test_shutdown_reports_the_engine_first_and_ignores_signals(self):
        src = AppWiringTests.function_source("do_shutdown")
        first = src.index("self.write_status(engine_left=self.model.engine_process())")
        for later in ("self.save_size()", "GLib.source_remove(source)", "self.model.dispose()"):
            self.assertLess(first, src.index(later), later)
        ignore = src.index("signal.signal(sig, signal.SIG_IGN)")
        self.assertLess(src.rindex("GLib.source_remove(source)"), ignore)
        self.assertLess(ignore, src.index("self.home.dispose_pages()"))
        self.assertLess(ignore, src.index("self.model.dispose()"))
        for name in ("SIGUSR1", "SIGTERM", "SIGINT", "SIGHUP"):
            self.assertIn(f"signal.{name}", src[src.rindex("GLib.source_remove(source)"):ignore])


class LowTests(unittest.TestCase):
    """agy r1 Lows: /proc reads are ASCII, bounded and never raise; the carried status file must be ours."""

    def test_process_starttime_survives_a_non_utf8_name(self):
        import pidfile
        # a process may only rename itself: this test process, renamed back afterwards
        comm = Path("/proc/self/comm")
        name = comm.read_bytes().rstrip(b"\n")
        expected = _starttime(os.getpid())
        try:
            comm.write_bytes(b"\xff\xfe x)")
            self.assertIn(b"\xff", Path(f"/proc/{os.getpid()}/stat").read_bytes())
            self.assertEqual(pidfile.process_starttime(os.getpid()), expected)
        finally:
            comm.write_bytes(name)

    def test_process_starttime_never_raises(self):
        import pidfile
        from unittest import mock
        for error in (ValueError("x"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), MemoryError()):
            with mock.patch("builtins.open", side_effect=error):
                self.assertEqual(pidfile.process_starttime(os.getpid()), "")

    def test_process_starttime_reads_a_bounded_ascii_text(self):
        src = (ROOT / "pidfile.py").read_text(encoding="utf-8")
        body = src[src.index("def process_starttime"):src.index("\ndef ", src.index("def process_starttime") + 1)]
        self.assertIn('encoding="ascii", errors="replace"', body)
        self.assertIn(".read(4096)", body)

    def carried(self, content, **patch):
        import pidfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "chords-status.json"
            path.write_text(content, encoding="utf-8")
            if not patch:
                return pidfile.carried_left_engine(path)
            real = os.stat(path)
            fake = os.stat_result((real.st_mode, real.st_ino, real.st_dev, real.st_nlink, patch["uid"],
                                   real.st_gid, real.st_size, 0, 0, 0))
            with mock.patch("pidfile.os.fstat", return_value=fake):
                return pidfile.carried_left_engine(path)

    def test_a_status_file_of_another_user_is_ignored(self):
        import pidfile
        live = json.dumps({"left_engine": pidfile.left_engine_entry(os.getpid(), _starttime(os.getpid()))})
        self.assertIsNotNone(self.carried(live))
        self.assertIsNone(self.carried(live, uid=os.getuid() + 1))

    def test_deeply_nested_json_is_ignored(self):
        from unittest import mock
        for error in (RecursionError(), ValueError("x")):
            with mock.patch("pidfile.json.loads", side_effect=error):
                self.assertIsNone(self.carried("[[1]]"))


if __name__ == "__main__":
    unittest.main()
