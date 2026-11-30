"""Band & instrument analysis: lightweight dual-stream STFT + Wiener HPSS
(Harmonic-Percussive Source Separation) in pure Python.

Port of Maprisma Chords `engine/src/analysis/band.rs`.

- Stream A (1024/512 at 22050 Hz, 128 compressed bands, Wiener HPSS LT=15, LF=11):
  extracts kick, snare, and hi-hat hits with acoustic and track-level guards.
- Stream B (8x zero-phase decimation to 2756.25 Hz, 1024/128, kick-suppressing HPSS
  LT=5, LF=15): extracts playable bass line (MIDI 28..=55, E1..G3) with phantom
  sub-octave rejection, 29-state Viterbi tracking, re-attack splitting, and
  solo-guitar guard.
"""

from __future__ import annotations

import bisect
import math
import threading
from array import array
from dataclasses import dataclass, field
from itertools import chain, repeat
from operator import add, mul
from typing import Any, Sequence

from .chords import FLAT_NAMES, SHARP_NAMES
from .fft import get_rfft_plan, sanitize_samples
from .spectrum import Cancelled, check_cancel, pick_peaks, report_fraction, sub_span
from .tagger import TagTrack

BASS_MIDI_LO: int = 28  # E1 (41.2 Hz)
BASS_MIDI_HI: int = 55  # G3 (196.0 Hz)
N_BASS_NOTES: int = BASS_MIDI_HI - BASS_MIDI_LO + 1  # 28
REST_STATE: int = N_BASS_NOTES
N_STATES: int = N_BASS_NOTES + 1  # 29

N_A: int = 1024
HOP_A: int = 512
BANDS_A: int = 128
LT_A: int = 15
LF_A: int = 11

N_B: int = 1024
HOP_B: int = 128
BIN_B_LO: int = 10
BIN_B_HI: int = 300
N_BINS_B: int = BIN_B_HI - BIN_B_LO + 1  # 291
LT_B: int = 5
LF_B: int = 15


def _r3(x: float) -> float:
    if not math.isfinite(x):  # floor() raises on NaN/Inf
        return 0.0
    if abs(x) >= 1e15:  # no thousandths left to round, and x·1000 could overflow (agy L4)
        return x
    return math.floor(x * 1000.0 + 0.5) / 1000.0 if x >= 0.0 else -math.floor(-x * 1000.0 + 0.5) / 1000.0


def _div_ceil(a: int, b: int) -> int:
    return (a + b - 1) // b


def _band_range_a(b: int) -> tuple[int, int]:
    if b < 32:
        return (1 + b, 2 + b)
    if b < 64:
        i = b - 32
        return (33 + i * 2, 35 + i * 2)
    if b < 96:
        i = b - 64
        return (97 + i * 4, 101 + i * 4)
    i = b - 96
    return (225 + i * 9, 234 + i * 9)


_BAND_RANGES_A: tuple[tuple[int, int, float], ...] = tuple(
    (lo, hi, 1.0 / (hi - lo)) for lo, hi in (_band_range_a(b) for b in range(BANDS_A))
)


def _build_bass_viterbi_trans() -> list[list[float]]:
    """Precompute 29x29 Viterbi transition matrix indexed as `trans[s][p]`."""
    trans = [[0.0] * N_STATES for _ in range(N_STATES)]
    for s in range(N_STATES):
        row = trans[s]
        for p in range(N_STATES):
            if p == s:
                row[p] = 0.0
            elif p == REST_STATE or s == REST_STATE:
                row[p] = -0.65
            else:
                dm = abs(p - s)
                disc = 0.25 if dm in (12, 7, 5) else 0.0
                row[p] = -(0.85 + 0.08 * min(dm, 12) - disc)
    return trans


_BASS_TRANS: list[list[float]] = _build_bass_viterbi_trans()


@dataclass(slots=True)
class BassNote:
    start: float
    end: float
    midi: int
    velocity: float
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "midi": self.midi,
            "velocity": self.velocity,
            "confidence": self.confidence,
        }


@dataclass(slots=True)
class DrumHit:
    time: float
    kind: str
    velocity: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "kind": self.kind,
            "velocity": self.velocity,
        }


@dataclass(slots=True)
class BandAnalysis:
    is_band: bool = False
    instruments: list[str] = field(default_factory=list)
    bass: list[BassNote] = field(default_factory=list)
    drums: list[DrumHit] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_band": self.is_band,
            "instruments": list(self.instruments),
            "bass": [n.to_dict() for n in self.bass],
            "drums": [h.to_dict() for h in self.drums],
        }


def _percentile(vals: Sequence[float], q: float) -> float:
    if not vals:
        return 0.0
    isfinite = math.isfinite
    v = [x for x in vals if isfinite(x)]
    if not v:
        return 0.0
    v.sort()
    qc = 0.0 if q < 0.0 else (1.0 if q > 1.0 else q)
    idx = int(math.floor((len(v) - 1) * qc + 0.5))
    return v[idx]


def _sliding_median_1d_sorted(src: Sequence[float], k: int) -> list[float]:
    n = len(src)
    if n == 0:
        return []
    half = k // 2
    padded = [src[0]] * half + list(src) + [src[-1]] * half
    _sorted = sorted
    return [_sorted(padded[i : i + k])[half] for i in range(n)]


def _sliding_median_1d_bisect(src: Sequence[float], k: int) -> list[float]:
    n = len(src)
    if n == 0:
        return []
    half = k // 2
    padded = [src[0]] * half + list(src) + [src[-1]] * half
    win = sorted(padded[:k])
    out = [0.0] * n
    out[0] = win[half]
    _insort = bisect.insort
    _bisect_left = bisect.bisect_left
    _pop = win.pop
    for i in range(1, n):
        old = padded[i - 1]
        new = padded[i + k - 1]
        if old != new:
            _pop(_bisect_left(win, old))
            _insort(win, new)
        out[i] = win[half]
    return out


_DEC_BLOCK = 1 << 15


