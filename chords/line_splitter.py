"""A line splitter for the engine's stdout that never holds more than ``max_line_chars`` of a line
(port of line_splitter.dart): a longer line is dropped as it arrives (not buffered first), and
splitting resumes at the next line end. ``\\n``, ``\\r`` and ``\\r\\n`` (also split across chunks)
end a line."""

from __future__ import annotations

from typing import Callable

__all__ = ["BoundedLineSplitter"]


class BoundedLineSplitter:
    def __init__(self, max_line_chars: int, on_line: Callable[[str], None]):
        self.max_line_chars = max_line_chars
        self.on_line = on_line
        self._buf: list[str] = []
        self._len = 0
        self._discarding = False
        self._last_was_cr = False

    @property
    def buffered_length(self) -> int:
        """Characters held of the line not yet ended (never above max_line_chars)."""
        return self._len

    @property
    def is_discarding(self) -> bool:
        """Whether the current line is too long and being skipped."""
        return self._discarding

    def _clear(self) -> None:
        self._buf.clear()
        self._len = 0

    def add(self, chunk: str) -> None:
        if not chunk:
            return
        start = 0
        if self._last_was_cr:
            self._last_was_cr = False
            if chunk[0] == "\n":
                start = 1
        seg_start = start
        i = start
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if ch == "\n" or ch == "\r":
                self._append(chunk, seg_start, i)
                if self._discarding:
                    self._discarding = False
                    self._clear()
                else:
                    line = "".join(self._buf)
                    self._clear()
                    self.on_line(line)
                if ch == "\r":
                    if i + 1 < n and chunk[i + 1] == "\n":
                        i += 1
                    elif i + 1 == n:
                        self._last_was_cr = True
                seg_start = i + 1
            i += 1
        if seg_start < n:
            self._append(chunk, seg_start, n)

    def _append(self, chunk: str, start: int, end: int) -> None:
        if self._discarding or end <= start:
            return
        seg_len = end - start
        if self._len + seg_len > self.max_line_chars:
            self._clear()
            self._discarding = True
            return
        self._buf.append(chunk[start:end])
        self._len += seg_len

    def close(self) -> None:
        """The stream ended: a last line without a line end is given out (unless it was too long)."""
        if not self._discarding and self._len > 0:
            trailing = "".join(self._buf)
            self._clear()
            self.on_line(trailing)
        self.reset()

    def reset(self) -> None:
        self._clear()
        self._discarding = False
        self._last_was_cr = False
