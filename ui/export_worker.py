"""Exports write off the GTK main loop.

What an export needs from the open song (the PDF's bytes, the ChordPro text, the file name) is read
on the loop; opening the export folder and writing the files (``open_export_folder``, O_EXCL
creation, fsync, a rename over a file the chooser picked) runs in a worker thread, so a slow disk,
a network folder or a large PDF never freezes the window. ``on_done`` / ``on_error`` run back on
the loop (asyncio on GLib's main loop), where the notice is shown.
"""
from __future__ import annotations

import asyncio


def write_off_loop(write, on_done, on_error) -> asyncio.Task:
    """Runs ``write()`` in a worker thread; then ``on_done(result)`` or ``on_error(exception)`` on
    the main loop. The Task resolves to what that callback returns."""
    from ui.model import spawn

    async def go():
        try:
            result = await asyncio.to_thread(write)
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
