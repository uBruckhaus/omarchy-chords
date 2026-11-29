"""Shared helpers for the engine tests: temp dirs, WAV writers, GStreamer
file generation, a harness around :class:`engine.engine.Engine`, a fake
capture backend and a fake analysis module. Never a real sound device:
playback goes to ``fakesink`` (set before any Engine is created)."""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import struct
import tempfile
import threading
import time
import types
from array import array

os.environ["CHORDS_ENGINE_AUDIO_SINK"] = "fakesink"

from engine import capture  # noqa: E402
from engine.engine import Engine  # noqa: E402
from engine.protocol import Out  # noqa: E402


def temp_dir(name: str) -> str:
    return tempfile.mkdtemp(prefix=f"chords-engine-test-{name}-")


def rmtree(d: str) -> None:
    shutil.rmtree(d, ignore_errors=True)


def wav_header(data_len: int, channels: int, rate: int, fmt: int = 1, bits: int = 16) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + data_len) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, fmt, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
            + b"data" + struct.pack("<I", data_len))


def write_wav(path: str, samples, channels: int, rate: int) -> None:
    """16-bit PCM WAV from float samples."""
    a = array("h", (int(round(max(-1.0, min(1.0, s)) * 32767.0)) for s in samples))
    data = a.tobytes()
    with open(path, "wb") as f:
        f.write(wav_header(len(data), channels, rate) + data)


def write_wav_raw(path: str, data: bytes, channels: int, rate: int, fmt: int, bits: int) -> None:
    with open(path, "wb") as f:
        f.write(wav_header(len(data), channels, rate, fmt, bits) + data)


