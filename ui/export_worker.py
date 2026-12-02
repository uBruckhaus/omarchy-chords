"""Exports write off the GTK main loop.

What an export needs from the open song (the PDF's bytes, the ChordPro text, the file name) is read
on the loop; opening the export folder and writing the files (``open_export_folder``, O_EXCL
creation, fsync, a rename over a file the chooser picked) runs in a worker thread, so a slow disk,
a network folder or a large PDF never freezes the window. ``on_done`` / ``on_error`` run back on
the loop (asyncio on GLib's main loop), where the notice is shown.

The writes have their own small thread pool (``MAX_WRITERS`` threads), not asyncio's shared default
one: an export folder on a hung mount can block at most these threads, never other off-loop work
(the AI helper check, rhythm downloads …). While ``MAX_WRITERS`` exports are still being written,
another one is refused at once (``ExportBusy`` through ``on_error``) instead of queueing behind them.
"""
from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

MAX_WRITERS = 2

_lock = threading.Lock()
_pool: ThreadPoolExecutor | None = None
_running = 0


class ExportBusy(RuntimeError):
    """MAX_WRITERS exports are still being written (e.g. the export folder hangs)."""

    def __init__(self):
        from ui.core_bridge import tr
        super().__init__(tr("Another export is still being written; try again in a moment."))


def _executor() -> ThreadPoolExecutor:
    global _pool
    with _lock:
        if _pool is None:
            _pool = ThreadPoolExecutor(max_workers=MAX_WRITERS, thread_name_prefix="chords-export")
        return _pool


def _claim() -> bool:
    global _running
    with _lock:
        if _running >= MAX_WRITERS:
            return False
        _running += 1
        return True


def _release() -> None:
    global _running
    with _lock:
        _running = max(0, _running - 1)


def busy() -> bool:
    """True while MAX_WRITERS exports are still being written."""
    with _lock:
        return _running >= MAX_WRITERS


def _run(write):
    try:
        return write()
    finally:
        _release()           # in the worker thread: a write that never returns keeps its slot


def write_off_loop(write, on_done, on_error) -> asyncio.Task:
    """Runs ``write()`` in the export pool; then ``on_done(result)`` or ``on_error(exception)`` on
    the main loop. The Task resolves to what that callback returns. When MAX_WRITERS writes are
    still running, ``write`` is not run and ``on_error(ExportBusy())`` is called instead."""
    from ui.model import spawn

    async def go():
        if not _claim():
            return on_error(ExportBusy())
        try:
            future = asyncio.get_running_loop().run_in_executor(_executor(), _run, write)
        except BaseException as e:  # the pool could not take it: write never ran, free the slot
            _release()
            if not isinstance(e, Exception):
                raise
            return on_error(e)
        try:
            result = await future
        except Exception as e:  # noqa: BLE001 - shown to the user by on_error
            return on_error(e)
        return on_done(result)
    return spawn(go())


def finished(value=None) -> asyncio.Task:
    """An export that ended before any file work (nothing open, nothing to export): a Task like
    :func:`write_off_loop`'s, already holding ``value``."""
    from ui.model import spawn

    async def go():
        return value
    return spawn(go())
