#!/usr/bin/env python3
"""Chords: a normal application window (class org.omarchy.chords) — the Python + GTK 4 port of
Maprisma Chords. Started (once) by chords-toggle; see ui/app.py.

`chords_app.py [--page library|sheet|practice|askAi|settings|help] [--song <library id>] [--last]
[audio file, chord sheet or YouTube link]`
"""
# First of all, before any import that takes time: a second chords-toggle may send SIGUSR1 while the
# window is still starting, and SIGUSR1's default action ends the process. Ignored until ui/app.py
# installs the real handler (GLib's, on the main loop); chords-toggle also starts us with it ignored.
import signal

signal.signal(signal.SIGUSR1, signal.SIG_IGN)

import os  # noqa: E402
import sys  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from ui.app import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