def write_const_wav(path: str, seconds: float, rate: int, channels: int = 1, value: int = 1600) -> None:
    """A long WAV made fast (a constant-ish 16-bit pattern)."""
    frames = int(seconds * rate)
    unit = struct.pack("<h", value) + struct.pack("<h", -value)
    data = (unit * ((frames * channels + 1) // 2))[: frames * channels * 2]
    with open(path, "wb") as f:
        f.write(wav_header(len(data), channels, rate) + data)


def sine(seconds: float, rate: int, freq: float = 440.0, amp: float = 0.5, channels: int = 1) -> list:
    out = []
    for i in range(int(seconds * rate)):
        v = amp * math.sin(2 * math.pi * freq * i / rate)
        out.extend([v] * channels)
    return out


def gst_encode(path: str, enc: str, seconds: float = 2.0, rate: int = 44100, channels: int = 2,
               title: str | None = None, genre: str | None = None) -> bool:
    """Write an encoded test file with GStreamer (``flac``, ``ogg``, ``m4a``). False when an encoder is missing."""
    from engine.decode import gst
    Gst = gst()
    chains = {
        "flac": ["flacenc"],
        "ogg": ["vorbisenc", "oggmux"],
        "m4a": ["avenc_aac", "mp4mux"],
    }[enc]
    for f in chains:
        if Gst.ElementFactory.find(f) is None:
            return False
    n = int(seconds * rate / 1024)
    tags = ",".join(f'{k}=\\"{v}\\"' for k, v in (("title", title), ("genre", genre)) if v)
    tag = (f'! taginject tags="{tags}" ' if tags and Gst.ElementFactory.find("taginject") else "")
    desc = (f"audiotestsrc num-buffers={n} samplesperbuffer=1024 wave=sine freq=440 volume=0.4 "
            f"! audio/x-raw,rate={rate},channels={channels} ! audioconvert {tag}! " + " ! ".join(chains)
            + f" ! filesink location=\"{path}\"")
    pipe = Gst.parse_launch(desc)
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    return msg is not None and msg.type == Gst.MessageType.EOS


class Harness:
    def __init__(self, **kw):
        self.lines: list = []
        self.lock = threading.Lock()

        def w(s):
            with self.lock:
                self.lines.append(json.loads(s))

        self.engine = Engine(Out(w), **kw)

    def close(self):
        self.engine.player.shutdown(2.0)

    def send(self, d):
        return self.engine.handle_line(d if isinstance(d, str) else json.dumps(d))

    def reply(self, rid, timeout: float = 120.0) -> dict:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            with self.lock:
                for v in self.lines:
                    if "event" not in v and v.get("id") == rid and type(v.get("id")) is type(rid):
                        return v
            time.sleep(0.005)
        raise AssertionError(f"no reply for id {rid}")

    def events(self, name: str) -> list:
        with self.lock:
            return [v for v in self.lines if v.get("event") == name]

    def wait_event(self, name: str, timeout: float = 30.0, n: int = 1) -> list:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            ev = self.events(name)
            if len(ev) >= n:
                return ev
            time.sleep(0.005)
        raise AssertionError(f"no {name} event")


class FakeBackend(capture.Backend):
    """Plays a script of blocks from a thread (blocking puts, then the end)."""

    def __init__(self, script, fmt: capture.Format, pace: float = 0.001):
        self.script = list(script)
        self.format = fmt
        self.pace = pace
        self._stop = threading.Event()
        self._th = None

    def start(self, blocks: queue.Queue) -> capture.Format:
        script, self.script = self.script, []

        def run():
            for b in script:
                if self._stop.is_set():
                    return
                while not self._stop.is_set():
                    try:
                        blocks.put(b, timeout=0.05)
                        break
                    except queue.Full:
                        continue
                time.sleep(self.pace)
            if not self._stop.is_set():
                blocks.put(None)

        self._th = threading.Thread(target=run, daemon=True)
        self._th.start()
        return self.format

    def stop(self) -> None:
        self._stop.set()
        if self._th is not None:
            self._th.join(2.0)
            self._th = None


def stereo_tone(secs: float, amp: float, rate: int = 8000) -> array:
    out = array("f")
    for i in range(int(secs * rate)):
        v = amp * math.sin(i * 0.3)
        out.append(v)
        out.append(v)
    return out


def fake_harness(script, fmt=capture.Format(8000, 2), pace: float = 0.001) -> Harness:
    box = {"script": script}

    def factory():
        s, box["script"] = box["script"], []
        return FakeBackend(s or [], fmt, pace)

    return Harness(backend_factory=factory)


class FakeCancelled(Exception):
    pass


def fake_analysis(delay: float = 0.0):
    """A stand-in for ``engine.analysis`` with the contract's API."""
    mod = types.SimpleNamespace(Cancelled=FakeCancelled, calls=[])

    def wait(cancel, progress, stage):
        steps = 10
        for i in range(steps):
            if cancel.is_set():
                raise FakeCancelled()
            progress(stage, i / steps)
            time.sleep(delay / steps)
        progress(stage, 1.0)

    def analyse(x, rate, *, stereo, cancel, progress, capture_level="max"):
        mod.calls.append(("analyse", len(x), rate, stereo is not None, capture_level))
        wait(cancel, progress, "analyse")
        dur = len(x) / rate
        return {"key": {"root": "G", "mode": "major", "confidence": 0.8}, "tempo_bpm": 120.0,
                "tempo_alternatives": [60.0, 240.0], "beats": [0.5, 1.0, 1.5], "downbeats": [0.5],
                "chords": [{"start": 0.0, "end": round(dur, 3), "label": "G", "confidence": 0.9}],
                "tuning_cents": 0.0, "melody": {"notes": [], "sections": [{"start": 0.0, "end": round(dur, 3),
                                                                            "kind": "rhythm"}]},
                "band": {"is_band": False, "instruments": ["chords"], "bass": [], "drums": []}}

    def analyse_melody(x, rate, *, beats=None, key=None, cancel, progress):
        mod.calls.append(("melody", beats, key))
        wait(cancel, progress, "melody")
        return {"notes": [], "sections": [{"start": 0.0, "end": round(len(x) / rate, 3), "kind": "rhythm"}]}

    def analyse_band(x, rate, *, beats, cancel, progress):
        mod.calls.append(("band", beats))
        wait(cancel, progress, "band")
        return {"is_band": False, "instruments": ["chords"], "bass": [], "drums": []}

    mod.analyse = analyse
    mod.analyse_melody = analyse_melody
    mod.analyse_band = analyse_band
    return mod
