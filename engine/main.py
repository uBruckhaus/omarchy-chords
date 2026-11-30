"""chords-engine: audio engine of Chords (port of ``main.rs``).

A long-running child process speaking JSON lines on stdin/stdout (see
``maprisma-chords/engine/README.md``). It exits when stdin closes, on
``quit``, on a broken stdout pipe, or when the parent process dies
(``PR_SET_PDEATHSIG``). Run as ``/usr/bin/python3 -I engine/main.py``.
"""

import os
import signal
import sys

# -I drops the script's folder from sys.path: add the plugin root explicitly.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

PR_SET_PDEATHSIG = 1


def die_with_parent() -> None:
    """Ask the kernel to send SIGTERM when the parent dies; exit at once if the
    parent is already gone."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        parent = os.getppid()
        libc.prctl(PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)
        if os.getppid() != parent:
            os._exit(0)
    except (OSError, AttributeError):
        pass


def _watch_parent(leave) -> None:
    """Belt and braces for PR_SET_PDEATHSIG: a signal may reach a thread other
    than the one blocked on stdin, so also poll the parent id."""
    import threading
    import time

    parent = os.getppid()

    def run():
        while True:
            time.sleep(0.5)
            if os.getppid() != parent:
                leave()

    threading.Thread(target=run, name="parent-watch", daemon=True).start()


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--version" in argv or "-V" in argv:
        from engine.engine import VERSION
        print(f"chords-engine {VERSION}")
        return 0
    die_with_parent()
    from engine import fsutil
    from engine.engine import QUIT, Engine
    from engine.protocol import BAD_REQUEST, EOF, MAX_LINE, TOO_LONG_LINE, EngineError, Out, error_reply

    def leave(*_args):
        # Signal handler and parent-watch exit: never block on a lock here
        # (the main thread may hold it inside cleanup_all when SIGTERM lands).
        fsutil.cleanup_all_now()
        os._exit(0)

    signal.signal(signal.SIGTERM, leave)
    signal.signal(signal.SIGINT, leave)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)  # a broken pipe is an EPIPE write error
    _watch_parent(leave)
    # The protocol owns the real stdout; anything else that prints (a library,
    # a stray debug line) goes to stderr instead of corrupting the JSON lines.
    proto_fd = os.dup(1)
    os.set_inheritable(proto_fd, False)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    out = Out.stdout(proto_fd)
    engine = Engine(out)
    stdin = sys.stdin.buffer
    from engine.protocol import read_bounded_line
    while True:
        try:
            line = read_bounded_line(stdin, MAX_LINE)
        except OSError:
            break
        if line is EOF:
            break
        if line is TOO_LONG_LINE:
            out.send(error_reply(None, EngineError(BAD_REQUEST, f"line longer than {MAX_LINE} bytes")))
            continue
        if engine.handle_line(line) == QUIT:
            break
    # Remove half-written downloads / recordings before leaving.
    fsutil.cleanup_all()
    # Microphone (tuner), reference tone and playback stop cleanly.
    try:
        engine.close(1.0)
    except Exception:  # noqa: BLE001
        pass
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