def _decimate_2x(x: Sequence[float]) -> array:
    """Zero-phase 2x decimation with symmetric 11-tap half-band FIR.

    Works on flat float32 arrays in blocks (CR H2): the whole track never
    becomes a list of Python floats. Per sample the same arithmetic as
    before, rounded to float32 like ``band.rs``."""
    n = len(x)
    out = array("f")
    if n == 0:
        return out
    out_len = (n + 1) // 2
    x0 = x[0]
    xn = x[-1]
    xp = array("f", chain(repeat(x0, 5), x, repeat(xn, 6)))
    c1 = repeat(0.29821)
    c3 = repeat(-0.05720)
    c5 = repeat(0.00900)
    half = repeat(0.5)
    for o in range(0, out_len, _DEC_BLOCK):
        report_fraction(o / out_len)
        m = min(_DEC_BLOCK, out_len - o)
        b = 2 * o
        e = b + 2 * m
        s0 = map(mul, xp[5 + b : 5 + e : 2], half)
        s1 = map(mul, map(add, xp[4 + b : 4 + e : 2], xp[6 + b : 6 + e : 2]), c1)
        s3 = map(mul, map(add, xp[2 + b : 2 + e : 2], xp[8 + b : 8 + e : 2]), c3)
        s5 = map(mul, map(add, xp[b:e:2], xp[10 + b : 10 + e : 2]), c5)
        out.extend(array("f", map(add, map(add, s0, s1), map(add, s3, s5))))
    return out


def _decimate_8x(x: Sequence[float]) -> array:
    # The three 2x passes take about 4/7, 2/7 and 1/7 of the time.
    with sub_span(0.0, 4 / 7):
        d2 = _decimate_2x(x)
    with sub_span(4 / 7, 6 / 7):
        d4 = _decimate_2x(d2)
    del d2
    with sub_span(6 / 7, 1.0):
        return _decimate_2x(d4)


def _band_rms(v: Sequence[float], lo: int, hi_incl: int) -> float:
    hi = min(hi_incl, len(v) - 1)
    if lo > hi:
        return 0.0
    s = 0.0
    for i in range(lo, hi + 1):
        val = v[i]
        s += val * val
    return math.sqrt(s / (hi - lo + 1))


def _band_flatness(v: Sequence[float], lo: int, hi_incl: int) -> float:
    hi = min(hi_incl, len(v) - 1)
    if lo > hi:
        return 0.0
    n = float(hi - lo + 1)
    log = math.log
    log_sum = 0.0
    arith = 0.0
    for i in range(lo, hi + 1):
        a = v[i]
        if a < 0.0:
            a = 0.0
        log_sum += log(a + 1e-9)
        arith += a
    mean = arith / n
    if mean <= 1e-7:
        return 0.0
    r = math.exp(log_sum / n) / mean
    return 0.0 if r < 0.0 else (1.0 if r > 1.0 else r)


def _local_mean_rectify(x: Sequence[float], half: int) -> list[float]:
    n = len(x)
    if n == 0:
        return []
    pref = [0.0] * (n + 1)
    acc = 0.0
    for i, v in enumerate(x):
        acc += v
        pref[i + 1] = acc
    out = [0.0] * n
    for i in range(n):
        lo = 0 if i < half else i - half
        hi = n if i + half + 1 > n else i + half + 1
        mean = (pref[hi] - pref[lo]) / (hi - lo)
        d = x[i] - mean
        if d > 0.0:
            out[i] = d
    return out


def _active_mean(v: Sequence[float], active: Sequence[bool]) -> float:
    s = 0.0
    cnt = 0
    isfinite = math.isfinite
    for val, act in zip(v, active):
        if act and isfinite(val):
            s += val
            cnt += 1
    if cnt == 0:
        return 1e-4
    m = s / cnt
    return m if m > 1e-4 else 1e-4


def _chord_root_pc(lbl: str) -> int | None:
    if not lbl or lbl == "N":
        return None
    take = 2 if len(lbl) >= 2 and lbl[1] in ("#", "b") else 1
    root = lbl[:take]
    if root in SHARP_NAMES:
        return SHARP_NAMES.index(root)
    if root in FLAT_NAMES:
        return FLAT_NAMES.index(root)
    return None


@dataclass(slots=True)
class BeatLevels:
    """Per-beat drum onsets (``kick``, ``snare``, ``hat``), low-band energy
    (``bass``) and frame level (``rms``), one value per beat (see
    :meth:`BandRaw.beat_levels`). Any list may be empty (unknown)."""

    kick: list[float] = field(default_factory=list)
    snare: list[float] = field(default_factory=list)
    hat: list[float] = field(default_factory=list)
    bass: list[float] = field(default_factory=list)
    rms: list[float] = field(default_factory=list)


