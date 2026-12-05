"""Everything another program offers the window is read bounded (marketplace review class "unbounded
GTK drop reads / native text paste"): app_look.read_stream_bounded against an endless and a stalled
stream, the text fields' own paste and drop targets replaced, the window's drop target reading the
offer itself, and the bar status title free of markup. Offscreen on a private gtk4-broadwayd (never
the user's desktop; skipped without broadway)."""
from __future__ import annotations

import json
import os
import threading
import time
import types
import unittest

from tests.ui_shell.helpers import TempHome, broadway_display

DISPLAY = broadway_display()


def _pipe_stream():
    """(Gio input stream on a pipe's read end, the write end's fd)."""
    r, w = os.pipe()
    try:
        import gi
        gi.require_version("GioUnix", "2.0")
        from gi.repository import GioUnix
        stream = GioUnix.InputStream.new(r, True)
    except (ImportError, ValueError, AttributeError):
        from gi.repository import Gio
        stream = Gio.UnixInputStream.new(r, True)
    return stream, w


def _spin(until, seconds: float) -> bool:
    from gi.repository import GLib
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if until():
            return True
        ctx.iteration(False)
        time.sleep(0.002)
    return until()


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class ReadStreamBoundedTest(unittest.TestCase):
    def read(self, stream, limit, timeout):
        from ui.app_look import read_stream_bounded
        calls = []
        read_stream_bounded(stream, limit, lambda data, problem: calls.append((data, problem)), timeout)
        self.assertTrue(_spin(lambda: calls, timeout + 5), "done was never called")
        _spin(lambda: False, 0.05)
        self.assertEqual(len(calls), 1, "done must be called exactly once")
        return calls[0]

    def test_whole_short_stream(self):
        from gi.repository import Gio, GLib
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(b"https://youtu.be/abcdefghijk"))
        self.assertEqual(self.read(stream, 1024, 2.0), (b"https://youtu.be/abcdefghijk", None))

    def test_endless_stream_stops_at_the_limit(self):
        stream, w = _pipe_stream()
        stop = threading.Event()

        def flood():
            block = b"x" * 65536
            try:
                while not stop.is_set():
                    os.write(w, block)
            except OSError:
                pass
        t = threading.Thread(target=flood, daemon=True)
        t.start()
        try:
            started = time.monotonic()
            data, problem = self.read(stream, 256 * 1024, 5.0)
            self.assertIsNone(data)
            self.assertEqual(problem, "too_long")
            self.assertLess(time.monotonic() - started, 4.0)
        finally:
            stop.set()
            try:
                os.close(w)
            except OSError:
                pass
            t.join(2)

    def test_stalled_stream_ends_at_the_deadline(self):
        stream, w = _pipe_stream()
        os.write(w, b"a few bytes, then nothing (the writer keeps the pipe open)")
        try:
            started = time.monotonic()
            data, problem = self.read(stream, 1024 * 1024, 0.4)
            self.assertIsNone(data)
            self.assertEqual(problem, "timeout")
            self.assertLess(time.monotonic() - started, 3.0)
        finally:
            os.close(w)

    def test_drip_feed_cannot_outlast_the_deadline(self):
        stream, w = _pipe_stream()
        stop = threading.Event()

        def drip():
            try:
                while not stop.is_set():
                    os.write(w, b"x")
                    time.sleep(0.02)
            except OSError:
                pass
        t = threading.Thread(target=drip, daemon=True)
        t.start()
        try:
            data, problem = self.read(stream, 1024 * 1024, 0.5)
            self.assertIsNone(data)
            self.assertEqual(problem, "timeout")
        finally:
            stop.set()
            t.join(2)
            os.close(w)


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class TextFieldGuardTest(unittest.TestCase):
    def controllers(self, w):
        from gi.repository import Gtk
        lst = w.observe_controllers()
        return [lst.get_item(i) for i in range(lst.get_n_items())]

    def test_fields_lose_their_own_drop_target_and_keep_a_cap(self):
        from gi.repository import Gtk
        from ui.app_look import guard_text_field
        for w in (Gtk.Entry(), Gtk.SearchEntry(), Gtk.TextView()):
            target = w.get_delegate() if isinstance(w, Gtk.Editable) else w
            self.assertTrue(any(isinstance(c, (Gtk.DropTarget, Gtk.DropTargetAsync)) for c in self.controllers(target)))
            self.assertIs(guard_text_field(w, max_chars=50), w)
            guard_text_field(w, max_chars=50)        # idempotent: one paste handler only
            self.assertFalse(any(isinstance(c, (Gtk.DropTarget, Gtk.DropTargetAsync)) for c in self.controllers(target)))
            if isinstance(target, Gtk.Text):
                self.assertEqual(target.get_max_length(), 50)

    def paste(self, widget, clipboard_text: str, limit: int):
        """Puts `clipboard_text` on the clipboard, emits paste-clipboard (Ctrl+V, Shift+Insert and the
        menu's Paste all do) and waits for the bounded read."""
        from gi.repository import Gtk
        from ui.app_look import guard_text_field
        window = Gtk.Window()
        window.set_child(widget)
        guard_text_field(widget, paste_limit=limit)
        widget.get_clipboard().set(clipboard_text)
        target = widget.get_delegate() if isinstance(widget, Gtk.Editable) else widget
        target.emit("paste-clipboard")
        _spin(lambda: False, 0.6)
        window.destroy()

    def test_bounded_paste_inserts_a_short_text_on_one_line(self):
        from gi.repository import Gtk
        entry = Gtk.Entry()
        self.paste(entry, "G C\r\nD <img src=\"http://example.invalid/x.png\">", 4096)
        text = entry.get_text()
        self.assertIn("G C", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("\r", text)

    def test_paste_over_the_limit_inserts_nothing(self):
        from gi.repository import Gtk
        entry = Gtk.Entry()
        self.paste(entry, "y" * 20000, 4096)
        self.assertEqual(entry.get_text(), "")
        view = Gtk.TextView()
        self.paste(view, "z" * 20000, 4096)
        buf = view.get_buffer()
        self.assertEqual(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True), "")

    def test_text_view_paste_keeps_lines(self):
        from gi.repository import Gtk
        view = Gtk.TextView()
        self.paste(view, "{title: Demo}\n[G]One [C]two\n", 4096)
        buf = view.get_buffer()
        self.assertEqual(buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True), "{title: Demo}\n[G]One [C]two\n")


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class WindowDropTest(unittest.TestCase):
    def test_window_drop_target_reads_the_offer_itself(self):
        from gi.repository import Gtk
        from ui.home import DROP_MIMES, ChordsHome
        fake = types.SimpleNamespace(_drag_accept=lambda *a: True, _drag_enter=lambda *a: 0,
                                     _drop=lambda *a: True, drop_overlay=Gtk.Box())
        box = Gtk.Box()
        ChordsHome._install_drop(fake, box)
        lst = box.observe_controllers()
        ctrls = [lst.get_item(i) for i in range(lst.get_n_items())]
        self.assertFalse(any(isinstance(c, Gtk.DropTarget) for c in ctrls), "GTK would read the drop whole")
        drops = [c for c in ctrls if isinstance(c, Gtk.DropTargetAsync)]
        self.assertEqual(len(drops), 1)
        self.assertEqual(sorted(drops[0].get_formats().get_mime_types()), sorted(DROP_MIMES))

    def test_parse_drop(self):
        from ui.home import MAX_DROP_FILES, MAX_SHEET_CHARS, parse_drop
        files, text = parse_drop("# comment\r\nfile:///home/u/Music/a%20b.flac\r\nhttps://youtu.be/abcdefghijk\r\n"
                                 "file://otherhost/etc/passwd\r\nfile:///tmp/x%00y\r\njavascript:alert(1)\r\n",
                                 "text/uri-list")
        self.assertEqual(files, ["/home/u/Music/a b.flac", "https://youtu.be/abcdefghijk"])
        self.assertIsNone(text)
        files, _ = parse_drop("\n".join(f"file:///tmp/{i}.wav" for i in range(500)), "text/uri-list")
        self.assertEqual(len(files), MAX_DROP_FILES)
        files, text = parse_drop("a" * (MAX_SHEET_CHARS + 50), "text/plain;charset=utf-8")
        self.assertEqual(files, [])
        self.assertEqual(len(text), MAX_SHEET_CHARS + 1)


@unittest.skipUnless(DISPLAY, "gtk4-broadwayd is not available")
class StatusTitleTest(unittest.TestCase):
    def test_bar_status_title_has_no_markup_or_control_characters(self):
        from ui.app import ChordsApp
        with TempHome() as home:
            path = os.path.join(home.dir, "status.json")
            os.environ["CHORDS_STATUS_FILE"] = path
            try:
                song = types.SimpleNamespace(title='Song <img src="http://example.invalid/t.png"> & Co\r\n\x1b[31m'
                                                   + "x" * 400)
                model = types.SimpleNamespace(practice=None, busy=False, job=None, current=song, microphone_active=False)
                fake = types.SimpleNamespace(offscreen=False, model=model, window=None, _status=None,
                                             _watch_practice=lambda: None)
                ChordsApp.write_status(fake)
                with open(path, encoding="utf-8") as f:
                    title = json.load(f)["title"]
            finally:
                os.environ.pop("CHORDS_STATUS_FILE", None)
        self.assertTrue(title.startswith("Song "))
        for bad in "<>&\r\n\x1b":
            self.assertNotIn(bad, title)
        self.assertLessEqual(len(title), 160)


if __name__ == "__main__":
    unittest.main()
