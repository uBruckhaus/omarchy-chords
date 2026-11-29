"""EfficientAT ``mn10_as`` instrument tagger on ONNX Runtime (optional).

Port of the neural path of Maprisma Chords `engine/src/analysis/tagger.rs`
(tract-onnx there, ``onnxruntime`` here). Same model file, same 128-bin Kaldi
log-mel front end (`tagger_mel.rs` constants), same 10 s windows with a 5 s
hop, same AudioSet label groups and the same `TagTrack` result.

Only used when ``numpy`` and ``onnxruntime`` import (Arch:
``python-onnxruntime-cpu``) and the bundled model is there; otherwise
`tagger.tag_audio` falls back to the hand-made classifier. This module (and
numpy/onnxruntime with it) is imported lazily by `tagger.tagger_kind()`, i.e.
at the first ``hello`` or tagging, never when the engine package loads.

Input: like ``tagger.rs`` (which resamples the original PCM), the engine
streams the file again at 32 kHz into :func:`tag_blocks` (``engine.track_tag``,
cached per track). Only when that is impossible (a direct API call, the file
gone) is the 22 050 Hz analysis copy upsampled here (:func:`tag_audio`); its
mel bands above ~10.5 kHz are then empty.
"""

from __future__ import annotations

import math
import os
import stat
import sys
import threading
from typing import Iterable, Sequence

import numpy as np
import onnxruntime as ort

from .spectrum import Cancelled, check_cancel, report_fraction
from .tagger import InstProbs, TagTrack, TagWindow, stat_of
from .tagger_mel import MEL_BANDS, MEL_WEIGHTS

TAGGER_RATE = 32_000
WIN_SAMPLES = 10 * TAGGER_RATE  # 10 s (320 000 samples)
HOP_SAMPLES = 5 * TAGGER_RATE  # 5 s hop
N_FFT = 1024
WIN_LEN = 800
HOP_LEN = 320
N_MELS = 128
N_FRAMES = 1000  # (320000 - 1 + 1024 - 1024) / 320 + 1

# Exact AudioSet 527-class indices (as tagger.rs, from EfficientAT class_labels_indices.csv).
IDX_GUITAR = (140, 141, 143, 144, 139)  # Guitar, Electric, Acoustic, Steel/slide, Plucked
IDX_VIOLIN = (191,)  # Violin/fiddle (not 189 Bowed string: fires on Double bass)
IDX_FLUTE = (196,)
IDX_KEYS = (153, 154, 152, 155, 157)  # Piano, Electric piano, Keyboard, Organ, Hammond
IDX_SAXOPHONE = (197,)
IDX_TRUMPET = (187,)
IDX_BASS = (142, 194)  # Bass guitar, Double bass
IDX_DRUMS = (162, 163, 165, 168, 171, 172)  # Drum kit, Drum machine, Snare, Bass drum, Cymbal, Hi-hat
IDX_PERCUSSION = (170, 161, 164)  # Tabla, Percussion, Drum
IDX_SINGING = (27, 33, 32)  # Singing, Female singing, Male singing

MODEL_FILENAME = "efficientat-mn10-as-mel.onnx"
MODEL_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models", MODEL_FILENAME)
MAX_MODEL_BYTES = 64 << 20

# One window per ``session.run``: the batch axis is dynamic, but batching is
# not faster on the CPU and 8 windows cost ~110 MB more peak RAM than 1.

#: Resampler margin on each side of a 5 s chunk (seconds of input).
_MARGIN_S = 0.2
#: Start of the resampler's roll-off (fraction of the input Nyquist).
_ROLL_OFF = 0.95

_lock = threading.Lock()
_session_failed = False


def _model_ok(st: os.stat_result) -> bool:
    """The checks of the loader: a non-empty regular file of at most 64 MiB."""
    return stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_MODEL_BYTES


def model_available() -> bool:
    """The bundled model would pass :func:`_read_model` (no load): a regular
    file of a sane size, the last link not followed (agy L5)."""
    try:
        return _model_ok(os.lstat(MODEL_PATH))
    except OSError:
        return False


