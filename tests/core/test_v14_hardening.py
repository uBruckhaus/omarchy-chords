"""Unit tests for v1.4.0 security, contrast, clipboard, export, and rhythm download hardening."""

from __future__ import annotations

import gzip
import ipaddress
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

import ui_util
from chords.files import open_export_folder, safe_export_name, unlink_if_same_at, write_new_private_at
from chords.rhythm import (
    RhythmError,
    _decode_content_encoding,
    _is_blocked_ip,
    export_preset_json,
    BUILT_IN_RHYTHM_PRESETS,
)
from ui import theme


class ClipboardOverflowTests(unittest.TestCase):
    def test_clipboard_text_returns_none_when_stdout_exceeds_limit(self):
        # Run python3 to emit > MAX_PASTE_TEXT_BYTES in one write (reproducing the old bug where
        # read(65536) dropped the whole chunk and returned "" instead of None).
        oversized = ui_util.MAX_PASTE_TEXT_BYTES + 1024
        cmd = [sys.executable, "-c", f"import sys; sys.stdout.write('a' * {oversized})"]
        out, ok, over = ui_util._read_bounded_output_ex(cmd, max_bytes=ui_util.MAX_PASTE_TEXT_BYTES, timeout=5.0)
        self.assertFalse(ok)
        self.assertTrue(over)
        self.assertEqual(len(out), 0)

        with mock.patch("ui_util._read_bounded_output_ex", return_value=(b"", False, True)):
            self.assertIsNone(ui_util.clipboard_text())
        with mock.patch("ui_util._read_bounded_output_ex", return_value=(b"", False, False)):
            self.assertEqual(ui_util.clipboard_text(), "")
        with mock.patch("ui_util._read_bounded_output_ex", return_value=(b"hello\x07world", True, False)):
            self.assertEqual(ui_util.clipboard_text(), "hello world")


class ExportHardeningTests(unittest.TestCase):
    def test_safe_export_name_strips_controls_and_bidi_while_keeping_utf8_and_spaces(self):
        self.assertEqual(safe_export_name("Café Song"), "Café Song")
        self.assertEqual(safe_export_name("Song\u202efdp.exe"), "Songfdp.exe")
        self.assertEqual(safe_export_name("Zero\u200bWidth\u2066Iso"), "ZeroWidthIso")
        self.assertEqual(safe_export_name("A\x7fB\x85C\x9fD"), "A B C D")
        self.assertEqual(safe_export_name("../../etc/passwd"), "song")
        self.assertEqual(safe_export_name(".hidden", fallback="rhythm"), "rhythm")

    def test_open_export_folder_never_silently_chmods_and_rejects_shared_or_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Missing dir is created 0o700
            new_dir = os.path.join(tmp, "new_export")
            fd = open_export_folder(new_dir)
            os.close(fd)
            self.assertEqual(stat.S_IMODE(os.stat(new_dir).st_mode), 0o700)

            # Existing 0o755 dir is allowed without modifying its mode
            dir755 = os.path.join(tmp, "user_755")
            os.mkdir(dir755, 0o755)
            os.chmod(dir755, 0o755)
            fd = open_export_folder(dir755)
            try:
                ident = write_new_private_at(fd, "test.pdf", b"%PDF")
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(dir755, "test.pdf")).st_mode), 0o600)
                unlink_if_same_at(fd, "test.pdf", ident)
                self.assertFalse(os.path.exists(os.path.join(dir755, "test.pdf")))
            finally:
                os.close(fd)
            self.assertEqual(stat.S_IMODE(os.stat(dir755).st_mode), 0o755)

            # Group-writable 0o775 dir is refused with actionable message and untouched
            dir775 = os.path.join(tmp, "shared_775")
            os.mkdir(dir775, 0o775)
            os.chmod(dir775, 0o775)
            try:
                with self.assertRaises(PermissionError) as ctx:
                    open_export_folder(dir775)
                self.assertIn("chmod 700", str(ctx.exception))
                self.assertEqual(stat.S_IMODE(os.stat(dir775).st_mode), 0o775)
            finally:
                os.chmod(dir775, 0o700)

            # Symlinked folder is refused via O_NOFOLLOW
            link = os.path.join(tmp, "link_dir")
            os.symlink(new_dir, link)
            with self.assertRaises(OSError):
                open_export_folder(link)