@dataclass(slots=True)
class BandRaw:
    """Intermediate spectral/HPSS extraction computed alongside chords & melody."""

    rate: int
    hop_a_s: float
    frame_rms: Sequence[float]
    perc_ratio_frame: Sequence[float]
    mid_harm_rms: Sequence[float]
    mid_harm_share: Sequence[float]
    e_kick: Sequence[float]
    e_sub_kick: Sequence[float]
    e_mid_kick: Sequence[float]
    e_snare: Sequence[float]
    e_wire: Sequence[float]
    e_hat: Sequence[float]
    o_kick: Sequence[float]
    o_snare: Sequence[float]
    o_hat: Sequence[float]
    kick_perc_dom: Sequence[float]
    snare_perc_dom: Sequence[float]
    snare_flat: Sequence[float]
    hat_perc_dom: Sequence[float]
    hat_flat: Sequence[float]
    dec_rate: float
    hop_b_s: float
    h_b: list[array]
    low_b_rms: Sequence[float]
    sub_guitar_rms: Sequence[float]
    guitar_body_rms: Sequence[float]
    low_41_165_rms: Sequence[float]
    mid_165_1200_rms: Sequence[float]
    low_41_130_rms: Sequence[float]
    mid_130_1200_rms: Sequence[float]

    def beat_levels(self, beats: Sequence[float]) -> BeatLevels:
        """Read-only beat-level view of the drum onsets and energies already
        computed here (no extra FFT): each feature's maximum within
        ±``BEAT_WINDOW_S`` of every beat."""
        from .beats import BEAT_WINDOW_S, sample_at

        off_a = N_A * 0.5 / max(1, self.rate)
        dec = self.dec_rate if math.isfinite(self.dec_rate) and self.dec_rate > 1.0 else 1.0
        off_b = (N_B // 2) / dec

        def a(s: Sequence[float]) -> list[float]:
            return sample_at(s, self.hop_a_s, off_a, beats, BEAT_WINDOW_S)

        return BeatLevels(
            kick=a(self.o_kick),
            snare=a(self.o_snare),
            hat=a(self.o_hat),
            rms=a(self.frame_rms),
            bass=sample_at(self.low_b_rms, self.hop_b_s, off_b, beats, BEAT_WINDOW_S),
        )

    def finalize(
        self,
        beats: Sequence[float],
        chords: Sequence[Any],
        melody: Any,
        tuning: float,
        duration: float,
    ) -> BandAnalysis:
        return self.finalize_with_tag(beats, chords, melody, tuning, duration, None)

    def finalize_with_tag(
        self,
        beats: Sequence[float],
        chords: Sequence[Any],
        melody: Any,
        tuning: float,
        duration: float,
        tag: TagTrack | None,
    ) -> BandAnalysis:
        if duration < 0.5 or len(self.frame_rms) < 4:
            return BandAnalysis()
        rms_p95 = _percentile(self.frame_rms, 0.95)
        if rms_p95 < 1e-4:
            return BandAnalysis()

        thr = 0.05 * rms_p95
        active_a = [r > thr for r in self.frame_rms]
        active_frames = sum(1 for a in active_a if a)
        active_secs = active_frames * self.hop_a_s

        # Extract melody sections whether `melody` is a dataclass, dict, or None.
        if melody is None:
            mel_sections: Sequence[Any] = ()
        elif isinstance(melody, dict):
            mel_sections = melody.get("sections", ())
        else:
            mel_sections = melody.sections

        speech_secs = 0.0
        has_solo = False
        for sec in mel_sections:
            kind = sec["kind"] if isinstance(sec, dict) else sec.kind
            if kind == "speech":
                s0 = sec["start"] if isinstance(sec, dict) else sec.start
                s1 = sec["end"] if isinstance(sec, dict) else sec.end
                if s1 > s0:
                    speech_secs += s1 - s0
            elif kind == "solo":
                has_solo = True
        speech_share = speech_secs / duration if duration > 0.0 else 0.0

        # 1. Drum hits & has_drums gate
        # Only the neural tagger relaxes the DSP drum guards; the hand-made one
        # may only veto below (agy H8).
        neural_drums = tag is not None and tag.neural and tag.allows_drums()
        dsp_drums, drums = self._detect_drums(active_a, active_secs, speech_share, beats, duration, neural_drums)
        has_drums = dsp_drums and (tag is None or tag.allows_drums())
        report_fraction(0.5)

        # 2. Bass line & has_bass gate
        has_drum_kit = has_drums and (tag is None or tag.allows_drum_kit())
        dsp_bass, bass, sub_guitar_energy = self._detect_bass(
            chords, tuning, duration, active_secs, speech_share, has_drum_kit
        )
        dsp_bass_standalone = dsp_bass and not has_drum_kit
        has_bass = dsp_bass and (tag is None or tag.allows_bass_with_dsp(dsp_bass_standalone))

        # 3. Chords & Solo instrument flags
        non_speech = max(duration - speech_secs, 0.1)
        chord_time = 0.0
        chord_conf_sum = 0.0
        for c in chords:
            lbl = c["label"] if isinstance(c, dict) else c.label
            if lbl != "N":
                c0 = c["start"] if isinstance(c, dict) else c.start
                c1 = c["end"] if isinstance(c, dict) else c.end
                conf = c.get("confidence", 1.0) if isinstance(c, dict) else c.confidence
                dt = max(0.0, c1 - c0)
                chord_time += dt
                chord_conf_sum += conf * dt
        mean_chord_conf = chord_conf_sum / chord_time if chord_time > 0.0 else 0.0
        mid_shares = [v for v, act in zip(self.mid_harm_share, active_a) if act]
        med_mid_share = _percentile(mid_shares, 0.5)
        has_chords = (
            chord_time / non_speech >= 0.25
            and mean_chord_conf >= 0.35
            and med_mid_share >= 0.05
        )

        instruments: list[str] = []
        if has_chords:
            instruments.append("chords")
        if has_solo:
            instruments.append("solo")
        if has_bass:
            instruments.append("bass")
        if has_drums:
            instruments.append("drums")

        is_band = (has_drums and (has_bass or has_chords)) or (
            has_bass and has_chords and (has_solo or sub_guitar_energy >= 0.20)
        )

        return BandAnalysis(
            is_band=is_band,
            instruments=instruments,
            bass=bass if has_bass else [],
            drums=drums if has_drums else [],
        )

    def _detect_drums(
        self,
        active_a: Sequence[bool],
        active_secs: float,
        speech_share: float,
        beats: Sequence[float],
        duration: float,
        neural_drums: bool,
    ) -> tuple[bool, list[DrumHit]]:
        n = len(self.o_kick)
        e_kick_p95 = max(_percentile(self.e_kick, 0.95), 1e-6)
        e_snare_p95 = max(_percentile(self.e_snare, 0.95), 1e-6)
        e_hat_p95 = max(_percentile(self.e_hat, 0.95), 1e-6)

        sig_k = _active_mean(self.o_kick, active_a)
        sig_s = _active_mean(self.o_snare, active_a)
        sig_h = _active_mean(self.o_hat, active_a)

        def _is_local_max(v: Sequence[float], t: int) -> bool:
            x = v[t]
            if x <= 0.0:
                return False
            lo = 0 if t < 2 else t - 2
            hi = min(t + 2, len(v) - 1)
            for j in range(lo, hi + 1):
                if j != t and v[j] > x:
                    return False
            return True

        half_win_s = N_A * 0.5 / self.rate
        hop_a_s = self.hop_a_s

        def _refine_time(v: Sequence[float], t: int) -> float:
            if 0 < t < len(v) - 1:
                a = v[t - 1]
                b = v[t]
                c = v[t + 1]
                den = a - 2.0 * b + c
                if abs(den) > 1e-9:
                    delta = 0.5 * (a - c) / den
                    if delta < -0.5:
                        delta = -0.5
                    elif delta > 0.5:
                        delta = 0.5
                else:
                    delta = 0.0
            else:
                delta = 0.0
            t_s = (t + delta) * hop_a_s + half_win_s
            if t_s < 0.0:
                return 0.0
            return duration if t_s > duration else t_s

        # Pass 1: Kick hits (K1, K2, K3 guards)
        kick_frames: list[int] = []
        last_k = 0
        o_kick = self.o_kick
        e_kick = self.e_kick
        e_sub_kick = self.e_sub_kick
        kick_dom = self.kick_perc_dom
        thr_ok = 2.2 * sig_k
        thr_ek = 0.08 * e_kick_p95
        for t in range(1, max(1, n - 4)):
            if not active_a[t] or (kick_frames and t < last_k + 4):
                continue
            if not _is_local_max(o_kick, t):
                continue
            if o_kick[t] <= thr_ok or e_kick[t] <= thr_ek:
                continue
            dom = kick_dom[t] if kick_dom[t] >= kick_dom[t + 1] else kick_dom[t + 1]
            if dom < 0.25:
                continue
            if e_sub_kick[t] < 0.25 * e_kick[t]:
                continue
            if e_kick[t + 4] >= 0.65 * e_kick[t]:
                continue
            kick_frames.append(t)
            last_k = t

        kick_set = set(kick_frames)

        # Pass 2: Snare hits (S1, S2, S3 guards)
        snare_frames: list[int] = []
        last_s = 0
        o_snare = self.o_snare
        e_snare = self.e_snare
        e_wire = self.e_wire
        snare_dom = self.snare_perc_dom
        snare_flat = self.snare_flat
        thr_os = 2.4 * sig_s
        thr_es = 0.06 * e_snare_p95
        for t in range(1, max(1, n - 2)):
            if not active_a[t] or (snare_frames and t < last_s + 4):
                continue
            if not _is_local_max(o_snare, t):
                continue
            if o_snare[t] <= thr_os or e_snare[t] <= thr_es:
                continue
            if snare_flat[t] < 0.30:
                continue
            dom = snare_dom[t] if snare_dom[t] >= snare_dom[t + 1] else snare_dom[t + 1]
            if dom < 0.25 or e_wire[t] < 0.15 * e_snare[t]:
                continue
            near_kick = (t - 1 in kick_set) or (t in kick_set) or (t + 1 in kick_set)
            if near_kick and e_snare[t] < 0.45 * e_kick[t]:
                continue
            snare_frames.append(t)
            last_s = t

        snare_set = set(snare_frames)

        # Pass 3: Hi-hat hits (H1, H2, H3 guards)
        hat_frames: list[int] = []
        last_h = 0
        o_hat = self.o_hat
        e_hat = self.e_hat
        hat_dom = self.hat_perc_dom
        hat_flat = self.hat_flat
        thr_oh = 2.0 * sig_h
        thr_eh = 0.025 * e_hat_p95
        for t in range(1, max(1, n - 1)):
            if not active_a[t] or (hat_frames and t < last_h + 3):
                continue
            if not _is_local_max(o_hat, t):
                continue
            if o_hat[t] <= thr_oh or e_hat[t] <= thr_eh:
                continue
            if hat_dom[t] < 0.40 or hat_flat[t] < 0.40:
                continue
            near_snare = (t - 1 in snare_set) or (t in snare_set) or (t + 1 in snare_set)
            if near_snare and e_hat[t] < 0.35 * e_snare[t]:
                continue
            hat_frames.append(t)
            last_h = t

        # Track-level gate (blocks solo acoustic guitar)
        total_hits = len(kick_frames) + len(snare_frames) + len(hat_frames)
        if active_secs < 1.5 or total_hits < 4 or speech_share >= 0.70:
            return (False, [])
        hit_density = total_hits / active_secs
        if hit_density < 0.6:
            return (False, [])

        active_perc = [v for v, act in zip(self.perc_ratio_frame, active_a) if act]
        perc_ratio_p90 = _percentile(active_perc, 0.90)

        active_hat = [v for v, act in zip(self.e_hat, active_a) if act]
        active_mid_h = [v for v, act in zip(self.mid_harm_rms, active_a) if act]
        hf_perc_share = _percentile(active_hat, 0.9) / max(_percentile(active_mid_h, 0.9), 1e-6)

        if perc_ratio_p90 < 0.14 and not (
            perc_ratio_p90 >= 0.10 and (hf_perc_share >= 0.08 or neural_drums)
        ):
            return (False, [])

        min_kind = 2 if active_secs < 10.0 else max(4, int(math.floor(active_secs / 8.0)))
        kit_diversity = sum(1 for c in (len(kick_frames), len(snare_frames), len(hat_frames)) if c >= min_kind)

        # Guitar-body veto: if only kick hits exist, verify genuine sub-80 Hz thump.
        if (
            kit_diversity <= 1
            and len(snare_frames) < min_kind
            and len(hat_frames) < min_kind
            and kick_frames
        ):
            ratios = [self.e_sub_kick[t] / max(self.e_mid_kick[t], 1e-6) for t in kick_frames]
            if _percentile(ratios, 0.5) < 0.35:
                return (False, [])

        # Beat grid lock on kick + snare hits.
        ks_times = [_refine_time(o_kick, t) for t in kick_frames]
        ks_times.extend(_refine_time(o_snare, t) for t in snare_frames)

        if len(beats) >= 2 and ks_times:
            locked = 0
            cs = 0.0
            sn = 0.0
            four_pi = 4.0 * math.pi
            cos = math.cos
            sin = math.sin
            n_beats = len(beats)
            for ht in ks_times:
                pos = bisect.bisect_right(beats, ht)
                if pos == 0:
                    b0 = beats[0] - (beats[1] - beats[0])
                    b1 = beats[0]
                elif pos >= n_beats:
                    step = beats[-1] - beats[-2]
                    b0 = beats[-1]
                    b1 = beats[-1] + step
                else:
                    b0 = beats[pos - 1]
                    b1 = beats[pos]
                span = max(b1 - b0, 0.1)
                d_beat = min(abs(ht - b0), abs(b1 - ht))
                d_half = abs(ht - 0.5 * (b0 + b1))
                if min(d_beat, d_half) <= 0.065:
                    locked += 1
                phi = (ht - b0) / span
                ang = four_pi * phi
                cs += cos(ang)
                sn += sin(ang)
            n_ks = float(len(ks_times))
            beat_lock = locked / n_ks
            r2 = math.hypot(cs, sn) / n_ks
        else:
            beat_lock = 0.65 if kit_diversity >= 2 else 0.0
            r2 = 0.0

        passed = (
            (kit_diversity >= 2 and beat_lock >= 0.55)
            or (kit_diversity == 1 and beat_lock >= 0.78 and r2 >= 0.55 and perc_ratio_p90 >= 0.22)
            or (neural_drums and (kit_diversity >= 2 or total_hits >= 16))
        )
        if not passed:
            return (False, [])

        def _norm_vel(frames: Sequence[int], energy: Sequence[float]) -> list[float]:
            es = [energy[t] for t in frames]
            p95 = max(_percentile(es, 0.95), 1e-6)
            out_v: list[float] = []
            for e in es:
                v = e / p95
                if v < 0.15:
                    v = 0.15
                elif v > 1.0:
                    v = 1.0
                out_v.append(_r3(v))
            return out_v

        hits: list[DrumHit] = []
        for t, vel in zip(kick_frames, _norm_vel(kick_frames, e_kick)):
            hits.append(DrumHit(time=_r3(_refine_time(o_kick, t)), kind="kick", velocity=vel))
        for t, vel in zip(snare_frames, _norm_vel(snare_frames, e_snare)):
            hits.append(DrumHit(time=_r3(_refine_time(o_snare, t)), kind="snare", velocity=vel))
        for t, vel in zip(hat_frames, _norm_vel(hat_frames, e_hat)):
            hits.append(DrumHit(time=_r3(_refine_time(o_hat, t)), kind="hat", velocity=vel))

        max_drum_hits = 36_000
        if len(hits) > max_drum_hits:
            hits.sort(key=lambda h: (h.kind == "hat", -h.velocity))
            del hits[max_drum_hits:]
        hits.sort(key=lambda h: h.time)
        return (True, hits)

    def _detect_bass(
        self,
        chords: Sequence[Any],
        tuning: float,
        duration: float,
        active_secs: float,
        speech_share: float,
        has_drums: bool,
    ) -> tuple[bool, list[BassNote], float]:
        frames_b = len(self.h_b)
        if frames_b < 4 or active_secs < 1.0 or speech_share >= 0.70:
            return (False, [], 0.0)

        lb_p95 = _percentile(self.low_b_rms, 0.95)
        if lb_p95 < 1e-5:
            return (False, [], 0.0)

        # Precompute harmonic target log2 frequencies for MIDI 28..=55
        log2 = math.log2
        cos = math.cos
        sqrt = math.sqrt
        half_pi_over_40 = math.pi * 0.5 / 40.0
        h_w = (1.0, 0.75, 0.55, 0.35)

        note_harm_log2: list[list[tuple[int, float]]] = []
        for idx in range(N_BASS_NOTES):
            m = BASS_MIDI_LO + idx
            f0 = 440.0 * (2.0 ** ((m + tuning - 69.0) / 12.0))
            hs: list[tuple[int, float]] = []
            for h in range(4):
                target = f0 * (h + 1)
                if target > 800.0:
                    break
                hs.append((h, log2(target)))
            note_harm_log2.append(hs)

        sal: list[list[float]] = [[0.0] * N_BASS_NOTES for _ in range(frames_b)]
        frame_max_sal = [0.0] * frames_b
        full_mag = [0.0] * (N_B // 2 + 1)
        thr_lb = 0.08 * lb_p95
        dec_rate = self.dec_rate

        for t in range(frames_b):
            if self.low_b_rms[t] < thr_lb:
                continue
            full_mag[BIN_B_LO : BIN_B_HI + 1] = self.h_b[t]
            peaks = pick_peaks(full_mag, dec_rate, N_B, 38.0, 800.0)
            if len(peaks) > 20:
                peaks.sort(key=lambda p: p.amp, reverse=True)
                del peaks[20:]
            if not peaks:
                continue
            p_log2 = [log2(p.freq) for p in peaks]
            p_amp = [p.amp for p in peaks]
            p_sqrt = [sqrt(a) for a in p_amp]
            n_p = len(peaks)
            fmax = 0.0
            sal_t = sal[t]
            for idx in range(N_BASS_NOTES):
                ha0 = ha1 = ha2 = 0.0
                score = 0.0
                for h, t_log2 in note_harm_log2[idx]:
                    best = 0.0
                    best_raw = 0.0
                    for pi in range(n_p):
                        cents = 1200.0 * (p_log2[pi] - t_log2)
                        if -40.0 <= cents <= 40.0:
                            w = cos(half_pi_over_40 * cents)
                            contrib = p_sqrt[pi] * (w * w)
                            if contrib > best:
                                best = contrib
                                best_raw = p_amp[pi]
                    if h == 0:
                        ha0 = best_raw
                    elif h == 1:
                        ha1 = best_raw
                    elif h == 2:
                        ha2 = best_raw
                    score += h_w[h] * best
                # Phantom sub-octave guard
                if ha1 > 0.0 and ha0 < 0.08 * ha1 and ha2 < 0.20 * ha1:
                    score = 0.0
                sal_t[idx] = score
                if score > fmax:
                    fmax = score
            frame_max_sal[t] = fmax

        ref_sal = _percentile(frame_max_sal, 0.95)
        if ref_sal <= 1e-5:
            return (False, [], 0.0)

        b_center_s = (N_B // 2) / dec_rate
        hop_b_s = self.hop_b_s

        # Active chord root per Stream B frame
        chord_pcs: list[int | None] = [None] * frames_b
        n_chords = len(chords)
        ci = 0
        for t in range(frames_b):
            sec = t * hop_b_s + b_center_s
            while ci + 1 < n_chords:
                c_end = chords[ci]["end"] if isinstance(chords[ci], dict) else chords[ci].end
                if c_end <= sec:
                    ci += 1
                else:
                    break
            if ci < n_chords:
                c_obj = chords[ci]
                c_start = c_obj["start"] if isinstance(c_obj, dict) else c_obj.start
                c_end = c_obj["end"] if isinstance(c_obj, dict) else c_obj.end
                if c_start <= sec < c_end:
                    c_lbl = c_obj["label"] if isinstance(c_obj, dict) else c_obj.label
                    chord_pcs[t] = _chord_root_pc(c_lbl)

        # 29-state Viterbi (28 bass pitches + REST)
        neg_inf = float("-inf")
        dp = [neg_inf] * N_STATES
        dp[REST_STATE] = 0.0
        prev_tab: list[list[int]] = [[REST_STATE] * N_STATES for _ in range(frames_b)]
        log = math.log
        rest_non_silent = log(0.14)
        inv_ref_sal = 1.0 / ref_sal
        sil_thr = 0.10 * lb_p95
        trans = _BASS_TRANS
        pcs = [(BASS_MIDI_LO + s) % 12 for s in range(N_BASS_NOTES)]

        for t in range(frames_b):
            next_dp = [neg_inf] * N_STATES
            prev_t = prev_tab[t]
            silent = self.low_b_rms[t] < sil_thr
            croot = chord_pcs[t]
            sal_t = sal[t]

            for s in range(N_STATES):
                if s == REST_STATE:
                    emit = 0.0 if silent else rest_non_silent
                elif silent:
                    emit = -20.0
                else:
                    s_tilde = sal_t[s] * inv_ref_sal
                    e = log(s_tilde if s_tilde > 1e-4 else 1e-4)
                    if croot is not None:
                        iv = (pcs[s] - croot) % 12
                        if iv == 0:
                            e += 0.12
                        elif iv in (7, 3, 4):
                            e += 0.04
                    emit = e

                row = trans[s]
                best_v = neg_inf
                best_p = REST_STATE
                for p in range(N_STATES):
                    v = dp[p] + row[p] + emit
                    if v > best_v:
                        best_v = v
                        best_p = p
                next_dp[s] = best_v
                prev_t[s] = best_p
            dp = next_dp

        cur = REST_STATE
        best_end = neg_inf
        for s in range(N_STATES):
            if dp[s] > best_end:
                best_end = dp[s]
                cur = s
        path = [REST_STATE] * frames_b
        for t in range(frames_b - 1, -1, -1):
            path[t] = cur
            cur = prev_tab[t][cur]

        # Bass harmonic flux (35..400 Hz) for repeated-note re-attack splitting
        b_flux = [0.0] * frames_b
        b_gain = 500.0 / lb_p95
        k_hi_flux = min(
            max(0, int(round(400.0 / (dec_rate / N_B))) - BIN_B_LO),
            N_BINS_B - 1,
        )
        inv_k = 1.0 / (k_hi_flux + 1)
        prev_log = [log(1.0 + b_gain * v) for v in self.h_b[0][: k_hi_flux + 1]]
        for t in range(1, frames_b):
            cur_log = [log(1.0 + b_gain * v) for v in self.h_b[t][: k_hi_flux + 1]]
            s_fl = 0.0
            for c_v, p_v in zip(cur_log, prev_log):
                d = c_v - p_v
                if d > 0.0:
                    s_fl += d
            b_flux[t] = s_fl * inv_k
            prev_log = cur_log

        b_onset = _local_mean_rectify(b_flux, 6)
        active_b = [r > sil_thr for r in self.low_b_rms]
        b_sig = _active_mean(b_onset, active_b)

        # Segment constant-pitch runs and split on clear re-attacks
        notes: list[BassNote] = []
        i = 0
        thr_reattack = 2.5 * b_sig
        inv_ref_35 = 1.0 / (ref_sal * 0.35)
        inv_lb_p95 = 1.0 / lb_p95
        while i < frames_b:
            st = path[i]
            if st == REST_STATE:
                i += 1
                continue
            j = i + 1
            while j < frames_b and path[j] == st:
                j += 1

            cuts = [i]
            t = i + 3
            while t + 3 <= j:
                is_peak = b_onset[t] >= b_onset[t - 1] and b_onset[t] >= b_onset[t + 1]
                prev_min = sal[t - 1][st] if sal[t - 1][st] <= sal[t - 2][st] else sal[t - 2][st]
                if is_peak and b_onset[t] > thr_reattack and sal[t][st] > 1.20 * prev_min:
                    cuts.append(t)
                    t += 3
                else:
                    t += 1
            cuts.append(j)

            for ci_w in range(len(cuts) - 1):
                s0 = cuts[ci_w]
                s1 = cuts[ci_w + 1]
                length = s1 - s0
                if length < 2:
                    continue
                max_lb = 0.0
                conf_sum = 0.0
                for f in range(s0, s1):
                    lbv = self.low_b_rms[f]
                    if lbv > max_lb:
                        max_lb = lbv
                    sal_f = sal[f]
                    sm = sal_f[st]
                    rival = 0.0
                    for other in range(N_BASS_NOTES):
                        dm = abs(other - st)
                        if dm != 0 and dm != 12 and dm != 24:
                            so = sal_f[other]
                            if so > rival:
                                rival = so
                    ratio = sm / (sm + rival) if sm + rival > 1e-9 else 0.0
                    strength = sm * inv_ref_35
                    if strength > 1.0:
                        strength = 1.0
                    conf_sum += ratio * strength
                conf = conf_sum / length
                if conf < 0.0:
                    conf = 0.0
                elif conf > 1.0:
                    conf = 1.0
                vel = max_lb * inv_lb_p95
                if vel < 0.0:
                    vel = 0.0
                elif vel > 1.0:
                    vel = 1.0
                if length == 2 and not (conf >= 0.65 and vel >= 0.35):
                    continue
                if conf < 0.25:
                    continue
                start = s0 * hop_b_s + b_center_s
                if start < 0.0:
                    start = 0.0
                elif start > duration:
                    start = duration
                end = s1 * hop_b_s + b_center_s
                if end < start:
                    end = start
                elif end > duration:
                    end = duration
                if end - start < 0.08:
                    continue
                notes.append(
                    BassNote(
                        start=_r3(start),
                        end=_r3(end),
                        midi=BASS_MIDI_LO + st,
                        velocity=_r3(vel),
                        confidence=_r3(conf),
                    )
                )
            i = j

        max_bass_notes = 18_000
        if len(notes) > max_bass_notes:
            del notes[max_bass_notes:]

        # Track-level has_bass gate (blocks solo acoustic guitar)
        sub_guitar_energy = _percentile(self.sub_guitar_rms, 0.75) / max(_percentile(self.guitar_body_rms, 0.75), 1e-6)
        low_foundation = _percentile(self.low_41_165_rms, 0.75) / max(_percentile(self.mid_165_1200_rms, 0.75), 1e-6)
        deep_foundation = _percentile(self.low_41_130_rms, 0.75) / max(_percentile(self.mid_130_1200_rms, 0.75), 1e-6)

        total_dur = sum(max(0.0, n.end - n.start) for n in notes)
        bass_coverage = total_dur / max(active_secs, 0.1)
        median_conf = _percentile([n.confidence for n in notes], 0.5)
        sub_dur = sum(n.end - n.start for n in notes if n.midi <= 39)
        deep_dur = sum(n.end - n.start for n in notes if n.midi <= 37)
        sub_share = sub_dur / total_dur if total_dur > 0.0 else 0.0
        deep_share = deep_dur / total_dur if total_dur > 0.0 else 0.0
        median_midi = _percentile([float(n.midi) for n in notes], 0.5)

        substance = len(notes) >= 4 and bass_coverage >= 0.20 and median_conf >= 0.35
        proof_a = sub_guitar_energy >= 0.16 and (sub_share >= 0.20 or deep_share >= 0.10)
        proof_b = (
            has_drums
            and low_foundation >= 0.24
            and bass_coverage >= 0.30
            and median_conf >= 0.42
            and (sub_guitar_energy >= 0.08 or median_midi <= 47.0)
        )
        proof_c = (
            low_foundation >= 0.45
            and bass_coverage >= 0.45
            and median_conf >= 0.50
            and deep_foundation >= 0.35
            and sub_guitar_energy >= 0.12
            and median_midi <= 45.0
        )

        has_bass = substance and (proof_a or proof_b or proof_c)
        return (has_bass, notes, sub_guitar_energy)


def extract(
    x: Sequence[float],
    rate: int,
    cancel: threading.Event | None,
) -> BandRaw:
    """Extract Stream A (percussion & band features) and Stream B (bass HPSS)."""
    check_cancel(cancel)
    clean_x = sanitize_samples(x)
    n_x = len(clean_x)
    is_set = cancel.is_set if cancel is not None else None
    sqrt = math.sqrt
    log = math.log

    # ---- Stream A: 1024/512 STFT -> 128-band compressed spectrogram ----
    frames_a = 1 if n_x <= N_A else 1 + _div_ceil(n_x - N_A, HOP_A)
    plan_a = get_rfft_plan(N_A)
    mag_from_slice_a = plan_a.mag_from_slice
    band_ranges = _BAND_RANGES_A

    # Per-frame matrices are flat float32 arrays (one row = BANDS_A values),
    # not lists of Python floats: 4 bytes per value instead of ~32 (CR H2).
    s_a = array("f")
    frame_rms = array("f", bytes(4 * frames_a))
    row = [0.0] * BANDS_A
    for t in range(frames_a):
        if (t & 127) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.40 * t / frames_a)
        mag = mag_from_slice_a(clean_x, t * HOP_A, n_x)
        for b, (lo, hi, inv_len) in enumerate(band_ranges):
            if hi == lo + 1:
                row[b] = mag[lo]
            else:
                s = 0.0
                for k in range(lo, hi):
                    v = mag[k]
                    s += v * v
                row[b] = sqrt(s * inv_len)
        s_a.extend(row)
        frame_rms[t] = _band_rms(s_a[t * BANDS_A : (t + 1) * BANDS_A], 0, BANDS_A - 1)

    check_cancel(cancel)

    # Stream A time median (harmonic ridge, LT_A = 15) across bands.
    h_med_a = array("f", bytes(4 * frames_a * BANDS_A))
    for b in range(BANDS_A):
        if (b & 15) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.40 + 0.10 * b / BANDS_A)
        h_med_a[b::BANDS_A] = array("f", _sliding_median_1d_bisect(s_a[b::BANDS_A], LT_A))

    s_p95 = max(_percentile(frame_rms, 0.95), 1e-6)
    flux_gain = 1000.0 / s_p95

    perc_ratio_frame = [0.0] * frames_a
    mid_harm_rms = [0.0] * frames_a
    mid_harm_share = [0.0] * frames_a
    e_kick = [0.0] * frames_a
    e_sub_kick = [0.0] * frames_a
    e_mid_kick = [0.0] * frames_a
    e_snare = [0.0] * frames_a
    e_wire = [0.0] * frames_a
    e_hat = [0.0] * frames_a
    kick_perc_dom = [0.0] * frames_a
    snare_perc_dom = [0.0] * frames_a
    snare_flat = [0.0] * frames_a
    hat_perc_dom = [0.0] * frames_a
    hat_flat = [0.0] * frames_a
    f_kick = [0.0] * frames_a
    f_snare = [0.0] * frames_a
    f_hat = [0.0] * frames_a

    prev_log_p = [0.0] * BANDS_A
    h_row = [0.0] * BANDS_A
    p_soft = [0.0] * BANDS_A
    p_strict = [0.0] * BANDS_A

    for t in range(frames_a):
        if (t & 255) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.50 + 0.25 * t / frames_a)
        sa_t = s_a[t * BANDS_A : (t + 1) * BANDS_A]
        hm_t = h_med_a[t * BANDS_A : (t + 1) * BANDS_A]
        p_med = _sliding_median_1d_sorted(sa_t, LF_A)
        sum_s2 = 0.0
        sum_ps2 = 0.0
        sum_mid_h2 = 0.0
        sum_h2 = 0.0
        k_p2 = 0.0
        k_h2 = 0.0
        sn_p2 = 0.0
        sn_h2 = 0.0
        ht_p2 = 0.0
        ht_h2 = 0.0

        for b in range(BANDS_A):
            s = sa_t[b]
            h = hm_t[b]
            p = p_med[b]
            h2 = h * h
            p2 = p * p
            denom = h2 + p2 + 1e-12
            hb = s * (h2 / denom)
            ps = s * (p2 / denom)
            pb = ps if p > 1.15 * h else 0.0
            h_row[b] = hb
            p_soft[b] = ps
            p_strict[b] = pb
            s2 = s * s
            ps2 = ps * ps
            hb2 = hb * hb
            sum_s2 += s2
            sum_ps2 += ps2
            sum_h2 += hb2
            if 6 <= b <= 70:
                sum_mid_h2 += hb2
            if 1 <= b <= 6:
                k_p2 += ps2
                k_h2 += hb2
            if 7 <= b <= 70:
                sn_p2 += ps2
                sn_h2 += hb2
            if 96 <= b <= 127:
                ht_p2 += ps2
                ht_h2 += hb2

        perc_ratio_frame[t] = sum_ps2 / sum_s2 if sum_s2 > 1e-12 else 0.0
        mid_harm_rms[t] = _band_rms(h_row, 6, 70)
        mid_harm_share[t] = sum_mid_h2 / sum_h2 if sum_h2 > 1e-12 else 0.0
        e_kick[t] = _band_rms(p_soft, 1, 6)
        e_sub_kick[t] = _band_rms(p_soft, 1, 3)
        e_mid_kick[t] = _band_rms(p_soft, 4, 6)
        e_snare[t] = _band_rms(p_soft, 7, 70)
        e_wire[t] = _band_rms(p_soft, 71, 110)
        e_hat[t] = _band_rms(p_soft, 96, 127)

        kick_perc_dom[t] = k_p2 / (k_p2 + k_h2 + 1e-12)
        snare_perc_dom[t] = sn_p2 / (sn_p2 + sn_h2 + 1e-12)
        hat_perc_dom[t] = ht_p2 / (ht_p2 + ht_h2 + 1e-12)
        snare_flat[t] = _band_flatness(p_soft, 7, 70)
        hat_flat[t] = _band_flatness(p_soft, 96, 127)

        fk = 0.0
        fsn = 0.0
        fht = 0.0
        for b in range(BANDS_A):
            lp = log(1.0 + flux_gain * p_strict[b])
            d = lp - prev_log_p[b]
            prev_log_p[b] = lp
            if d > 0.0:
                if 1 <= b <= 6:
                    fk += d
                elif 7 <= b <= 70:
                    fsn += d
                if 96 <= b <= 127:
                    fht += d
        if t > 0:
            f_kick[t] = fk / 6.0
            f_snare[t] = fsn / 64.0
            f_hat[t] = fht / 32.0

    o_kick = array("f", _local_mean_rectify(f_kick, 10))
    o_snare = array("f", _local_mean_rectify(f_snare, 10))
    o_hat = array("f", _local_mean_rectify(f_hat, 10))
    del s_a, h_med_a, f_kick, f_snare, f_hat
    # Kept for finalize: float32 like band.rs (Vec<f32>), a quarter of the RAM.
    (perc_ratio_frame, mid_harm_rms, mid_harm_share, e_kick, e_sub_kick, e_mid_kick, e_snare, e_wire, e_hat,
     kick_perc_dom, snare_perc_dom, snare_flat, hat_perc_dom, hat_flat) = (
        array("f", v) for v in (perc_ratio_frame, mid_harm_rms, mid_harm_share, e_kick, e_sub_kick, e_mid_kick,
                                e_snare, e_wire, e_hat, kick_perc_dom, snare_perc_dom, snare_flat,
                                hat_perc_dom, hat_flat))

    # ---- Stream B: 8x decimated high-res low-frequency bass HPSS ----
    check_cancel(cancel)
    with sub_span(0.75, 0.82):
        dec = _decimate_8x(clean_x)
    n_dec = len(dec)
    dec_rate = rate / 8.0
    frames_b = 1 if n_dec <= N_B else 1 + _div_ceil(n_dec - N_B, HOP_B)
    plan_b = get_rfft_plan(N_B)
    mag_from_slice_b = plan_b.mag_from_slice

    s_b: list[array] = []
    zeros_b = bytes(4 * frames_b)
    sub_guitar_rms = array("f", zeros_b)
    guitar_body_rms = array("f", zeros_b)
    low_41_165_rms = array("f", zeros_b)
    mid_165_1200_rms = array("f", zeros_b)
    low_41_130_rms = array("f", zeros_b)
    mid_130_1200_rms = array("f", zeros_b)

    bin_hz_b = dec_rate / N_B
    max_bin_b = N_B // 2

    def _b_hz(hz: float) -> int:
        k = int(math.floor(hz / bin_hz_b + 0.5))
        return 1 if k < 1 else (max_bin_b if k > max_bin_b else k)

    k_40 = _b_hz(40.0)
    k_78 = _b_hz(78.0)
    k_100 = _b_hz(100.0)
    k_130 = _b_hz(130.0)
    k_165 = _b_hz(165.0)
    k_600 = _b_hz(600.0)
    k_1200 = _b_hz(1200.0)

    for t in range(frames_b):
        if (t & 127) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.82 + 0.10 * t / frames_b)
        mag = mag_from_slice_b(dec, t * HOP_B, n_dec)
        s_b.append(array("f", mag[BIN_B_LO : BIN_B_HI + 1]))
        sub_guitar_rms[t] = _band_rms(mag, k_40, k_78)
        guitar_body_rms[t] = _band_rms(mag, k_100, k_600)
        low_41_165_rms[t] = _band_rms(mag, k_40, k_165)
        mid_165_1200_rms[t] = _band_rms(mag, k_165, k_1200)
        low_41_130_rms[t] = _band_rms(mag, k_40, k_130)
        mid_130_1200_rms[t] = _band_rms(mag, k_130, k_1200)

    # Kick-suppressing HPSS on s_b (LT_B = 5, LF_B = 15, kick-biased mask 1.5*p).
    del dec
    h_med_b = array("f", bytes(4 * frames_b * N_BINS_B))
    for b in range(N_BINS_B):
        if (b & 31) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.92 + 0.04 * b / N_BINS_B)
        col_in = [row_b[b] for row_b in s_b]
        h_med_b[b::N_BINS_B] = array("f", _sliding_median_1d_sorted(col_in, LT_B))

    h_b = s_b
    low_b_rms = array("f", zeros_b)
    rel_32 = max(0, _b_hz(32.0) - BIN_B_LO)
    rel_205 = min(max(0, _b_hz(205.0) - BIN_B_LO), N_BINS_B - 1)

    for t in range(frames_b):
        if (t & 255) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.96 + 0.04 * t / frames_b)
        hb_t = h_b[t]
        hm_t = h_med_b[t * N_BINS_B : (t + 1) * N_BINS_B]
        p_med_b = _sliding_median_1d_bisect(hb_t, LF_B)
        for b in range(N_BINS_B):
            h = hm_t[b]
            p = 1.5 * p_med_b[b]
            h2 = h * h
            hb_t[b] *= h2 / (h2 + p * p + 1e-12)
        low_b_rms[t] = _band_rms(hb_t, rel_32, rel_205)

    return BandRaw(
        rate=rate,
        hop_a_s=HOP_A / rate,
        frame_rms=frame_rms,
        perc_ratio_frame=perc_ratio_frame,
        mid_harm_rms=mid_harm_rms,
        mid_harm_share=mid_harm_share,
        e_kick=e_kick,
        e_sub_kick=e_sub_kick,
        e_mid_kick=e_mid_kick,
        e_snare=e_snare,
        e_wire=e_wire,
        e_hat=e_hat,
        o_kick=o_kick,
        o_snare=o_snare,
        o_hat=o_hat,
        kick_perc_dom=kick_perc_dom,
        snare_perc_dom=snare_perc_dom,
        snare_flat=snare_flat,
        hat_perc_dom=hat_perc_dom,
        hat_flat=hat_flat,
        dec_rate=dec_rate,
        hop_b_s=HOP_B / dec_rate,
        h_b=h_b,
        low_b_rms=low_b_rms,
        sub_guitar_rms=sub_guitar_rms,
        guitar_body_rms=guitar_body_rms,
        low_41_165_rms=low_41_165_rms,
        mid_165_1200_rms=mid_165_1200_rms,
        low_41_130_rms=low_41_130_rms,
        mid_130_1200_rms=mid_130_1200_rms,
    )