def _read_model() -> bytes:
    """The model bytes: a regular file, at most 64 MiB, the last link not
    followed, opened without blocking (a FIFO in its place cannot hang)."""
    fd = os.open(MODEL_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not _model_ok(st):
            raise OSError("not a regular model file of a sane size")
        chunks = []
        left = st.st_size
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def intra_op_threads() -> int:
    """Half the CPUs, at most 4: one 10 s window runs in a few ms, and the
    window (GTK) process must stay smooth while the engine analyses."""
    n = os.cpu_count() or 2
    return max(1, min(4, n // 2))


def session_failed() -> bool:
    """A session could not be made once: the model is unusable here."""
    return _session_failed


def open_session() -> "ort.InferenceSession | None":
    """A fresh ONNX Runtime session, ``None`` when it cannot be made (then
    never tried again). Made per tagging run and dropped after it: loading
    takes ~30 ms, while a cached session would keep ~65 MB in the engine for
    its whole life (CR H2)."""
    global _session_failed
    with _lock:
        if _session_failed:
            return None
        try:
            so = ort.SessionOptions()
            so.intra_op_num_threads = intra_op_threads()
            so.inter_op_num_threads = 1
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            so.log_severity_level = 3  # errors only
            # Idle worker threads must not spin between windows.
            so.add_session_config_entry("session.intra_op.allow_spinning", "0")
            return ort.InferenceSession(_read_model(), so, providers=["CPUExecutionProvider"])
        except Exception as e:  # noqa: BLE001 - any failure → the hand-made tagger
            _session_failed = True
            print(f"chords engine: neural tagger unavailable: {e}", file=sys.stderr)
            return None


# ------------------------------------------------------------------ front end
def hann_centered() -> np.ndarray:
    """800-point Hann centred in 1024 (offset 112), float32 like tagger.rs."""
    w = np.zeros(N_FFT, dtype=np.float32)
    off = (N_FFT - WIN_LEN) // 2
    i = np.arange(WIN_LEN, dtype=np.float32)
    w[off:off + WIN_LEN] = 0.5 * (1.0 - np.cos(np.float32(math.tau) * i / np.float32(WIN_LEN - 1)))
    return w


def mel_matrix() -> np.ndarray:
    """Dense (513, 128) float32 projection of the sparse Kaldi mel bank."""
    m = np.zeros((N_FFT // 2 + 1, N_MELS), dtype=np.float32)
    for band, (start_bin, w0, w1) in enumerate(MEL_BANDS):
        m[start_bin:start_bin + (w1 - w0), band] = MEL_WEIGHTS[w0:w1]
    return m


_HANN = hann_centered()
_MEL = mel_matrix()


def compute_log_mel(win: np.ndarray) -> np.ndarray:
    """Exact 128 × 1000 Kaldi log-mel of one 10 s (320 000-sample) 32 kHz clip.

    1. pre-emphasis ``y[t] = x[t+1] − 0.97·x[t]`` (319 999 samples);
    2. reflect padding by 512 on both sides (``torch.stft(center=True)``);
    3. 1000 frames, hop 320, the centred 800-point Hann in 1024, power spectrum;
    4. Kaldi mel bank, ``(ln(acc + 1e-5) + 4.5) · 0.2``; layout ``[mel, frame]``."""
    win = np.asarray(win, dtype=np.float32)
    if win.shape != (WIN_SAMPLES,):
        raise ValueError("a tagger window has 320 000 samples")
    pre = win[1:] - np.float32(0.97) * win[:-1]
    padded = np.pad(pre, N_FFT // 2, mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP_LEN][:N_FRAMES]
    spec = np.fft.rfft(frames * _HANN, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
    mel = power @ _MEL  # (1000, 128)
    out = (np.log(mel + np.float32(1e-5)) + np.float32(4.5)) * np.float32(0.2)
    return np.ascontiguousarray(out.T, dtype=np.float32)


class _Resampler:
    """Band-limited (FFT) resampling of the analysis signal in 5 s chunks, so
    the whole track never exists at 32 kHz (CR H2). Output chunk ``j`` is
    32 kHz samples ``j·160 000 …``; the matching input range plus a 0.2 s
    margin on each side goes through the spectrum and the margin is cut off.
    Only used when the engine cannot stream the file itself at 32 kHz."""

    def __init__(self, x: np.ndarray, rate: int):
        g = math.gcd(rate, TAGGER_RATE)
        self.up = TAGGER_RATE // g
        self.down = rate // g
        if (HOP_SAMPLES * self.down) % self.up:
            raise ValueError(f"sample rate {rate} Hz does not map onto whole 5 s hops")
        self.x = x
        self.hop_in = HOP_SAMPLES * self.down // self.up
        self.margin_in = self.down * max(1, math.ceil(_MARGIN_S * rate / self.down))
        self.margin_out = self.margin_in * self.up // self.down
        #: Length of the whole signal at 32 kHz.
        self.n_out = len(x) * self.up // self.down
        # Raised-cosine roll-off over the top 5 % below the input Nyquist,
        # like the transition band of rubato's / GStreamer's low-pass: a
        # brick wall leaves a hard spectral edge at 11 kHz that the model
        # hears (drums −0.03 on the synthetic band clip).
        n_bins = (self.hop_in + 2 * self.margin_in) // 2 + 1
        f = np.arange(n_bins) / max(1, n_bins - 1)
        self.taper = np.where(f > _ROLL_OFF, 0.5 * (1.0 + np.cos(np.pi * (f - _ROLL_OFF) / (1.0 - _ROLL_OFF))), 1.0)

    def chunks(self):
        for j in range(-(-self.n_out // HOP_SAMPLES)):
            yield self.chunk(j)

    def chunk(self, j: int) -> np.ndarray:
        x = self.x
        s_out = j * HOP_SAMPLES
        n = min(HOP_SAMPLES, self.n_out - s_out)
        if self.up == self.down:
            return np.array(x[s_out:s_out + n], dtype=np.float32)
        s_in = j * self.hop_in - self.margin_in
        n_in = self.hop_in + 2 * self.margin_in
        seg = np.zeros(n_in, dtype=np.float64)
        a = max(0, s_in)
        b = min(len(x), s_in + n_in)
        if b > a:
            seg[a - s_in:b - s_in] = x[a:b]
        n_up = n_in * self.up // self.down
        spec = np.fft.rfft(seg) * self.taper
        out_spec = np.zeros(n_up // 2 + 1, dtype=np.complex128)
        k = min(len(spec), len(out_spec))
        out_spec[:k] = spec[:k]
        y = np.fft.irfft(out_spec, n_up) * (n_up / n_in)
        return y[self.margin_out:self.margin_out + n].astype(np.float32)


def _probs(p: Sequence[float]) -> InstProbs:
    def group_max(idxs) -> float:
        best = 0.0
        for i in idxs:
            if i < len(p):
                v = float(p[i])
                if v > best:  # NaN never wins (f32::max in Rust ignores NaN too)
                    best = v
        return best

    return InstProbs(
        guitar=group_max(IDX_GUITAR),
        violin=group_max(IDX_VIOLIN),
        flute=group_max(IDX_FLUTE),
        keys=group_max(IDX_KEYS),
        saxophone=group_max(IDX_SAXOPHONE),
        trumpet=group_max(IDX_TRUMPET),
        bass=group_max(IDX_BASS),
        drums=group_max(IDX_DRUMS),
        percussion=group_max(IDX_PERCUSSION),
        singing=group_max(IDX_SINGING),
    )


def tag_audio(mono, rate: int, cancel: threading.Event | None) -> TagTrack | None:
    """Tag the analysis signal (mono, ``rate`` Hz) across sliding 10 s
    windows (5 s hop), resampled here to 32 kHz.

    ``None`` when the session cannot be made, the rate does not fit the 5 s
    grid, or nothing could be scored (the caller falls back). A cancel
    raises :class:`Cancelled`."""
    check_cancel(cancel)
    if len(mono) < rate:
        return None
    x = np.frombuffer(mono, dtype=np.float32) if (getattr(mono, "typecode", None) == "f") \
        else np.asarray(mono, dtype=np.float32)
    try:
        rs = _Resampler(x, rate)
    except ValueError:
        return None
    try:
        return tag_blocks(rs.chunks(), cancel, rs.n_out)
    finally:
        del rs, x


class _InputFailed(Exception):
    """An error raised by the ``blocks`` iterator (carried past the model's handler)."""

    def __init__(self, error: BaseException):
        super().__init__(str(error))
        self.error = error


_END = object()


def _next_block(it, cancel: threading.Event | None):
    """The next input block or ``_END``. A cancel while the input decodes is
    :class:`Cancelled`; any other input error is the caller's (agy NM7)."""
    try:
        return next(it, _END)
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001 - re-raised unchanged by tag_blocks
        check_cancel(cancel)
        raise _InputFailed(e) from e


def tag_blocks(blocks: Iterable, cancel: threading.Event | None, expected: int = 0) -> TagTrack | None:
    """Tag a 32 kHz mono stream given block by block (``bytes`` of
    little-endian F32 or float32 arrays), exactly like ``tagger.rs`` tags the
    whole signal: full 10 s windows every 5 s; a signal of at most 10 s is one
    zero-padded window. ``expected`` (samples) only drives the progress.

    ``None`` when the model cannot run (no session, a failing run) or there
    was no input: the caller then uses the hand-made tagger, never this model
    again on other input. A cancel raises :class:`Cancelled` (also while the
    input decodes). An error of the ``blocks`` iterator itself (e.g. the
    engine's ``EngineError`` from ``decode.stream_mono``) is re-raised as it
    is, so the caller can tag another input (agy NM7)."""
    check_cancel(cancel)
    sess = open_session()
    if sess is None:
        return None
    in_name = sess.get_inputs()[0].name
    windows: list[TagWindow] = []
    buf = np.zeros(WIN_SAMPLES, dtype=np.float32)
    fill = 0
    start = 0
    n32 = 0

    def score(win: np.ndarray, s: int, e: int) -> None:
        check_cancel(cancel)
        mel = compute_log_mel(win)[None, None]
        out = sess.run(None, {in_name: mel})[0]
        windows.append(TagWindow(start=s / TAGGER_RATE, end=e / TAGGER_RATE, probs=_probs(out[0])))

    it = iter(blocks)
    try:
        while (blk := _next_block(it, cancel)) is not _END:
            check_cancel(cancel)
            a = np.frombuffer(blk, dtype="<f4") if isinstance(blk, (bytes, bytearray, memoryview)) \
                else np.asarray(blk, dtype=np.float32)
            if not np.isfinite(a).all():
                a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
            # Out-of-range samples (1e30) would overflow the power spectrum to
            # inf/NaN: clamp like the decoder does (agy L4).
            a = np.clip(a, -1.0, 1.0)
            n32 += len(a)
            i = 0
            while i < len(a):
                take = min(len(a) - i, WIN_SAMPLES - fill)
                buf[fill:fill + take] = a[i:i + take]
                fill += take
                i += take
                if fill == WIN_SAMPLES:
                    score(buf, start, start + WIN_SAMPLES)
                    buf[:WIN_SAMPLES - HOP_SAMPLES] = buf[HOP_SAMPLES:]
                    fill = WIN_SAMPLES - HOP_SAMPLES
                    start += HOP_SAMPLES
            if expected > 0:
                report_fraction(n32 / expected)
        if not windows and n32 > 0:
            buf[fill:] = 0.0  # a short track: one window, zero-padded (tagger.rs)
            score(buf, 0, n32)
    except Cancelled:
        raise
    except _InputFailed as w:
        raise w.error from None
    except Exception as e:  # noqa: BLE001 - a failing run → the hand-made tagger
        print(f"chords engine: neural tagger failed: {e}", file=sys.stderr)
        return None
    finally:
        del sess
    check_cancel(cancel)
    if not windows:
        return None
    return TagTrack(
        windows=windows,
        guitar=stat_of([w.probs.guitar for w in windows]),
        violin=stat_of([w.probs.violin for w in windows]),
        flute=stat_of([w.probs.flute for w in windows]),
        keys=stat_of([w.probs.keys for w in windows]),
        saxophone=stat_of([w.probs.saxophone for w in windows]),
        trumpet=stat_of([w.probs.trumpet for w in windows]),
        bass=stat_of([w.probs.bass for w in windows]),
        drums=stat_of([w.probs.drums for w in windows]),
        percussion=stat_of([w.probs.percussion for w in windows]),
        neural=True,
    )