class RhythmDownloadHardeningTests(unittest.TestCase):
    def test_blocked_cidr_ranges_include_new_v4_and_v6_blocks(self):
        for addr in ("192.88.99.1", "192.88.99.254", "2001:1::1", "2001:1ff::1", "3fff::1", "3fff:fff::1"):
            self.assertTrue(_is_blocked_ip(ipaddress.ip_address(addr)), addr)
        self.assertFalse(_is_blocked_ip(ipaddress.ip_address("93.184.216.34")))
        self.assertFalse(_is_blocked_ip(ipaddress.ip_address("2606:2800:220:1:248:1893:25c8:1946")))

    def test_bounded_gzip_decompression_and_unknown_encoding_rejection(self):
        raw_json = export_preset_json(BUILT_IN_RHYTHM_PRESETS[0]).encode("utf-8")
        gz = gzip.compress(raw_json)
        self.assertEqual(_decode_content_encoding(gz, {"content-encoding": "gzip"}, 512 * 1024), raw_json)
        self.assertEqual(_decode_content_encoding(gz, {"content-encoding": "x-gzip"}, 512 * 1024), raw_json)
        self.assertEqual(_decode_content_encoding(raw_json, {"content-encoding": "identity"}, 512 * 1024), raw_json)

        # Gzip bomb: tiny compressed bytes expanding past max_bytes must fail bounded
        bomb = gzip.compress(b"A" * (600 * 1024))
        self.assertLess(len(bomb), 4096)
        with self.assertRaises(RhythmError) as ctx:
            _decode_content_encoding(bomb, {"content-encoding": "gzip"}, 512 * 1024)
        self.assertEqual(ctx.exception.code, "response_too_large")

        # Unknown Content-Encoding is rejected
        for enc in ("br", "deflate", "zstd", "gzip, gzip"):
            with self.assertRaises(RhythmError) as ctx2:
                _decode_content_encoding(raw_json, {"content-encoding": enc}, 512 * 1024)
            self.assertEqual(ctx2.exception.code, "http_error")

        # Corrupt gzip is rejected
        with self.assertRaises(RhythmError) as ctx3:
            _decode_content_encoding(b"not-gzip", {"content-encoding": "gzip"}, 512 * 1024)
        self.assertEqual(ctx3.exception.code, "invalid_payload")


class WcagContrastAndFocusCssTests(unittest.TestCase):
    def test_on_color_uses_true_wcag_crossover_around_0179(self):
        # #767676 has relative luminance ~0.181 (> 0.179) -> black gives higher WCAG contrast
        self.assertEqual(theme.on_color("#767676"), "#000000")
        # #757575 has relative luminance ~0.178 (< 0.179) -> white gives higher WCAG contrast
        self.assertEqual(theme.on_color("#757575"), "#ffffff")
        # Bright orange/yellow/green must get black, not white (old > 0.4 luminance bug failed here!)
        self.assertEqual(theme.on_color("#ed8b00"), "#000000")
        self.assertEqual(theme.on_color("#4caf50"), "#000000")
        self.assertEqual(theme.on_color("#1b5e20"), "#ffffff")
        # Every sampled color achieves >= 4.58:1 contrast with on_color()
        for sample in ("#000000", "#ffffff", "#757575", "#767676", "#3a944a", "#e5484d", "#ed5b00", "#c88800", "#3584e4"):
            fg = theme.on_color(sample)
            self.assertGreaterEqual(theme.contrast(fg, sample), 4.5, sample)

    def test_theme_css_has_running_button_and_focus_visible(self):
        stylesheet = theme.css()
        self.assertIn(".chords-root button.chords-filled.chords-running", stylesheet)
        self.assertIn(":focus-visible", stylesheet)
        self.assertIn("outline: 2px solid", stylesheet)


if __name__ == "__main__":
    unittest.main()
