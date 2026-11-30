"""Melody / solo-note transcription of the lead line (single notes over chords),
timbre-based solo instrument classification, polyphonic secondary voice recovery,
speech rejection, and solo/speech/rhythm section segmentation.

Port of Maprisma Chords `engine/src/analysis/melody.rs`.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Sequence

from .chords import find_key
from .spectrum import Cancelled, Peak, check_cancel, estimate_tuning, pick_peaks, report_fraction, stft_for_each, sub_span
from .tagger import TagTrack

N: int = 2048
HOP: int = 441
FRAME_S: float = HOP / 22050.0


def frames_for(ms: int) -> int:
    f = int(ms / 1000.0 / FRAME_S + 0.5)
    return 1 if f < 1 else f


MIDI_LO: float = 40.0  # E2
MIDI_HI: float = 88.0  # E6
BIN: float = 0.1  # semitones (10 cents)
PAD_BINS: int = 10
GRID_LO: float = MIDI_LO - PAD_BINS * BIN  # 39.0
N_BINS: int = 48 * 10 + 1 + 2 * PAD_BINS  # 501
HARMONICS: int = 8
JUMP_COST: float = 0.05
MAX_PEAKS: int = 30
CANDIDATES: int = 5
LOUD_MIN: float = 0.12
PROM_ON: float = 1.6
PROM_OFF: float = 1.25
MIN_RUN_FRAMES: int = frames_for(40)
SPLIT_SEMITONES: float = 0.7
SPLIT_FRAMES: int = frames_for(80)
ONSET_Z: float = 3.0
MIN_NOTE_FRAMES: int = frames_for(60)
MIN_CONFIDENCE: float = 0.2
FADE_RATIO: float = 0.75
UPPER_OCTAVE_RATIO: float = 1.3
ODD_MAX: float = 0.4
PHRASE_GAP_S: float = 0.25
SPEECH_CENTS: float = 8.0
GLIDE_SEMITONES: float = 0.8
SLOPE_MIN: float = 4.0
SCATTER_SPEECH: float = 18.0
SOLO_MIN_MIDI: int = 52
SOLO_KEY_SHARE: float = 0.8
SOLO_MAX_SCATTER: float = 12.0

MELODY_CLASSIFIER_VERSION: int = 11
N_INST: int = 6

_HARM_ST: tuple[float, ...] = (0.0, 12.0, 19.02, 24.0, 27.86, 31.02)
_H_PAIRS: tuple[tuple[float, float], ...] = tuple(
    (12.0 * math.log2(h), 0.8 ** (h - 1)) for h in range(1, HARMONICS + 1)
)
_SPREAD_TABLE: tuple[float, ...] = tuple(
    math.cos(math.pi * 0.5 * i / 64.0) ** 2 for i in range(65)
)


def _round_half_away(x: float) -> float:
    if not math.isfinite(x):  # floor() raises on NaN/Inf (Rust's round() does not)
        return 0.0
    return math.floor(x + 0.5) if x >= 0.0 else -math.floor(-x + 0.5)


def _r3(x: float) -> float:
    return _round_half_away(x * 1000.0) / 1000.0


def _clamp(x: float, lo: float, hi: float) -> float:
    if x != x:  # NaN
        return lo
    return lo if x < lo else (hi if x > hi else x)


class SoloInstrument(Enum):
    """Detected lead/solo instrument class."""

    GUITAR = "guitar"
    GUITAR1 = "guitar1"
    GUITAR2 = "guitar2"
    GUITAR3 = "guitar3"
    VIOLIN = "violin"
    SAXOPHONE = "saxophone"
    TRUMPET = "trumpet"
    FLUTE = "flute"
    KEYS = "keys"
    LEAD = "lead"


ALL_SOLO_INSTRUMENTS: tuple[SoloInstrument, ...] = (
    SoloInstrument.GUITAR,
    SoloInstrument.GUITAR1,
    SoloInstrument.GUITAR2,
    SoloInstrument.GUITAR3,
    SoloInstrument.VIOLIN,
    SoloInstrument.SAXOPHONE,
    SoloInstrument.TRUMPET,
    SoloInstrument.FLUTE,
    SoloInstrument.KEYS,
    SoloInstrument.LEAD,
)


class CaptureLevel(Enum):
    """User-selectable note capture density / sensitivity level."""

    STANDARD = "standard"
    HIGH = "high"
    MAX = "max"

    @classmethod
    def parse(cls, s: str) -> CaptureLevel | None:
        s_low = s.strip().lower()
        for member in cls:
            if member.value == s_low:
                return member
        return None


@dataclass(slots=True)
class ScaleKey:
    """The song's key for the solo gate: tonic pitch class and mode."""

    root: int
    minor: bool

    def tones(self) -> list[bool]:
        scale = (0, 2, 3, 5, 7, 8, 10) if self.minor else (0, 2, 4, 5, 7, 9, 11)
        minor_tonic = self.root if self.minor else (self.root + 9) % 12
        t = [False] * 12
        for iv in scale:
            t[(self.root + iv) % 12] = True
        for iv in (0, 3, 5, 6, 7, 10):
            t[(minor_tonic + iv) % 12] = True
        return t


@dataclass(slots=True)
class Note:
    start: float
    end: float
    midi: int
    cents: float
    velocity: float
    confidence: float
    instrument: SoloInstrument | None = None
    speech: bool = False
    bent: bool = False
    base: int = 0

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "midi": self.midi,
            "cents": self.cents,
            "velocity": self.velocity,
            "confidence": self.confidence,
        }
        if self.instrument is not None:
            d["instrument"] = self.instrument.value
        return d


@dataclass(slots=True)
class Section:
    start: float
    end: float
    kind: str
    instrument: SoloInstrument | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "kind": self.kind,
        }
        if self.instrument is not None:
            d["instrument"] = self.instrument.value
        return d


@dataclass(slots=True)
class Melody:
    notes: list[Note] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    instruments: list[SoloInstrument] = field(default_factory=list)
    version: int = 0
    capture: CaptureLevel | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "notes": [n.to_dict() for n in self.notes],
            "sections": [s.to_dict() for s in self.sections],
        }
        if self.instruments:
            d["instruments"] = [i.value for i in self.instruments]
        if self.version != 0:
            d["version"] = self.version
        if self.capture is not None:
            d["capture"] = self.capture.value
        return d


@dataclass(slots=True)
class _Frame:
    cands: list[tuple[float, float]]
    rival: float
    loud: float
    flux: float


@dataclass(slots=True)
class NoteFeat:
    cents: float
    glide: bool
    frames: int
    midi: float
    drift: float
    swell: bool
    grid: float
    slope: float


@dataclass(slots=True)
class NoteTimbre:
    midi: float
    dur_s: float
    weight: float
    attack_ms: float
    sustain_db_s: float
    tilt_drop_db: float
    upper_ratio: float
    h1_share: float
    h2_h3_share: float
    vib_score: float
    grid: float
    attacked: bool
    swell: bool
    bent: bool


def _related(other: float, best: float) -> bool:
    d = abs(other - best)
    if (
        d < 0.7
        or abs(d - 7.0) < 0.7
        or abs(d - 12.0) < 0.7
        or abs(d - 19.02) < 0.7
        or abs(d - 24.0) < 0.7
    ):
        return True
    if other > best:
        if (
            d > 37.5
            or abs(d - 27.86) < 0.7
            or abs(d - 31.02) < 0.7
            or abs(d - 33.69) < 0.7
            or abs(d - 36.0) < 0.7
        ):
            return True
    return False


def spread_table() -> tuple[float, ...]:
    return _SPREAD_TABLE


def salience_band(
    peaks: Sequence[Peak],
    min_hz: float,
    min_midi: float,
    tuning: float,
    table: Sequence[float],
    out: list[float],
) -> None:
    """Harmonic-sum salience restricted to peaks >= min_hz and pitches >= min_midi."""
    for i in range(N_BINS):
        out[i] = 0.0
    sqrt = math.sqrt
    log2 = math.log2
    inv_440 = 1.0 / 440.0
    m_lo_bound = min_midi - 0.5
    m_hi_bound = MIDI_HI + 0.5
    h_pairs = _H_PAIRS
    grid_lo = GRID_LO
    n_bins = N_BINS
    floor = math.floor

    for p in peaks:
        freq = p.freq
        if freq < min_hz:
            continue
        w = sqrt(p.amp)
        m1 = 69.0 + 12.0 * log2(freq * inv_440) - tuning
        for h_off, wh in h_pairs:
            m = m1 - h_off
            if m_lo_bound <= m <= m_hi_bound:
                c = (m - grid_lo) * 10.0
                ci = int(floor(c + 0.5))
                ww = w * wh
                b_lo = ci - 5
                if b_lo < 0:
                    b_lo = 0
                b_hi = ci + 6
                if b_hi > n_bins:
                    b_hi = n_bins
                for b in range(b_lo, b_hi):
                    dist = b - c
                    if dist < 0.0:
                        dist = -dist
                    if dist < 5.0:
                        out[b] += ww * table[int(dist * 12.8)]


def _candidates(s: Sequence[float]) -> list[tuple[float, float]]:
    c: list[tuple[float, float]] = []
    grid_lo = GRID_LO
    m_lo = MIDI_LO - 0.5
    m_hi = MIDI_HI + 0.5
    n_m1 = len(s) - 1
    for i in range(1, n_m1):
        b = s[i]
        if b > 0.0:
            a = s[i - 1]
            cc = s[i + 1]
            if b >= a and b > cc:
                den = a - 2.0 * b + cc
                if abs(den) > 1e-12:
                    d = 0.5 * (a - cc) / den
                    if d < -0.5:
                        d = -0.5
                    elif d > 0.5:
                        d = 0.5
                else:
                    d = 0.0
                midi = grid_lo + (i + d) * BIN
                if m_lo <= midi < m_hi:
                    c.append((midi, b))
    c.sort(key=lambda item: item[1], reverse=True)
    return c


def _peak_amp(peaks: Sequence[Peak], midi: float, tuning: float) -> float:
    log2 = math.log2
    inv_440 = 1.0 / 440.0
    best = 0.0
    for p in peaks:
        pm = 69.0 + 12.0 * log2(p.freq * inv_440) - tuning
        if abs(pm - midi) < 0.4 and p.amp > best:
            best = p.amp
    return best


def _upper_octave_frame(m: float, peaks: Sequence[Peak], tuning: float) -> bool:
    if m < 45.0:
        return False
    up = _peak_amp(peaks, m + 12.0, tuning)
    odd = max(_peak_amp(peaks, m + 19.02, tuning), _peak_amp(peaks, m + 27.86, tuning))
    return up >= UPPER_OCTAVE_RATIO * max(_peak_amp(peaks, m, tuning), 1e-9) and odd < ODD_MAX * up


def _percentile(v: list[float], q: float) -> float:
    if not v:
        return 0.0
    v.sort()
    return v[int((len(v) - 1) * q)]


def _median(v: list[float]) -> float:
    return _percentile(v, 0.5)


def _smooth_note(p: Sequence[float]) -> list[float]:
    half = frames_for(90)
    n = len(p)
    out = [0.0] * n
    for t in range(n):
        lo = 0 if t < half else t - half
        hi = n if t + half + 1 > n else t + half + 1
        out[t] = sum(p[lo:hi]) / (hi - lo)
    return out


def _note_drift(p: Sequence[float]) -> float:
    if len(p) < frames_for(360):
        return 0.0
    k = frames_for(60)
    s = _smooth_note(p)
    hi = max(0, len(s) - k)
    if k >= hi:
        return 0.0
    d = [abs(s[t + k] - s[t - k]) for t in range(k, hi)]
    return _median(d) if d else 0.0


def _note_slope(p: Sequence[float]) -> float:
    if len(p) < frames_for(300):
        return 0.0
    n = float(len(p))
    mx = (n - 1.0) / 2.0
    my = sum(p) / n
    sxy = 0.0
    sxx = 0.0
    syy = 0.0
    for i, v in enumerate(p):
        dx = i - mx
        dy = v - my
        sxy += dx * dy
        sxx += dx * dx
        syy += dy * dy
    if syy <= 1e-9 or (sxy * sxy) / (sxx * syy) < 0.6:
        return 0.0
    return abs(sxy / sxx / FRAME_S)


def _note_grid(p: Sequence[float]) -> float:
    half = frames_for(90)
    s = _smooth_note(p)
    inner = s[half : len(s) - half] if len(s) > 2 * half else s
    cnt = sum(1 for v in inner if abs(v - _round_half_away(v)) < 0.3)
    return cnt / max(1, len(inner))


def octave_continuity(ph: list[Note]) -> None:
    """Fix isolated 1- or 2-octave jumps between close neighbours (not octave riffs)."""
    n_notes = len(ph)
    orig = [n.midi for n in ph]
    lo_m = int(MIDI_LO)
    hi_m = int(MIDI_HI)
    for i in range(1, max(1, n_notes - 1)):
        if ph[i].start - ph[i - 1].end > 0.6 or ph[i + 1].start - ph[i].end > 0.6:
            continue
        a = orig[i - 1]
        b = orig[i + 1]
        m = orig[i]
        if (i >= 2 and abs(orig[i - 2] - m) <= 4) or (i + 2 < n_notes and abs(orig[i + 2] - m) <= 4):
            continue
        if abs(m - a) < 10 or abs(m - b) < 10:
            continue
        for shift in (12, -12, 24, -24):
            nm = m + shift
            if abs(nm - a) <= 4 and abs(nm - b) <= 4 and lo_m <= nm <= hi_m:
                ph[i].midi = nm
                ph[i].base += shift
                break


def is_speech(v: Sequence[NoteFeat]) -> bool:
    """Phrase-level speech classifier (labels talking without removing notes)."""
    if not v:
        return False
    n = float(len(v))
    scatter = 0.0
    if len(v) >= 3:
        s = 0.0
        c = 0.0
        tau = math.tau
        sin = math.sin
        cos = math.cos
        for x in v:
            a = x.cents / 100.0 * tau
            s += sin(a)
            c += cos(a)
        mean = math.atan2(s, c) / tau * 100.0
        spread_sum = 0.0
        for x in v:
            d = (x.cents - mean) % 100.0
            spread_sum += d if d <= 50.0 else (100.0 - d)
        scatter = spread_sum / n
        off = scatter > SPEECH_CENTS
    else:
        off = (sum(abs(x.cents) for x in v) / n) > 25.0

    short = _median([float(x.frames) for x in v]) < float(frames_for(200))
    low = _median([x.midi for x in v]) < 55.0
    unsteady = _median([x.drift for x in v]) > 0.6
    glides = sum(1 for x in v if x.glide) / n >= 0.3
    swells = sum(1 for x in v if x.swell) / n >= 0.5
    wobbly = (sum(x.grid for x in v) / n) < 0.75
    need = 2 if len(v) <= 2 else 3
    sloping = sum(1 for x in v if x.slope > SLOPE_MIN)
    sloped = sloping >= 2 and sloping / n >= 0.3
    pitch_cues = sum(1 for b in (off, unsteady or sloped, glides, wobbly) if b)
    need_pitch = 1 if len(v) <= 2 else 2
    moving = unsteady or glides or sloped
    count = sum(1 for b in (off, short, low, unsteady or sloped, glides, swells, wobbly) if b)
    return (
        len(v) >= 3 and scatter > SCATTER_SPEECH and (swells or (wobbly and short and low))
    ) or (moving and pitch_cues >= need_pitch and count >= need)


def _key_share(run: Sequence[Note], tones: Sequence[bool] | None) -> float:
    if tones is None:
        return 0.0
    total = sum(n.end - n.start for n in run)
    if total <= 0.0:
        return 0.0
    on = sum(
        n.end - n.start
        for n in run
        if tones[(n.base if n.bent else n.midi) % 12]
    )
    return on / total


def _steady(run: Sequence[Note]) -> bool:
    c = [n.cents for n in run if not n.bent]
    if len(c) < 3:
        return False
    s = 0.0
    co = 0.0
    tau = math.tau
    for x in c:
        a = x / 100.0 * tau
        s += math.sin(a)
        co += math.cos(a)
    mean = math.atan2(s, co) / tau * 100.0
    dev_sum = 0.0
    for x in c:
        d = (x - mean) % 100.0
        dev_sum += d if d <= 50.0 else (100.0 - d)
    return (dev_sum / len(c)) <= SOLO_MAX_SCATTER


def _solo_gate(run: Sequence[Note], tones: Sequence[bool] | None) -> bool:
    held = sum(1 for n in run if not n.bent)
    return _key_share(run, tones) >= SOLO_KEY_SHARE and held >= 0.5 * len(run) and _steady(run)


def sections(
    notes: Sequence[Note],
    speech: Sequence[tuple[float, float]],
    beats: Sequence[float],
    duration: float,
    key: ScaleKey | None,
    beats_per_bar: int = 4,
) -> list[Section]:
    """Contiguous sections over 0..duration (bars of ``beats_per_bar`` beats)."""
    music = [n for n in notes if not n.speech]
    tones = key.tones() if key is not None else None
    if len(beats) >= 2:
        d = [beats[i + 1] - beats[i] for i in range(len(beats) - 1)]
        beat = _median(d)
    else:
        beat = 0.5
    bar = max(1, int(beats_per_bar)) * beat
    gap = max(beat, 0.5)

    def _talk_between(a: float, b: float) -> bool:
        return any(s < b and e > a for s, e in speech)

    spans: list[tuple[float, float, str]] = []
    n_music = len(music)
    i = 0
    while i < n_music:
        j = i + 1
        run_end = music[i].end
        while j < n_music and music[j].start - run_end < gap and not _talk_between(run_end, music[j].start):
            if music[j].end > run_end:
                run_end = music[j].end
            j += 1
        s = music[i].start
        e = run_end
        ms = sorted(n.midi for n in music[i:j])
        lead = ms[len(ms) // 2] >= SOLO_MIN_MIDI
        run = music[i:j]
        if e - s >= 2.0 * bar and j - i >= 6 and lead and _solo_gate(run, tones):
            spans.append((s, e, "solo"))
        i = j

    def _note_between(a: float, b: float) -> bool:
        return any(n.start < b and n.end > a for n in music)

    sp: list[list[float]] = []
    for s, e in speech:
        if sp and s - sp[-1][1] < 1.0 and not _note_between(sp[-1][1], s):
            sp[-1][1] = e
        else:
            sp.append([s, e])
    for s, e in sp:
        if e - s >= 1.0:
            spans.append((s, e, "speech"))

    spans.sort(key=lambda item: item[0])
    out: list[Section] = []
    t = 0.0
    for s, e, k in spans:
        if s - t < 0.05:
            s = t
        if e <= s:
            continue
        if s > t:
            out.append(Section(start=_r3(t), end=_r3(s), kind="rhythm"))
        out.append(Section(start=_r3(s), end=_r3(e), kind=k))
        t = e
    if duration > t + 0.05 or not out:
        out.append(Section(start=_r3(t), end=_r3(max(duration, t)), kind="rhythm"))
    else:
        out[-1].end = _r3(duration)

    merged: list[Section] = []
    for sec in out:
        if merged and merged[-1].kind == sec.kind:
            merged[-1].end = sec.end
        else:
            merged.append(sec)
    return merged


def _harmonic_profile(peaks: Sequence[Peak], midi: float, tuning: float) -> tuple[float, float, float]:
    h = [_peak_amp(peaks, midi + st, tuning) for st in _HARM_ST]
    low = h[0] + h[1]
    hi = h[2] + h[3] + h[4] + h[5]
    total = max(low + hi, 1e-6)
    upper = min(hi / max(low, 1e-6), 8.0)
    h1_share = h[0] / total
    h2_h3_share = (h[1] + h[2]) / total
    return (upper, h1_share, h2_h3_share)


def _vibrato_score(p: Sequence[float]) -> float:
    n_len = len(p)
    if n_len < 12:
        return 0.0
    n = float(n_len)
    mx = (n - 1.0) * 0.5
    my = sum(p) / n
    num = 0.0
    den = 0.0
    for i, v in enumerate(p):
        dx = i - mx
        num += dx * (v - my)
        den += dx * dx
    slope = num / den if den > 1e-6 else 0.0
    res = [(v - (my + slope * (i - mx))) * 100.0 for i, v in enumerate(p)]
    energy = sum(v * v for v in res)
    rms = math.sqrt(energy / n)
    if rms < 10.0 or rms > 85.0:
        return 0.0
    best_ac = 0.0
    sumprod = math.sumprod
    for lag in range(6, 12):
        if lag + 2 >= n_len:
            break
        r1 = res[: n_len - lag]
        r2 = res[lag:]
        dot = sumprod(r1, r2)
        e1 = sumprod(r1, r1)
        e2 = sumprod(r2, r2)
        denom = math.sqrt(e1 * e2)
        if denom > 1e-6:
            ac = dot / denom
            if ac > best_ac:
                best_ac = ac
    depth_factor = _clamp((rms - 8.0) / 22.0, 0.0, 1.0)
    return _clamp(max(best_ac, 0.0) * depth_factor, 0.0, 1.0)


def _extract_timbre(
    a: int,
    b: int,
    midi: float,
    tuning: float,
    attacked: bool,
    swell: bool,
    bent: bool,
    grid: float,
    pitch: Sequence[float],
    psal: Sequence[float],
    all_peaks: Sequence[Sequence[Peak]],
) -> NoteTimbre:
    length = max(1, b - a)
    frame_ms = (HOP / 22050.0) * 1000.0
    dur_s = length * frame_ms / 1000.0
    pk_idx = a
    pk_val = 0.0
    for t in range(a, b):
        if psal[t] > pk_val:
            pk_val = psal[t]
            pk_idx = t
    thr = pk_val * 0.85
    rise_idx = pk_idx
    for t in range(a, b):
        if psal[t] >= thr:
            rise_idx = t
            break
    attack_ms = (rise_idx - a) * frame_ms

    body_end = min(pk_idx + frames_for(450), max(0, b - 2))
    if length >= 12 and body_end >= pk_idx + 6:
        body_len = body_end - pk_idx
        mid = pk_idx + body_len // 2
        p0 = max(_median(list(psal[pk_idx:mid])), 1e-6)
        p1 = max(_median(list(psal[mid:body_end])), 1e-6)
        dt = (body_len * 0.5) * frame_ms / 1000.0
        sustain_db_s = _clamp(20.0 * math.log10(p1 / p0) / max(dt, 0.06), -30.0, 15.0)
    else:
        sustain_db_s = 0.0

    sum_u = 0.0
    sum_h1 = 0.0
    sum_h23 = 0.0
    head_u = 0.0
    head_n = 0
    tail_u = 0.0
    tail_n = 0
    head_cut = a + max(1, length // 3)
    tail_cut = a + min(length - 1, (length * 2) // 3)
    for t in range(a, b):
        u, h1, h23 = _harmonic_profile(all_peaks[t], midi, tuning)
        sum_u += u
        sum_h1 += h1
        sum_h23 += h23
        if t < head_cut:
            head_u += u
            head_n += 1
        if t >= tail_cut:
            tail_u += u
            tail_n += 1
    upper_ratio = sum_u / length
    h1_share = sum_h1 / length
    h2_h3_share = sum_h23 / length
    h_avg = max(head_u / max(1, head_n), 0.02)
    t_avg = max(tail_u / max(1, tail_n), 0.02)
    tilt_drop_db = 20.0 * math.log10(h_avg / t_avg)

    vib_score = _vibrato_score(pitch[a:b]) if (not bent and length >= 12) else 0.0

    return NoteTimbre(
        midi=midi,
        dur_s=dur_s,
        weight=_clamp(dur_s, 0.08, 1.5),
        attack_ms=attack_ms,
        sustain_db_s=sustain_db_s,
        tilt_drop_db=tilt_drop_db,
        upper_ratio=upper_ratio,
        h1_share=h1_share,
        h2_h3_share=h2_h3_share,
        vib_score=vib_score,
        grid=grid,
        attacked=attacked,
        swell=swell,
        bent=bent,
    )


def _range_ll(m: float, lo: float, hi: float) -> float:
    if m < lo:
        d = lo - m
    elif m > hi:
        d = m - hi
    else:
        d = 0.0
    return max(-0.35 * d, -3.0)


def _note_instrument_scores(tb: NoteTimbre) -> list[float]:
    g = 0.0
    v = 0.0
    sax = -0.35
    trp = -0.45
    flt = -0.45
    k = -0.35

    m = tb.midi
    g += _range_ll(m, 40.0, 84.0)
    v += _range_ll(m, 55.0, 96.0)
    sax += _range_ll(m, 46.0, 78.0)
    trp += _range_ll(m, 52.0, 86.0)
    flt += _range_ll(m, 60.0, 96.0)
    k += _range_ll(m, 36.0, 96.0)

    if m < 55.0:
        g += 1.4
    else:
        if m >= 64.0:
            v += 0.45
        if m >= 70.0:
            v += 0.75
        if m >= 74.0:
            v += 1.15
            g -= 0.35
        if m >= 78.0:
            v += 1.65
            g -= 0.75
        if m >= 82.0:
            v += 2.3
            g -= 1.4
        if m < 60.0:
            v -= 0.9
            g += 0.5

    if 50.0 <= m <= 72.0:
        sax += 0.45
    elif m >= 76.0:
        sax -= 0.9
    if 58.0 <= m <= 81.0:
        trp += 0.45
    if m >= 64.0:
        flt += 0.45

    if tb.swell or tb.attack_ms >= 50.0:
        v += 1.65
        sax += 1.0
        flt += 1.1
        g -= 0.6
        k -= 1.0
    elif tb.dur_s >= 0.24 and tb.attack_ms <= 22.0 and tb.attacked and tb.sustain_db_s <= -5.0:
        g += 1.15
        k += 0.45
        v -= 0.7
        sax -= 0.9
        trp -= 0.75
        flt -= 1.0
    elif 22.0 <= tb.attack_ms <= 55.0 and tb.sustain_db_s >= -3.8:
        v += 0.55
        sax += 0.55
        trp += 0.65
        flt += 0.45

    if tb.dur_s >= 0.20:
        if tb.dur_s >= 0.24:
            if tb.sustain_db_s >= -3.2:
                v += 1.35
                sax += 1.1
                trp += 1.1
                flt += 1.1
                g -= 0.35
            elif tb.sustain_db_s <= -8.0:
                g += 1.35
                v -= 1.05
                sax -= 1.4
                trp -= 1.4
                flt -= 1.4
        if tb.tilt_drop_db <= 2.2 and tb.upper_ratio >= 0.22:
            v += 1.15
        elif tb.tilt_drop_db >= 4.5:
            g += 1.25
            v -= 1.0
            sax -= 1.2
            trp -= 1.4
            k += 0.35

        if tb.h1_share >= 0.62 and tb.upper_ratio <= 0.20 and tb.sustain_db_s >= -4.0:
            flt += 2.8
            v -= 2.2
            trp -= 2.2
            sax -= 1.6
        elif tb.upper_ratio >= 0.45:
            flt -= 1.8

        if tb.upper_ratio >= 0.72 and tb.h1_share <= 0.36 and tb.tilt_drop_db <= 0.6 and tb.sustain_db_s >= -3.8:
            trp += 2.4
            if tb.tilt_drop_db <= -0.8:
                trp += 1.0
            sax -= 0.7
            flt -= 1.2
        elif tb.upper_ratio < 0.35:
            trp -= 1.4

        if (
            tb.h2_h3_share >= 0.44
            and 0.22 <= tb.upper_ratio <= 0.72
            and 0.20 <= tb.h1_share <= 0.56
            and tb.tilt_drop_db <= 2.5
            and tb.sustain_db_s >= -3.8
        ):
            sax += 2.1
            if m < 72.0:
                sax += 0.6

    if tb.vib_score >= 0.28:
        v += 1.8
        sax += 0.9
        flt += 0.5
        k -= 1.5
    if tb.bent:
        g += 0.35
        v += 0.25
        sax += 0.3
        k -= 2.0
    elif tb.dur_s >= 0.18 and tb.grid >= 0.92 and tb.vib_score < 0.10 and tb.attack_ms <= 24.0:
        k += 1.3
    else:
        k -= 0.4

    return [g, v, sax, trp, flt, k]


def _phrase_median_midi(ph: Sequence[int], notes: Sequence[Note]) -> float:
    ms = sorted(notes[i].midi for i in ph)
    return float(ms[len(ms) // 2])


def _compute_note_stereo_pans(
    notes: Sequence[Note],
    stereo_pcm: tuple[Sequence[float], int, int] | None,
) -> list[float]:
    pans = [0.0] * len(notes)
    if stereo_pcm is None:
        return pans
    pcm, ch, sr = stereo_pcm
    if ch != 2 or not isinstance(sr, (int, float)) or not (sr > 0) or len(pcm) < 4:
        return pans
    total_frames = len(pcm) // 2
    sr_f = float(sr)
    for i, n in enumerate(notes):
        a = max(0, min(int(n.start * sr_f), total_frames))
        b = max(0, min(int(n.end * sr_f), total_frames))
        if b <= a:
            continue
        el = 0.0
        er = 0.0
        f = a
        while f < b:
            idx = f * 2
            l_v = pcm[idx]
            r_v = pcm[idx + 1]
            el += l_v * l_v
            er += r_v * r_v
            f += 4
        s = el + er
        if s > 1e-12:
            pans[i] = (er - el) / s
    return pans


def classify_solo_instruments(notes: list[Note], timbres: Sequence[NoteTimbre]) -> None:
    classify_solo_instruments_with_context(notes, timbres, None, [0.0] * len(notes))


def classify_solo_instruments_with_context(
    notes: list[Note],
    timbres: Sequence[NoteTimbre],
    tag: TagTrack | None,
    stereo_pans: Sequence[float],
) -> None:
    music_idx = [i for i, n in enumerate(notes) if not n.speech]
    if not music_idx:
        return

    # 1. Group non-speech notes into pitch-coherent phrases.
    phrases: list[list[int]] = []
    cur = [music_idx[0]]
    for idx in music_idx[1:]:
        prev = cur[-1]
        gap = notes[idx].start - notes[prev].end
        med = _phrase_median_midi(cur, notes)
        jump = abs(notes[idx].midi - med)
        if gap < 0.45 and jump <= 12.0:
            cur.append(idx)
        else:
            phrases.append(cur)
            cur = [idx]
    phrases.append(cur)

    # The hand-made tagger (tag.neural False) may only veto a class the DSP
    # gates below found; it never boosts a note or relaxes a gate (agy H8).
    neural = tag is not None and tag.neural
    if tag is not None:
        tag_allowed = [tag.allows_solo(c) for c in range(N_INST)]
        if not neural:
            tag_allowed[0] = True  # Guitar is the "unknown" default: never vetoed
        tag_p95 = [
            max(tag.guitar.p95, 0.05),
            max(tag.violin.p95, 0.05),
            max(tag.saxophone.p95, 0.05),
            max(tag.trumpet.p95, 0.05),
            max(tag.flute.p95, 0.05),
            max(tag.keys.p95, 0.05),
        ]
    else:
        tag_allowed = [True] * N_INST
        tag_p95 = [1.0] * N_INST

    ph_scores: list[list[float]] = []
    for ph in phrases:
        s = [0.0] * N_INST
        note_s: list[tuple[list[float], float]] = []
        for idx in ph:
            ns = _note_instrument_scores(timbres[idx])
            if neural:
                t_mid = 0.5 * (notes[idx].start + notes[idx].end)
                probs = tag.probs_at(t_mid).solo_array()
                for c in range(N_INST):
                    if not tag_allowed[c]:
                        ns[c] -= 14.0
                    else:
                        rel = _clamp(probs[c] / tag_p95[c], 0.0, 1.5)
                        ns[c] += 4.2 * (rel - 0.22)
                        if probs[c] >= 0.12:
                            ns[c] += 0.6
            note_s.append((ns, timbres[idx].weight))
        total_w = sum(w for _, w in note_s)
        for c in range(N_INST):
            if len(note_s) >= 4:
                pairs = sorted(((ns[c], w) for ns, w in note_s), key=lambda item: item[0])
                drop_w = total_w * 0.15
                kept_sum = 0.0
                kept_w = 0.0
                for val, w in pairs:
                    if drop_w >= w:
                        drop_w -= w
                        continue
                    use_w = w - drop_w
                    drop_w = 0.0
                    kept_sum += val * use_w
                    kept_w += use_w
                s[c] = (kept_sum / kept_w) * total_w if kept_w > 0.0 else 0.0
            else:
                s[c] = sum(ns[c] * w for ns, w in note_s)
        ph_scores.append(s)

    # 2. Phrase-level Viterbi
    base_switch_cost = 2.6
    m = len(phrases)
    neg_inf = float("-inf")
    dp = [[neg_inf] * N_INST for _ in range(m)]
    back = [[0] * N_INST for _ in range(m)]
    dp[0] = list(ph_scores[0])
    for i in range(1, m):
        med_prev = _phrase_median_midi(phrases[i - 1], notes)
        med_cur = _phrase_median_midi(phrases[i], notes)
        gap = max(0.0, notes[phrases[i][0]].start - notes[phrases[i - 1][-1]].end)
        leap = abs(med_cur - med_prev)
        if leap >= 12.0:
            switch_cost = 0.65
        elif leap >= 8.0 or gap >= 1.5:
            switch_cost = base_switch_cost * 0.45
        else:
            switch_cost = base_switch_cost
        for c in range(N_INST):
            best_v = neg_inf
            best_p = 0
            for p in range(N_INST):
                pen = 0.0 if p == c else switch_cost
                cand = dp[i - 1][p] + ph_scores[i][c] - pen
                if cand > best_v:
                    best_v = cand
                    best_p = p
            dp[i][c] = best_v
            back[i][c] = best_p

    best = 0
    for c in range(1, N_INST):
        if dp[m - 1][c] > dp[m - 1][best]:
            best = c
    states = [0] * m
    states[m - 1] = best
    for i in range(m - 1, 0, -1):
        states[i - 1] = back[i][states[i]]

    # 3. Song-level gates
    n_cnt = [0] * N_INST
    dur_sum = [0.0] * N_INST
    held_cnt = [0] * N_INST
    sig_cnt = [0] * N_INST
    violin_high = 0
    total_held = 0
    total_plucked = 0

    for ph, st in zip(phrases, states):
        for idx in ph:
            tb = timbres[idx]
            n_cnt[st] += 1
            dur_sum[st] += tb.dur_s
            if st == 1 and tb.midi >= 74.0:
                violin_high += 1
            if tb.dur_s >= 0.24:
                total_held += 1
                if tb.sustain_db_s <= -5.5 and tb.tilt_drop_db >= 3.5 and not tb.swell:
                    total_plucked += 1
                held_cnt[st] += 1
                if st == 1:
                    matches = tb.swell or tb.vib_score >= 0.25 or (tb.sustain_db_s >= -3.2 and tb.tilt_drop_db <= 2.2)
                elif st == 2:
                    matches = (
                        tb.sustain_db_s >= -3.5
                        and tb.h2_h3_share >= 0.42
                        and 0.20 <= tb.upper_ratio <= 0.75
                        and tb.tilt_drop_db <= 2.5
                    )
                elif st == 3:
                    matches = (
                        tb.sustain_db_s >= -3.5
                        and tb.upper_ratio >= 0.68
                        and tb.tilt_drop_db <= 0.8
                        and tb.h1_share <= 0.38
                    )
                elif st == 4:
                    matches = tb.sustain_db_s >= -3.8 and tb.h1_share >= 0.60 and tb.upper_ratio <= 0.22
                elif st == 5:
                    matches = tb.grid >= 0.90 and not tb.bent and tb.vib_score < 0.12
                else:
                    matches = True
                if matches:
                    sig_cnt[st] += 1

    total_music = max(1, len(music_idx))

    def _has_presence(c: int) -> bool:
        return (
            n_cnt[c] >= 18
            and dur_sum[c] >= 4.0
            and (n_cnt[c] * 100 >= total_music * 10 or (dur_sum[c] >= 15.0 and n_cnt[c] * 100 >= total_music * 8))
        )

    single_plucked_guitar = total_held >= 20 and total_plucked * 100 >= total_held * 75 and violin_high < 12

    if neural:
        block_guitar_only = tag_allowed[0] and single_plucked_guitar
        allow_violin = not block_guitar_only and tag_allowed[1] and n_cnt[1] >= 12 and dur_sum[1] >= 3.0
        allow_sax = not block_guitar_only and tag_allowed[2] and n_cnt[2] >= 12 and dur_sum[2] >= 3.0
        allow_trumpet = not block_guitar_only and tag_allowed[3] and n_cnt[3] >= 12 and dur_sum[3] >= 3.0
        allow_flute = not block_guitar_only and tag_allowed[4] and n_cnt[4] >= 12 and dur_sum[4] >= 3.0
        allow_keys = not block_guitar_only and tag_allowed[5] and n_cnt[5] >= 12 and dur_sum[5] >= 3.0
    else:
        allow_violin = (
            not single_plucked_guitar
            and _has_presence(1)
            and (
                (violin_high >= 14 and violin_high * 100 >= n_cnt[1] * 15)
                or (held_cnt[1] >= 10 and sig_cnt[1] * 100 >= held_cnt[1] * 55 and violin_high >= 6)
            )
        )
        allow_sax = (
            not single_plucked_guitar and _has_presence(2) and held_cnt[2] >= 8 and sig_cnt[2] * 100 >= held_cnt[2] * 55
        )
        allow_trumpet = (
            not single_plucked_guitar and _has_presence(3) and held_cnt[3] >= 8 and sig_cnt[3] * 100 >= held_cnt[3] * 55
        )
        allow_flute = (
            not single_plucked_guitar and _has_presence(4) and held_cnt[4] >= 8 and sig_cnt[4] * 100 >= held_cnt[4] * 65
        )
        allow_keys = (
            not single_plucked_guitar and _has_presence(5) and held_cnt[5] >= 8 and sig_cnt[5] * 100 >= held_cnt[5] * 80
        )
        if tag is not None:  # hand-made tagger: veto only
            allow_violin = allow_violin and tag_allowed[1]
            allow_sax = allow_sax and tag_allowed[2]
            allow_trumpet = allow_trumpet and tag_allowed[3]
            allow_flute = allow_flute and tag_allowed[4]
            allow_keys = allow_keys and tag_allowed[5]

    if tag_allowed[0]:
        fallback_inst = SoloInstrument.GUITAR
    elif allow_keys:
        fallback_inst = SoloInstrument.KEYS
    elif allow_sax:
        fallback_inst = SoloInstrument.SAXOPHONE
    elif allow_violin:
        fallback_inst = SoloInstrument.VIOLIN
    elif allow_trumpet:
        fallback_inst = SoloInstrument.TRUMPET
    elif allow_flute:
        fallback_inst = SoloInstrument.FLUTE
    else:
        fallback_inst = SoloInstrument.GUITAR

    phrase_inst: list[SoloInstrument] = []
    for ph, st in zip(phrases, states):
        if st == 1 and allow_violin:
            inst = SoloInstrument.VIOLIN
        elif st == 2 and allow_sax:
            inst = SoloInstrument.SAXOPHONE
        elif st == 3 and allow_trumpet:
            inst = SoloInstrument.TRUMPET
        elif st == 4 and allow_flute:
            inst = SoloInstrument.FLUTE
        elif st == 5 and allow_keys:
            inst = SoloInstrument.KEYS
        else:
            inst = fallback_inst
        phrase_inst.append(inst)
        for idx in ph:
            nm = notes[idx].midi
            if inst == SoloInstrument.VIOLIN and nm < 55:
                final_inst = fallback_inst
            elif inst == SoloInstrument.TRUMPET and nm < 51:
                final_inst = fallback_inst
            elif inst == SoloInstrument.FLUTE and nm < 59:
                final_inst = fallback_inst
            elif inst == SoloInstrument.SAXOPHONE and nm < 44:
                final_inst = fallback_inst
            else:
                final_inst = inst
            notes[idx].instrument = final_inst

    # 4. Multi-guitar split (Guitar1 / Guitar2 / Guitar3)
    if tag_allowed[0] and not (allow_violin or allow_sax or allow_trumpet or allow_flute or allow_keys):
        _split_multiple_guitars(notes, timbres, stereo_pans, phrases, phrase_inst)


def _split_multiple_guitars(
    notes: list[Note],
    timbres: Sequence[NoteTimbre],
    stereo_pans: Sequence[float],
    phrases: Sequence[Sequence[int]],
    phrase_inst: Sequence[SoloInstrument],
) -> None:
    @dataclass(slots=True)
    class _GPhrase:
        indices: list[int]
        count: int
        dur: float
        upper: float
        sustain: float
        pan: float
        feat: list[float]

    gph: list[_GPhrase] = []
    total_notes = 0
    for ph, inst in zip(phrases, phrase_inst):
        if inst != SoloInstrument.GUITAR or len(ph) < 3:
            continue
        if len(ph) > 18:
            sub_chunks = [ph[k : k + 12] for k in range(0, len(ph), 12) if len(ph[k : k + 12]) >= 3]
        else:
            sub_chunks = [ph]
        for chunk in sub_chunks:
            wsum = su = sm = ss = sp = dur = 0.0
            for idx in chunk:
                tb = timbres[idx]
                w = max(tb.dur_s, 0.05)
                wsum += w
                dur += tb.dur_s
                su += min(tb.upper_ratio, 3.0) * w
                sm += tb.midi * w
                ss += _clamp(tb.sustain_db_s, -18.0, 2.0) * w
                sp += (stereo_pans[idx] if idx < len(stereo_pans) else 0.0) * w
            if wsum <= 0.0:
                continue
            upper = su / wsum
            midi = sm / wsum
            sustain = ss / wsum
            pan = sp / wsum
            total_notes += len(chunk)
            gph.append(
                _GPhrase(
                    indices=list(chunk),
                    count=len(chunk),
                    dur=dur,
                    upper=upper,
                    sustain=sustain,
                    pan=pan,
                    feat=[upper / 0.25, midi / 12.0, sustain / 5.0, pan * 3.0],
                )
            )

    if len(gph) < 4 or total_notes < 40:
        return

    pan_spread = max(p.pan for p in gph) - min(p.pan for p in gph)

    def _score(p: _GPhrase) -> float:
        if pan_spread >= 0.35:
            return p.feat[3] * 1.4 + 0.5 * p.feat[0]
        return p.feat[0] + 0.7 * p.feat[1] + 0.4 * p.feat[2]

    lo_i = 0
    hi_i = 0
    for i, p in enumerate(gph):
        if _score(p) < _score(gph[lo_i]):
            lo_i = i
        if _score(p) > _score(gph[hi_i]):
            hi_i = i
    if lo_i == hi_i:
        return

    def _dist2(a: Sequence[float], b: Sequence[float]) -> float:
        return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 + (a[3] - b[3]) ** 2

    # First try strict 3-cluster split
    if len(gph) >= 6 and total_notes >= 60:
        order = sorted(range(len(gph)), key=lambda idx: _score(gph[idx]))
        cen = [
            list(gph[order[0]].feat),
            list(gph[order[len(order) // 2]].feat),
            list(gph[order[-1]].feat),
        ]
        assign3 = [0] * len(gph)
        ok3 = True
        for _ in range(12):
            changed = False
            for i, p in enumerate(gph):
                best_c = 0
                best_d = _dist2(p.feat, cen[0])
                for c in (1, 2):
                    d = _dist2(p.feat, cen[c])
                    if d < best_d:
                        best_d = d
                        best_c = c
                if assign3[i] != best_c:
                    assign3[i] = best_c
                    changed = True
            s3 = [[0.0] * 4 for _ in range(3)]
            w3 = [0.0, 0.0, 0.0]
            for i, p in enumerate(gph):
                cl = assign3[i]
                pw = max(p.dur, 0.1)
                w3[cl] += pw
                for d in range(4):
                    s3[cl][d] += p.feat[d] * pw
            if any(x <= 0.0 for x in w3):
                ok3 = False
                break
            for c in range(3):
                for d in range(4):
                    cen[c][d] = s3[c][d] / w3[c]
            if not changed:
                break

        if ok3:
            cnt3 = [0, 0, 0]
            ph3 = [0, 0, 0]
            dur3 = [0.0, 0.0, 0.0]
            u3 = [0.0, 0.0, 0.0]
            sus3 = [0.0, 0.0, 0.0]
            p3 = [0.0, 0.0, 0.0]
            intra3 = 0.0
            tot_w3 = 0.0
            for i, p in enumerate(gph):
                cl = assign3[i]
                cnt3[cl] += p.count
                ph3[cl] += 1
                dur3[cl] += p.dur
                u3[cl] += p.upper * p.dur
                sus3[cl] += p.sustain * p.dur
                p3[cl] += p.pan * p.dur
                intra3 += math.sqrt(_dist2(p.feat, cen[cl])) * p.dur
                tot_w3 += p.dur
            if all(cnt3[c] >= 18 and dur3[c] >= 3.5 and ph3[c] >= 2 for c in range(3)):
                mu = [u3[c] / dur3[c] for c in range(3)]
                ms = [sus3[c] / dur3[c] for c in range(3)]
                mp = [p3[c] / dur3[c] for c in range(3)]
                pairs = ((0, 1), (1, 2), (0, 2))
                min_inter = min(math.sqrt(_dist2(cen[a], cen[b])) for a, b in pairs)
                all_pairs_distinct = all(
                    abs(mp[a] - mp[b]) >= 0.24 or abs(mu[a] - mu[b]) >= 0.25 or abs(ms[a] - ms[b]) >= 4.5
                    for a, b in pairs
                )
                mean_intra3 = intra3 / max(tot_w3, 1e-6)
                if all_pairs_distinct and min_inter >= 2.2 and mean_intra3 <= min_inter * 0.45:
                    all_panned = all(abs(mp[a] - mp[b]) >= 0.24 for a, b in pairs)
                    cl_order = [0, 1, 2]
                    if all_panned:
                        cl_order.sort(key=lambda c: mp[c])
                    else:
                        cl_order.sort(key=lambda c: -cnt3[c])

                    def _tag3(cl: int) -> SoloInstrument:
                        if cl == cl_order[0]:
                            return SoloInstrument.GUITAR1
                        if cl == cl_order[1]:
                            return SoloInstrument.GUITAR2
                        return SoloInstrument.GUITAR3

                    for i, p in enumerate(gph):
                        tag = _tag3(assign3[i])
                        for idx in p.indices:
                            if notes[idx].instrument == SoloInstrument.GUITAR:
                                notes[idx].instrument = tag
                    for ph, inst in zip(phrases, phrase_inst):
                        if inst != SoloInstrument.GUITAR:
                            continue
                        leftover = [idx for idx in ph if notes[idx].instrument == SoloInstrument.GUITAR]
                        if not leftover:
                            continue
                        su = sum(min(timbres[idx].upper_ratio, 3.0) for idx in leftover)
                        sm = sum(timbres[idx].midi for idx in leftover)
                        ss = sum(_clamp(timbres[idx].sustain_db_s, -18.0, 2.0) for idx in leftover)
                        sp = sum(stereo_pans[idx] if idx < len(stereo_pans) else 0.0 for idx in leftover)
                        nf = float(len(leftover))
                        f = [(su / nf) / 0.25, (sm / nf) / 12.0, (ss / nf) / 5.0, (sp / nf) * 3.0]
                        best_c = min(range(3), key=lambda c: _dist2(f, cen[c]))
                        tag = _tag3(best_c)
                        for idx in leftover:
                            notes[idx].instrument = tag
                    return

    # 2-cluster split
    c0 = list(gph[lo_i].feat)
    c1 = list(gph[hi_i].feat)
    assign = [0] * len(gph)
    for _ in range(10):
        changed = False
        for i, p in enumerate(gph):
            cl = 1 if _dist2(p.feat, c1) < _dist2(p.feat, c0) else 0
            if assign[i] != cl:
                assign[i] = cl
                changed = True
        s2 = [[0.0] * 4, [0.0] * 4]
        w2 = [0.0, 0.0]
        for i, p in enumerate(gph):
            cl = assign[i]
            pw = max(p.dur, 0.1)
            w2[cl] += pw
            for d in range(4):
                s2[cl][d] += p.feat[d] * pw
        if w2[0] <= 0.0 or w2[1] <= 0.0:
            return
        for d in range(4):
            c0[d] = s2[0][d] / w2[0]
            c1[d] = s2[1][d] / w2[1]
        if not changed:
            break

    cnt = [0, 0]
    ph_cnt = [0, 0]
    dur_c = [0.0, 0.0]
    upper_c = [0.0, 0.0]
    sustain_c = [0.0, 0.0]
    pan_c = [0.0, 0.0]
    intra = 0.0
    total_w = 0.0
    for i, p in enumerate(gph):
        cl = assign[i]
        cnt[cl] += p.count
        ph_cnt[cl] += 1
        dur_c[cl] += p.dur
        upper_c[cl] += p.upper * p.dur
        sustain_c[cl] += p.sustain * p.dur
        pan_c[cl] += p.pan * p.dur
        cen = c0 if cl == 0 else c1
        intra += math.sqrt(_dist2(p.feat, cen)) * p.dur
        total_w += p.dur

    if cnt[0] < 20 or cnt[1] < 20 or dur_c[0] < 4.0 or dur_c[1] < 4.0 or ph_cnt[0] < 2 or ph_cnt[1] < 2:
        return
    mean_u0 = upper_c[0] / dur_c[0]
    mean_u1 = upper_c[1] / dur_c[1]
    mean_s0 = sustain_c[0] / dur_c[0]
    mean_s1 = sustain_c[1] / dur_c[1]
    mean_p0 = pan_c[0] / dur_c[0]
    mean_p1 = pan_c[1] / dur_c[1]
    pan_gap = abs(mean_p1 - mean_p0) >= 0.30
    timbre_gap = abs(mean_u1 - mean_u0) >= 0.30 or abs(mean_s1 - mean_s0) >= 5.5 or pan_gap
    inter = math.sqrt(_dist2(c0, c1))
    mean_intra = intra / max(total_w, 1e-6)
    if not timbre_gap or inter < 2.4 or mean_intra > inter * 0.42:
        return

    if pan_gap:
        g1_cluster = 0 if mean_p0 <= mean_p1 else 1
    elif cnt[1] > cnt[0]:
        g1_cluster = 1
    else:
        g1_cluster = 0

    for i, p in enumerate(gph):
        tag = SoloInstrument.GUITAR1 if assign[i] == g1_cluster else SoloInstrument.GUITAR2
        for idx in p.indices:
            if notes[idx].instrument == SoloInstrument.GUITAR:
                notes[idx].instrument = tag

    for ph, inst in zip(phrases, phrase_inst):
        if inst != SoloInstrument.GUITAR:
            continue
        leftover = [idx for idx in ph if notes[idx].instrument == SoloInstrument.GUITAR]
        if not leftover:
            continue
        su = sum(min(timbres[idx].upper_ratio, 3.0) for idx in leftover)
        sm = sum(timbres[idx].midi for idx in leftover)
        ss = sum(_clamp(timbres[idx].sustain_db_s, -18.0, 2.0) for idx in leftover)
        sp = sum(stereo_pans[idx] if idx < len(stereo_pans) else 0.0 for idx in leftover)
        nf = float(len(leftover))
        f = [(su / nf) / 0.25, (sm / nf) / 12.0, (ss / nf) / 5.0, (sp / nf) * 3.0]
        cl = 1 if _dist2(f, c1) < _dist2(f, c0) else 0
        tag = SoloInstrument.GUITAR1 if cl == g1_cluster else SoloInstrument.GUITAR2
        for idx in leftover:
            notes[idx].instrument = tag


# ---- Shared pitch-tracking helpers for primary + recovery passes ----


def _voiced_runs(
    frames: Sequence[_Frame],
    prom_fn: Callable[[_Frame], float],
    prom_on: float,
    prom_off: float,
) -> list[tuple[int, int]]:
    n = len(frames)
    voiced = [False] * n
    on = False
    for t, f in enumerate(frames):
        p = prom_fn(f)
        on = (p >= prom_off) if on else (p >= prom_on)
        voiced[t] = on
    runs: list[tuple[int, int]] = []
    t = 0
    while t < n:
        if voiced[t]:
            s = t
            while t < n and voiced[t]:
                t += 1
            if t - s >= MIN_RUN_FRAMES:
                runs.append((s, t))
        else:
            t += 1
    return runs


def _viterbi_pitch(
    frames: Sequence[_Frame],
    runs: Sequence[tuple[int, int]],
    jump_clamp: float,
) -> tuple[list[float], list[float]]:
    n = len(frames)
    pitch = [float("nan")] * n
    psal = [0.0] * n
    log = math.log
    inf = float("inf")
    jc = JUMP_COST

    for a, b in runs:
        top0 = frames[a].cands[0][1]
        cost = [-log(c[1] / top0) for c in frames[a].cands]
        back: list[list[int]] = [[] for _ in range(b - a)]
        for t in range(a + 1, b):
            cur = frames[t].cands
            prevc = frames[t - 1].cands
            top = cur[0][1]
            inv_top = 1.0 / top
            nxt = [0.0] * len(cur)
            bt = [0] * len(cur)
            for j, (cm, cs) in enumerate(cur):
                em = -log(cs * inv_top)
                best_k = 0
                best_v = inf
                for k, (pm, _ps) in enumerate(prevc):
                    diff = abs(cm - pm)
                    if diff > jump_clamp:
                        diff = jump_clamp
                    v = cost[k] + jc * diff
                    if v < best_v:
                        best_v = v
                        best_k = k
                nxt[j] = best_v + em
                bt[j] = best_k
            cost = nxt
            back[t - a] = bt
        best_j = 0
        best_c = inf
        for i, v in enumerate(cost):
            if v < best_c:
                best_c = v
                best_j = i
        j = best_j
        for t in range(b - 1, a - 1, -1):
            pitch[t] = frames[t].cands[j][0]
            psal[t] = frames[t].cands[j][1]
            if t > a:
                j = back[t - a][j]
    return (pitch, psal)


def _segment_raw_notes(
    frames: Sequence[_Frame],
    runs: Sequence[tuple[int, int]],
    pitch: Sequence[float],
    ref_win_ms: int,
    split_frames: int,
    min_note_frames: int,
    onset_z: float,
    fm: float,
    fsd: float,
) -> list[tuple[int, int, bool]]:
    raws: list[tuple[int, int, bool]] = []
    ref_f = frames_for(ref_win_ms)
    n_frames = len(frames)
    inv_fsd = 1.0 / fsd
    for a, b in runs:
        s = a
        attacked = True
        t = a + 1
        while t < b:
            length = t - s
            lo = s if s >= t - ref_f else t - ref_f
            refp = _median(list(pitch[lo:t]))
            moved = t + split_frames <= b and all(
                abs(pitch[k] - refp) >= SPLIT_SEMITONES for k in range(t, t + split_frames)
            )
            ft = frames[t].flux
            z = (ft - fm) * inv_fsd
            nxt_flux = frames[t + 1].flux if t + 1 < n_frames else 0.0
            onset = z > onset_z and ft >= frames[t - 1].flux and ft >= nxt_flux and length >= min_note_frames
            if moved or onset:
                raws.append((s, t, attacked))
                s = t
                attacked = onset
            t += 1
        raws.append((s, b, attacked))
    return raws


def _overlap_s(a0: float, a1: float, b0: float, b1: float) -> float:
    d = min(a1, b1) - max(a0, b0)
    return d if d > 0.0 else 0.0


def _recover_treble_voice(
    notes: list[Note],
    all_peaks: Sequence[Sequence[Peak]],
    louds: Sequence[float],
    fluxes: Sequence[float],
    tuning: float,
    table: Sequence[float],
    rate: int,
    loud_ref: float,
    fm: float,
    fsd: float,
    tag: TagTrack | None,
    cancel: threading.Event | None,
) -> None:
    if not all_peaks or (cancel is not None and cancel.is_set()):
        return
    counts = [0, 0, 0, 0]
    for n in notes:
        if n.speech:
            continue
        if n.instrument == SoloInstrument.VIOLIN:
            counts[0] += 1
        elif n.instrument == SoloInstrument.SAXOPHONE:
            counts[1] += 1
        elif n.instrument == SoloInstrument.TRUMPET:
            counts[2] += 1
        elif n.instrument == SoloInstrument.FLUTE:
            counts[3] += 1
    best_idx = max(range(4), key=lambda i: counts[i])
    if counts[best_idx] == 0:
        return
    cfg = (
        (SoloInstrument.VIOLIN, 1, 190.0, 55.0),
        (SoloInstrument.SAXOPHONE, 2, 160.0, 52.0),
        (SoloInstrument.TRUMPET, 3, 160.0, 52.0),
        (SoloInstrument.FLUTE, 4, 235.0, 59.0),
    )[best_idx]
    target_inst, inst_idx, peak_min_hz, min_midi = cfg

    sal = [0.0] * N_BINS
    t_frames: list[_Frame] = []
    is_set = cancel.is_set if cancel is not None else None
    for i, peaks in enumerate(all_peaks):
        if (i & 255) == 0 and is_set is not None and is_set():
            return
        salience_band(peaks, peak_min_hz, min_midi, tuning, table, sal)
        c = _candidates(sal)
        if c:
            b0 = c[0][0]
            rival = 0.0
            for om, os_ in c[1:]:
                if not _related(om, b0) and os_ > rival:
                    rival = os_
            c = c[:CANDIDATES]
        else:
            rival = 0.0
        t_frames.append(_Frame(cands=c, rival=rival, loud=louds[i], flux=fluxes[i]))

    best_sals = [f.cands[0][1] for f in t_frames if f.cands]
    t_s_ref = max(_percentile(best_sals, 0.95), 1e-9)

    def _t_prom(f: _Frame) -> float:
        if not f.cands:
            return 0.0
        b = f.cands[0]
        if b[1] < 0.22 * t_s_ref or f.loud < LOUD_MIN * loud_ref:
            return 0.0
        return b[1] / max(f.rival, 0.05 * t_s_ref)

    runs = _voiced_runs(t_frames, _t_prom, 1.24, 1.08)
    if not runs:
        return
    pitch, psal = _viterbi_pitch(t_frames, runs, 24.0)
    raws = _segment_raw_notes(t_frames, runs, pitch, 400, SPLIT_FRAMES, MIN_NOTE_FRAMES, ONSET_Z, fm, fsd)

    inv_rate = 1.0 / rate
    half_n = N // 2

    def _time(t: int) -> float:
        return (t * HOP + half_n) * inv_rate

    cands: list[tuple[Note, NoteFeat, NoteTimbre, int, int]] = []
    prev_loud = 0.0
    prev_end = 0
    for a, b, attacked in raws:
        peak = max(psal[a:b])
        faded = not attacked and a == prev_end and peak < FADE_RATIO * prev_loud
        if not faded:
            prev_loud = peak
        prev_end = b
        if faded or b - a < MIN_NOTE_FRAMES:
            continue
        ps = list(pitch[a:b])
        half = max(min(MIN_NOTE_FRAMES, len(ps)), len(ps) // 2)
        med_head = _median(ps[:half])
        med_all = _median(list(ps))
        med = med_head if abs(med_all - med_head) > 6.0 else med_all
        plo = min(ps)
        phi = max(ps)
        if 0.3 <= (phi - plo) <= 1.2 and abs(med - 0.5 * (plo + phi)) < 1.0:
            med = 0.5 * (plo + phi)
        q = max(1, (b - a) // 5)
        head = _median(ps[:q])
        tail = _median(ps[-q:])
        midi = _round_half_away(med)
        if midi < min_midi:
            continue
        conf = sum(_clamp((_t_prom(t_frames[t]) - 1.0) / 1.2, 0.0, 1.0) for t in range(a, b)) / (b - a)
        if conf < 0.12:
            continue
        vel = max(t_frames[t].loud for t in range(a, b)) / loud_ref
        pk = max(range(a, b), key=lambda t: psal[t])
        swell = (pk - a) > 0.3 * (b - a) and psal[a] < 0.5 * psal[pk]
        rng = phi - plo
        bent = rng >= 0.3 and abs(pitch[b - 1] - pitch[a]) >= 0.6 * rng
        grid = _note_grid(pitch[a:b])
        timbre = _extract_timbre(a, b, med, tuning, attacked, swell, bent, grid, pitch, psal, all_peaks)
        feat = NoteFeat(
            cents=(med - midi) * 100.0,
            glide=(b - a) >= frames_for(360) and abs(tail - head) >= GLIDE_SEMITONES,
            frames=b - a,
            midi=med,
            drift=_note_drift(pitch[a:b]),
            slope=_note_slope(pitch[a:b]),
            grid=grid,
            swell=swell,
        )
        note = Note(
            start=_r3(_time(a)),
            end=_r3(_time(b)),
            midi=int(midi),
            cents=float(_round_half_away((med - midi) * 100.0)),
            velocity=_r3(_clamp(vel, 0.0, 1.0)),
            confidence=_r3(conf),
            instrument=target_inst,
            speech=False,
            base=int(_round_half_away(pitch[a])),
            bent=bent,
        )
        cands.append((note, feat, timbre, a, b))

    if not cands:
        return

    t_notes: list[Note] = []
    t_timbres: list[NoteTimbre] = []
    i = 0
    while i < len(cands):
        j = i + 1
        while j < len(cands) and cands[j][0].start - cands[j - 1][0].end < PHRASE_GAP_S:
            j += 1
        ph = cands[i:j]
        if not is_speech([c[1] for c in ph]):
            for note, _feat, tb, ca, cb in ph:
                up = sum(1 for t in range(ca, cb) if _upper_octave_frame(pitch[t], all_peaks[t], tuning))
                if cb - ca >= frames_for(150) and up >= 0.6 * (cb - ca) and note.midi + 12 <= int(MIDI_HI):
                    note.midi += 12
                    note.base += 12
                    tb.midi += 12.0
                t_notes.append(note)
                t_timbres.append(tb)
        i = j

    if not t_notes:
        return
    octave_continuity(t_notes)
    filtered_notes: list[Note] = []
    filtered_timbres: list[NoteTimbre] = []
    for n, tb in zip(t_notes, t_timbres):
        if n.midi >= min_midi:
            tb.midi = float(n.midi)
            filtered_notes.append(n)
            filtered_timbres.append(tb)
    if not filtered_notes:
        return

    primary_target_spans = [(n.start, n.end) for n in notes if not n.speech and n.instrument == target_inst]
    guitar_set = (None, SoloInstrument.GUITAR, SoloInstrument.GUITAR1, SoloInstrument.GUITAR2, SoloInstrument.GUITAR3)

    kept: list[tuple[Note, NoteTimbre, bool, bool]] = []
    for rn, tb in zip(filtered_notes, filtered_timbres):
        dur = max(rn.end - rn.start, 1e-6)
        dup = False
        harm_ghost = False
        for p in notes:
            if p.end <= rn.start or p.start >= rn.end:
                continue
            ov = _overlap_s(rn.start, rn.end, p.start, p.end)
            if ov <= 0.0:
                continue
            if p.speech:
                if ov >= 0.40 * dur:
                    dup = True
                    break
                continue
            if p.instrument not in guitar_set:
                if ov >= 0.40 * dur or (ov >= 0.04 and abs(rn.midi - p.midi) <= 1):
                    dup = True
                    break
            else:
                if ov >= 0.35 * dur and abs(rn.midi - p.midi) <= 1:
                    dup = True
                    break
                if ov >= 0.40 * dur and rn.midi > p.midi:
                    diff = rn.midi - p.midi
                    if abs(diff - 12) <= 1 or abs(diff - 19) <= 1 or abs(diff - 24) <= 1:
                        harm_ghost = True
        if dup:
            continue
        has_own_tone = tb.upper_ratio >= 0.25 and (tb.sustain_db_s >= -5.0 or tb.vib_score >= 0.20 or tb.swell)
        kept.append((rn, tb, harm_ghost, has_own_tone))

    if not kept:
        return

    added: list[Note] = []
    idx = 0
    while idx < len(kept):
        end_idx = idx + 1
        while end_idx < len(kept) and kept[end_idx][0].start - kept[end_idx - 1][0].end < 0.55:
            end_idx += 1
        ph_items = [x for x in kept[idx:end_idx] if not x[2] or x[3]]
        if ph_items:
            ph_start = ph_items[0][0].start
            ph_end = ph_items[-1][0].end
            nearest_dist = float("inf")
            for s, e in primary_target_spans:
                d = (s - ph_end) if ph_end < s else ((ph_start - e) if ph_start > e else 0.0)
                if d < nearest_dist:
                    nearest_dist = d
            sc_t = sc_g = total_w = ph_dur = 0.0
            held_cnt = plucked_cnt = sig_cnt = high_cnt = 0
            for _rn, tb, _hg, _ot in ph_items:
                ns = _note_instrument_scores(tb)
                sc_t += ns[inst_idx] * tb.weight
                sc_g += ns[0] * tb.weight
                total_w += tb.weight
                ph_dur += tb.dur_s
                if tb.midi >= 67.0:
                    high_cnt += 1
                if tb.dur_s >= 0.24:
                    held_cnt += 1
                    if tb.sustain_db_s <= -5.5 and tb.tilt_drop_db >= 3.5 and not tb.swell:
                        plucked_cnt += 1
                    if target_inst == SoloInstrument.VIOLIN:
                        is_sig = tb.swell or tb.vib_score >= 0.22 or (tb.sustain_db_s >= -3.5 and tb.tilt_drop_db <= 2.4)
                    elif target_inst == SoloInstrument.SAXOPHONE:
                        is_sig = tb.sustain_db_s >= -3.5 and tb.h2_h3_share >= 0.40 and tb.tilt_drop_db <= 2.5
                    elif target_inst == SoloInstrument.TRUMPET:
                        is_sig = tb.sustain_db_s >= -3.5 and tb.upper_ratio >= 0.62 and tb.tilt_drop_db <= 1.0
                    elif target_inst == SoloInstrument.FLUTE:
                        is_sig = tb.sustain_db_s >= -3.8 and tb.h1_share >= 0.58 and tb.upper_ratio <= 0.24
                    else:
                        is_sig = False
                    if is_sig:
                        sig_cnt += 1

            if tag is not None and tag.neural:
                ph_mid = 0.5 * (ph_start + ph_end)
                probs = tag.probs_at(ph_mid).solo_array()
                p95 = [
                    max(tag.guitar.p95, 0.15),
                    max(tag.violin.p95, 0.15),
                    max(tag.saxophone.p95, 0.15),
                    max(tag.trumpet.p95, 0.15),
                    max(tag.flute.p95, 0.15),
                    max(tag.keys.p95, 0.15),
                ]
                rel_t = probs[inst_idx] / p95[inst_idx]
                rel_other = max(
                    (probs[c] / p95[c] for c in range(N_INST) if c != inst_idx and tag.allows_solo(c)),
                    default=0.0,
                )
                if rel_t >= 0.25 and rel_t >= rel_other * 0.65:
                    accept = True
                elif rel_t < 0.08 and rel_other >= 0.30:
                    accept = False
                elif nearest_dist <= 6.0:
                    accept = sig_cnt > 0 or sc_t > sc_g - 0.5 * total_w
                else:
                    accept = False
            elif nearest_dist <= 6.0:
                accept = not (sc_g > sc_t + 1.5 * total_w and high_cnt == 0 and sig_cnt == 0)
            else:
                accept = (
                    len(ph_items) >= 3
                    and ph_dur >= 0.8
                    and sc_t > sc_g + 0.6 * total_w
                    and (held_cnt == 0 or plucked_cnt * 2 < held_cnt)
                    and (sig_cnt >= 1 or high_cnt * 2 >= len(ph_items))
                )
            if accept:
                for rn, _tb, _hg, _ot in ph_items:
                    added.append(rn)
        idx = end_idx

    if added:
        notes.extend(added)
        notes.sort(key=lambda n: (n.start, n.midi))


def recover_keys_accompaniment(
    notes: list[Note],
    all_peaks: Sequence[Sequence[Peak]],
    louds: Sequence[float],
    fluxes: Sequence[float],
    tuning: float,
    table: Sequence[float],
    rate: int,
    loud_ref: float,
    fm: float,
    fsd: float,
    cancel: threading.Event | None,
) -> None:
    """Recover mid-register piano accompaniment under a louder lead voice."""
    if not all_peaks or (cancel is not None and cancel.is_set()):
        return
    keys_cnt = sum(1 for n in notes if not n.speech and n.instrument == SoloInstrument.KEYS)
    other_cnt = sum(1 for n in notes if not n.speech and n.instrument not in (None, SoloInstrument.KEYS))
    if keys_cnt == 0 or other_cnt == 0:
        return

    n_frames = len(all_peaks)
    half_n = N * 0.5

    def _frame_of(t_s: float) -> int:
        return int(_clamp(_round_half_away((t_s * rate - half_n) / HOP), 0.0, float(n_frames)))

    def _time(t: int) -> float:
        return (t * HOP + N // 2) / rate

    has_keys = [False] * n_frames
    is_speech_frame = [False] * n_frames
    lead_f0 = [0.0] * n_frames
    for note in notes:
        a = min(_frame_of(note.start), n_frames)
        b = min(_frame_of(note.end), n_frames)
        if note.speech:
            for f in range(a, b):
                is_speech_frame[f] = True
            continue
        if note.instrument == SoloInstrument.KEYS:
            for f in range(a, b):
                has_keys[f] = True
        else:
            f0 = 440.0 * (2.0 ** ((note.midi + note.cents / 100.0 + tuning - 69.0) / 12.0))
            for f in range(a, b):
                if lead_f0[f] == 0.0:
                    lead_f0[f] = f0

    _recover_residual_voice(
        notes=notes,
        all_peaks=all_peaks,
        louds=louds,
        fluxes=fluxes,
        tuning=tuning,
        table=table,
        rate=rate,
        loud_ref=loud_ref,
        fm=fm,
        fsd=fsd,
        cancel=cancel,
        target_inst=SoloInstrument.KEYS,
        skip_frames=[has_keys[i] or is_speech_frame[i] for i in range(n_frames)],
        active_f0s=[[lead_f0[i]] if lead_f0[i] > 0.0 else [] for i in range(n_frames)],
        max_k=7,
        min_hz=130.0,
        max_hz=2400.0,
        min_midi=48.0,
        max_midi=76.0,
        jump_clamp=18.0,
        loud_min=0.24,
        prom_on=1.22,
        prom_off=1.08,
        min_conf=0.14,
        split_f=SPLIT_FRAMES,
        min_note_f=MIN_NOTE_FRAMES,
        onset_z=ONSET_Z,
        fade_ratio=FADE_RATIO,
    )


def _recover_second_guitar(
    notes: list[Note],
    all_peaks: Sequence[Sequence[Peak]],
    louds: Sequence[float],
    fluxes: Sequence[float],
    tuning: float,
    table: Sequence[float],
    rate: int,
    loud_ref: float,
    fm: float,
    fsd: float,
    capture: CaptureLevel,
    cancel: threading.Event | None,
) -> None:
    if not all_peaks or (cancel is not None and cancel.is_set()):
        return
    g1_cnt = sum(1 for n in notes if not n.speech and n.instrument == SoloInstrument.GUITAR1)
    g2_cnt = sum(1 for n in notes if not n.speech and n.instrument == SoloInstrument.GUITAR2)
    if g1_cnt == 0 or g2_cnt == 0:
        return

    n_frames = len(all_peaks)
    half_n = N * 0.5

    def _frame_of(t_s: float) -> int:
        return int(_clamp(_round_half_away((t_s * rate - half_n) / HOP), 0.0, float(n_frames)))

    has_g2 = [False] * n_frames
    is_speech_frame = [False] * n_frames
    lead_f0 = [0.0] * n_frames
    for note in notes:
        a = min(_frame_of(note.start), n_frames)
        b = min(_frame_of(note.end), n_frames)
        if note.speech:
            for f in range(a, b):
                is_speech_frame[f] = True
            continue
        if note.instrument == SoloInstrument.GUITAR2:
            for f in range(a, b):
                has_g2[f] = True
        elif note.instrument == SoloInstrument.GUITAR1:
            f0 = 440.0 * (2.0 ** ((note.midi + note.cents / 100.0 + tuning - 69.0) / 12.0))
            for f in range(a, b):
                if lead_f0[f] == 0.0:
                    lead_f0[f] = f0

    if capture == CaptureLevel.STANDARD:
        params = (0.24, 1.45, 1.18, 0.15, frames_for(70), frames_for(60), 2.6)
    elif capture == CaptureLevel.HIGH:
        params = (0.20, 1.25, 1.08, 0.10, frames_for(60), frames_for(50), 2.1)
    else:
        params = (0.16, 1.15, 1.04, 0.06, frames_for(40), frames_for(40), 1.9)

    _recover_residual_voice(
        notes=notes,
        all_peaks=all_peaks,
        louds=louds,
        fluxes=fluxes,
        tuning=tuning,
        table=table,
        rate=rate,
        loud_ref=loud_ref,
        fm=fm,
        fsd=fsd,
        cancel=cancel,
        target_inst=SoloInstrument.GUITAR2,
        skip_frames=[has_g2[i] or is_speech_frame[i] for i in range(n_frames)],
        active_f0s=[[lead_f0[i]] if lead_f0[i] > 0.0 else [] for i in range(n_frames)],
        max_k=6,
        min_hz=110.0,
        max_hz=3000.0,
        min_midi=45.0,
        max_midi=79.0,
        jump_clamp=24.0,
        loud_min=params[0],
        prom_on=params[1],
        prom_off=params[2],
        min_conf=params[3],
        split_f=params[4],
        min_note_f=params[5],
        onset_z=params[6],
        fade_ratio=0.45,
    )


def _recover_third_guitar(
    notes: list[Note],
    all_peaks: Sequence[Sequence[Peak]],
    louds: Sequence[float],
    fluxes: Sequence[float],
    tuning: float,
    table: Sequence[float],
    rate: int,
    loud_ref: float,
    fm: float,
    fsd: float,
    capture: CaptureLevel,
    cancel: threading.Event | None,
) -> None:
    if not all_peaks or (cancel is not None and cancel.is_set()):
        return
    g3_cnt = sum(1 for n in notes if not n.speech and n.instrument == SoloInstrument.GUITAR3)
    other_cnt = sum(
        1 for n in notes if not n.speech and n.instrument in (SoloInstrument.GUITAR1, SoloInstrument.GUITAR2)
    )
    if g3_cnt == 0 or other_cnt == 0:
        return

    n_frames = len(all_peaks)
    half_n = N * 0.5

    def _frame_of(t_s: float) -> int:
        return int(_clamp(_round_half_away((t_s * rate - half_n) / HOP), 0.0, float(n_frames)))

    has_g3 = [False] * n_frames
    is_speech_frame = [False] * n_frames
    active_f0s: list[list[float]] = [[] for _ in range(n_frames)]
    for note in notes:
        a = min(_frame_of(note.start), n_frames)
        b = min(_frame_of(note.end), n_frames)
        if note.speech:
            for f in range(a, b):
                is_speech_frame[f] = True
            continue
        if note.instrument == SoloInstrument.GUITAR3:
            for f in range(a, b):
                has_g3[f] = True
        elif note.instrument in (SoloInstrument.GUITAR1, SoloInstrument.GUITAR2):
            f0 = 440.0 * (2.0 ** ((note.midi + note.cents / 100.0 + tuning - 69.0) / 12.0))
            for f in range(a, b):
                slots = active_f0s[f]
                if not slots:
                    slots.append(f0)
                elif len(slots) == 1 and abs(slots[0] - f0) > 1.0:
                    slots.append(f0)

    if capture == CaptureLevel.STANDARD:
        params = (0.25, 1.45, 1.18, 0.15, frames_for(70), frames_for(60), 2.6)
    elif capture == CaptureLevel.HIGH:
        params = (0.22, 1.28, 1.09, 0.10, frames_for(60), frames_for(50), 2.1)
    else:
        params = (0.18, 1.16, 1.04, 0.06, frames_for(40), frames_for(40), 1.9)

    _recover_residual_voice(
        notes=notes,
        all_peaks=all_peaks,
        louds=louds,
        fluxes=fluxes,
        tuning=tuning,
        table=table,
        rate=rate,
        loud_ref=loud_ref,
        fm=fm,
        fsd=fsd,
        cancel=cancel,
        target_inst=SoloInstrument.GUITAR3,
        skip_frames=[has_g3[i] or is_speech_frame[i] for i in range(n_frames)],
        active_f0s=active_f0s,
        max_k=5,
        min_hz=110.0,
        max_hz=3000.0,
        min_midi=45.0,
        max_midi=79.0,
        jump_clamp=24.0,
        loud_min=params[0],
        prom_on=params[1],
        prom_off=params[2],
        min_conf=params[3],
        split_f=params[4],
        min_note_f=params[5],
        onset_z=params[6],
        fade_ratio=0.45,
    )


def _recover_residual_voice(
    *,
    notes: list[Note],
    all_peaks: Sequence[Sequence[Peak]],
    louds: Sequence[float],
    fluxes: Sequence[float],
    tuning: float,
    table: Sequence[float],
    rate: int,
    loud_ref: float,
    fm: float,
    fsd: float,
    cancel: threading.Event | None,
    target_inst: SoloInstrument,
    skip_frames: Sequence[bool],
    active_f0s: Sequence[Sequence[float]],
    max_k: int,
    min_hz: float,
    max_hz: float,
    min_midi: float,
    max_midi: float,
    jump_clamp: float,
    loud_min: float,
    prom_on: float,
    prom_off: float,
    min_conf: float,
    split_f: int,
    min_note_f: int,
    onset_z: float,
    fade_ratio: float,
) -> None:
    sal = [0.0] * N_BINS
    r_frames: list[_Frame] = []
    is_set = cancel.is_set if cancel is not None else None
    max_target = max_hz * 1.1

    for i, peaks in enumerate(all_peaks):
        if (i & 255) == 0 and is_set is not None and is_set():
            return
        f0s = active_f0s[i]
        if skip_frames[i] or not f0s:
            r_frames.append(_Frame(cands=[], rival=0.0, loud=louds[i], flux=fluxes[i]))
            continue
        residual: list[Peak] = []
        for pk in peaks:
            pf = pk.freq
            if pf < min_hz or pf > max_hz:
                continue
            is_other = False
            for lf in f0s:
                for k in range(1, max_k + 1):
                    target = lf * k
                    if target > max_target:
                        break
                    if abs(pf / target - 1.0) <= 0.042:
                        is_other = True
                        break
                if is_other:
                    break
            if not is_other:
                residual.append(pk)
        if not residual:
            r_frames.append(_Frame(cands=[], rival=0.0, loud=louds[i], flux=fluxes[i]))
            continue
        salience_band(residual, min_hz, min_midi, tuning, table, sal)
        c = [(m, s) for m, s in _candidates(sal) if min_midi <= m <= max_midi]
        if c:
            b0 = c[0][0]
            rival = 0.0
            for om, os_ in c[1:]:
                if not _related(om, b0) and os_ > rival:
                    rival = os_
            c = c[:CANDIDATES]
        else:
            rival = 0.0
        r_frames.append(_Frame(cands=c, rival=rival, loud=louds[i], flux=fluxes[i]))

    best_sals = [f.cands[0][1] for f in r_frames if f.cands]
    if len(best_sals) < MIN_RUN_FRAMES:
        return
    s_ref = max(_percentile(best_sals, 0.95), 1e-9)

    def _prom(f: _Frame) -> float:
        if not f.cands:
            return 0.0
        b = f.cands[0]
        if b[1] < loud_min * s_ref or f.loud < LOUD_MIN * loud_ref:
            return 0.0
        return b[1] / max(f.rival, 0.06 * s_ref)

    runs = _voiced_runs(r_frames, _prom, prom_on, prom_off)
    if not runs:
        return
    pitch, psal = _viterbi_pitch(r_frames, runs, jump_clamp)
    raws = _segment_raw_notes(r_frames, runs, pitch, 360, split_f, min_note_f, onset_z, fm, fsd)

    inv_rate = 1.0 / rate
    half_n = N // 2
    added: list[Note] = []
    prev_loud = 0.0
    prev_end = 0
    min_m_i = int(min_midi)
    max_m_i = int(max_midi)

    for a, b, attacked in raws:
        peak = max(psal[a:b])
        faded = not attacked and a == prev_end and peak < fade_ratio * prev_loud
        if not faded:
            prev_loud = peak
        prev_end = b
        if faded or b - a < min_note_f:
            continue
        med = _median(list(pitch[a:b]))
        midi = int(_round_half_away(med))
        if midi < min_m_i or midi > max_m_i:
            continue
        conf = sum(_clamp((_prom(r_frames[t]) - 1.0) / 1.2, 0.0, 1.0) for t in range(a, b)) / (b - a)
        if conf < min_conf:
            continue
        start = _r3((a * HOP + half_n) * inv_rate)
        end = _r3((b * HOP + half_n) * inv_rate)
        dur = max(end - start, 1e-6)
        skip = False
        for p in notes:
            if p.end <= start or p.start >= end:
                continue
            ov = _overlap_s(start, end, p.start, p.end)
            if ov <= 0.0:
                continue
            if p.speech or p.instrument == target_inst:
                if ov >= 0.35 * dur:
                    skip = True
                    break
            elif ov >= 0.50 * dur and abs(midi - p.midi) % 12 == 0:
                skip = True
                break
        if skip:
            continue
        vel = max(r_frames[t].loud for t in range(a, b)) / loud_ref
        added.append(
            Note(
                start=start,
                end=end,
                midi=midi,
                cents=float(_round_half_away((med - midi) * 100.0)),
                velocity=_r3(_clamp(vel * 0.85, 0.15, 1.0)),
                confidence=_r3(conf),
                instrument=target_inst,
                speech=False,
                base=int(_round_half_away(pitch[a])),
                bent=False,
            )
        )

    if added:
        notes.extend(added)
        notes.sort(key=lambda n: (n.start, n.midi))


def _dominant_instrument(notes: Sequence[Note], start: float, end: float) -> SoloInstrument | None:
    totals: dict[SoloInstrument, float] = {i: 0.0 for i in ALL_SOLO_INSTRUMENTS}
    for n in notes:
        if n.speech or n.start < start or n.start >= end:
            continue
        if n.instrument is not None:
            totals[n.instrument] += max(n.end - n.start, 0.05)
    best_inst: SoloInstrument | None = None
    best_d = 0.0
    for inst in ALL_SOLO_INSTRUMENTS:
        d = totals[inst]
        if d > best_d:
            best_d = d
            best_inst = inst
    return best_inst


def present_instruments(notes: Sequence[Note]) -> list[SoloInstrument]:
    counts: dict[SoloInstrument, int] = {i: 0 for i in ALL_SOLO_INSTRUMENTS}
    for n in notes:
        if not n.speech and n.instrument is not None:
            counts[n.instrument] += 1
    out = [(inst, cnt) for inst, cnt in counts.items() if cnt > 0]

    def _rank(i: SoloInstrument) -> int:
        if i == SoloInstrument.GUITAR:
            return 0
        if i == SoloInstrument.GUITAR1:
            return 1
        if i == SoloInstrument.GUITAR2:
            return 2
        if i == SoloInstrument.GUITAR3:
            return 3
        return 4

    out.sort(key=lambda item: (-item[1], _rank(item[0])))
    return [inst for inst, _ in out]


def _key_from_notes(notes: Sequence[Note]) -> ScaleKey | None:
    h = [0.0] * 12
    for n in notes:
        if not n.speech:
            h[n.midi % 12] += n.end - n.start
    k = find_key(h)
    return ScaleKey(root=k.root, minor=k.minor) if k is not None else None


@dataclass(slots=True)
class Transcription:
    notes: list[Note]
    speech: list[tuple[float, float]]
    duration: float
    capture: CaptureLevel

    def with_sections(self, beats: Sequence[float], key: ScaleKey | None, beats_per_bar: int = 4) -> Melody:
        resolved_key = key if key is not None else _key_from_notes(self.notes)
        secs = sections(self.notes, self.speech, beats, self.duration, resolved_key, beats_per_bar)
        for s in secs:
            if s.kind == "solo":
                s.instrument = _dominant_instrument(self.notes, s.start, s.end)
        insts = present_instruments(self.notes)
        return Melody(
            notes=self.notes,
            sections=secs,
            instruments=insts,
            version=MELODY_CLASSIFIER_VERSION,
            capture=self.capture,
        )


def transcribe(x: Sequence[float], rate: int, cancel: threading.Event | None) -> Transcription:
    return transcribe_with_capture(x, rate, None, None, CaptureLevel.MAX, cancel)


def transcribe_with_context(
    x: Sequence[float],
    rate: int,
    tag: TagTrack | None,
    stereo_pcm: tuple[Sequence[float], int, int] | None,
    cancel: threading.Event | None,
) -> Transcription:
    return transcribe_with_capture(x, rate, tag, stereo_pcm, CaptureLevel.MAX, cancel)


def transcribe_with_capture(
    x: Sequence[float],
    rate: int,
    tag: TagTrack | None,
    stereo_pcm: tuple[Sequence[float], int, int] | None,
    capture: CaptureLevel,
    cancel: threading.Event | None,
) -> Transcription:
    duration = len(x) / rate
    r = float(rate)
    kmax = min(int(5000.0 * N / r), N // 2)
    all_peaks: list[list[Peak]] = []
    louds: list[float] = []
    fluxes: list[float] = []
    prev: list[float] = []
    log = math.log
    sqrt = math.sqrt
    isfinite = math.isfinite

    def _per_frame(_t: int, mag: list[float]) -> None:
        nonlocal prev
        peaks = pick_peaks(mag, r, N, 70.0, 5000.0)
        if len(peaks) > MAX_PEAKS:
            peaks.sort(key=lambda p: p.amp, reverse=True)
            del peaks[MAX_PEAKS:]
        else:
            peaks.sort(key=lambda p: p.amp, reverse=True)
        louds.append(sqrt(sum(p.amp * p.amp for p in peaks)))
        all_peaks.append(peaks)
        cur = [log(1.0 + 100.0 * m) if (isfinite(m) and m >= 0.0) else float("nan") for m in mag[:kmax]]
        if not prev:
            f = 0.0
        else:
            s_fl = 0.0
            for c_v, p_v in zip(cur, prev):
                d = c_v - p_v
                if d > 0.0:
                    s_fl += d
            f = s_fl if isfinite(s_fl) else 0.0
        fluxes.append(f)
        prev = cur

    # Progress (agy L7): the STFT is ~70 % of this step, the rest is reported
    # pass by pass below.
    with sub_span(0.0, 0.70):
        stft_for_each(x, N, HOP, cancel, _per_frame)
    tuning = estimate_tuning(all_peaks)

    # Pass 2: salience candidates
    table = _SPREAD_TABLE
    sal = [0.0] * N_BINS
    frames: list[_Frame] = []
    is_set = cancel.is_set if cancel is not None else None
    n_peaks = max(1, len(all_peaks))
    for i, peaks in enumerate(all_peaks):
        if (i & 255) == 0:
            if is_set is not None and is_set():
                raise Cancelled("cancelled")
            report_fraction(0.70 + 0.10 * i / n_peaks)
        salience_band(peaks, 0.0, MIDI_LO, tuning, table, sal)
        c = _candidates(sal)
        if c:
            b0 = c[0][0]
            rival = 0.0
            for om, os_ in c[1:]:
                if not _related(om, b0) and os_ > rival:
                    rival = os_
            c = c[:CANDIDATES]
        else:
            rival = 0.0
        frames.append(_Frame(cands=c, rival=rival, loud=louds[i], flux=fluxes[i]))

    check_cancel(cancel)
    n = len(frames)
    inv_rate = 1.0 / rate
    half_n = N // 2

    def _time(t: int) -> float:
        return (t * HOP + half_n) * inv_rate

    best_sals = [f.cands[0][1] for f in frames if f.cands]
    s_ref = max(_percentile(best_sals, 0.95), 1e-9)
    loud_ref = max(_percentile(list(louds), 0.95), 1e-9)
    n_safe = max(1, n)
    fm = sum(fluxes) / n_safe
    fsd = max(sqrt(sum((fv - fm) ** 2 for fv in fluxes) / n_safe), 1e-9)

    # Only the neural tagger may switch to the band-mix settings (agy H8).
    band_mix = tag is not None and tag.neural and (tag.allows_drums() or tag.allows_bass())
    if capture == CaptureLevel.STANDARD and band_mix:
        prom_on, prom_off, split_f, min_nf, onset_z, fade_ratio, min_conf = (
            PROM_ON, PROM_OFF, SPLIT_FRAMES, MIN_NOTE_FRAMES, ONSET_Z, FADE_RATIO, MIN_CONFIDENCE
        )
    elif capture == CaptureLevel.STANDARD and not band_mix:
        prom_on, prom_off, split_f, min_nf, onset_z, fade_ratio, min_conf = (
            1.75, 1.35, SPLIT_FRAMES, MIN_NOTE_FRAMES, ONSET_Z, FADE_RATIO, 0.28
        )
    elif capture == CaptureLevel.HIGH and band_mix:
        prom_on, prom_off, split_f, min_nf, onset_z, fade_ratio, min_conf = (
            1.32, 1.12, frames_for(60), frames_for(50), 2.2, 0.55, 0.12
        )
    elif capture == CaptureLevel.MAX and band_mix:
        prom_on, prom_off, split_f, min_nf, onset_z, fade_ratio, min_conf = (
            1.16, 1.04, frames_for(40), frames_for(40), 1.8, 0.40, 0.06
        )
    else:
        prom_on, prom_off, split_f, min_nf, onset_z, fade_ratio, min_conf = (
            PROM_ON, PROM_OFF, SPLIT_FRAMES, MIN_NOTE_FRAMES, ONSET_Z, FADE_RATIO, MIN_CONFIDENCE
        )

    def _prom(f: _Frame) -> float:
        if not f.cands:
            return 0.0
        b = f.cands[0]
        if b[1] < LOUD_MIN * s_ref:
            return 0.0
        return b[1] / max(f.rival, 0.05 * s_ref)

    report_fraction(0.80)
    runs = _voiced_runs(frames, _prom, prom_on, prom_off)
    pitch, psal = _viterbi_pitch(frames, runs, 24.0)
    report_fraction(0.82)
    raws = _segment_raw_notes(frames, runs, pitch, 400, split_f, min_nf, onset_z, fm, fsd)
    report_fraction(0.83)

    cands: list[tuple[Note, NoteFeat, NoteTimbre, int, int]] = []
    prev_loud = 0.0
    prev_end = 0
    for a, b, attacked in raws:
        peak = max(psal[a:b])
        faded = not attacked and a == prev_end and peak < fade_ratio * prev_loud
        if not faded:
            prev_loud = peak
        prev_end = b
        if faded or b - a < min_nf:
            continue
        ps = list(pitch[a:b])
        half = max(min(min_nf, len(ps)), len(ps) // 2)
        med_head = _median(ps[:half])
        med_all = _median(list(ps))
        med = med_head if abs(med_all - med_head) > 6.0 else med_all
        plo = min(ps)
        phi = max(ps)
        if 0.3 <= (phi - plo) <= 1.2 and abs(med - 0.5 * (plo + phi)) < 1.0:
            med = 0.5 * (plo + phi)
        q = max(1, (b - a) // 5)
        head = _median(ps[:q])
        tail = _median(ps[-q:])
        midi = _round_half_away(med)
        conf = sum(_clamp((_prom(frames[t]) - 1.0) / 1.5, 0.0, 1.0) for t in range(a, b)) / (b - a)
        if conf < min_conf:
            continue
        vel = max(frames[t].loud for t in range(a, b)) / loud_ref
        pk = max(range(a, b), key=lambda t: psal[t])
        swell = (pk - a) > 0.3 * (b - a) and psal[a] < 0.5 * psal[pk]
        rng = phi - plo
        bent = rng >= 0.3 and abs(pitch[b - 1] - pitch[a]) >= 0.6 * rng
        grid = _note_grid(pitch[a:b])
        timbre = _extract_timbre(a, b, med, tuning, attacked, swell, bent, grid, pitch, psal, all_peaks)
        feat = NoteFeat(
            cents=(med - midi) * 100.0,
            glide=(b - a) >= frames_for(360) and abs(tail - head) >= GLIDE_SEMITONES,
            frames=b - a,
            midi=med,
            drift=_note_drift(pitch[a:b]),
            slope=_note_slope(pitch[a:b]),
            grid=grid,
            swell=swell,
        )
        note = Note(
            start=_r3(_time(a)),
            end=_r3(_time(b)),
            midi=int(midi),
            cents=float(_round_half_away((med - midi) * 100.0)),
            velocity=_r3(_clamp(vel, 0.0, 1.0)),
            confidence=_r3(conf),
            instrument=None,
            speech=False,
            base=int(_round_half_away(pitch[a])),
            bent=bent,
        )
        cands.append((note, feat, timbre, a, b))

    # Speech rejection per phrase
    phrases: list[tuple[int, int, float, float, bool]] = []
    i = 0
    while i < len(cands):
        j = i + 1
        while j < len(cands) and cands[j][0].start - cands[j - 1][0].end < PHRASE_GAP_S:
            j += 1
        ph = cands[i:j]
        sp_flag = is_speech([c[1] for c in ph])
        phrases.append((i, j, ph[0][0].start, ph[-1][0].end, sp_flag))
        i = j

    notes: list[Note] = []
    timbres: list[NoteTimbre] = []
    speech: list[tuple[float, float]] = []
    hi_m = int(MIDI_HI)
    for pa, pb, pstart, pend, is_talk in phrases:
        if is_talk:
            speech.append((pstart, pend))
            for note, _feat, tb, _ca, _cb in cands[pa:pb]:
                note.speech = True
                notes.append(note)
                timbres.append(tb)
            continue
        for note, _feat, tb, ca, cb in cands[pa:pb]:
            up = sum(1 for t in range(ca, cb) if _upper_octave_frame(pitch[t], all_peaks[t], tuning))
            if cb - ca >= frames_for(150) and up >= 0.6 * (cb - ca) and note.midi + 12 <= hi_m:
                note.midi += 12
                note.base += 12
                tb.midi += 12.0
            notes.append(note)
            timbres.append(tb)

    octave_continuity(notes)
    for n, tb in zip(notes, timbres):
        tb.midi = float(n.midi)

    report_fraction(0.86)
    stereo_pans = _compute_note_stereo_pans(notes, stereo_pcm)
    classify_solo_instruments_with_context(notes, timbres, tag, stereo_pans)
    report_fraction(0.88)
    _recover_treble_voice(notes, all_peaks, louds, fluxes, tuning, table, rate, loud_ref, fm, fsd, tag, cancel)
    report_fraction(0.91)
    recover_keys_accompaniment(notes, all_peaks, louds, fluxes, tuning, table, rate, loud_ref, fm, fsd, cancel)
    report_fraction(0.94)
    _recover_second_guitar(notes, all_peaks, louds, fluxes, tuning, table, rate, loud_ref, fm, fsd, capture, cancel)
    report_fraction(0.97)
    _recover_third_guitar(notes, all_peaks, louds, fluxes, tuning, table, rate, loud_ref, fm, fsd, capture, cancel)
    # The recovery passes stop early on a cancel; never return their partial
    # result as if it were complete (agy M6).
    check_cancel(cancel)

    return Transcription(notes=notes, speech=speech, duration=duration, capture=capture)


def melody(
    x: Sequence[float],
    rate: int,
    beats: Sequence[float],
    cancel: threading.Event | None,
) -> Melody:
    return melody_in_key(x, rate, beats, None, cancel)


def melody_in_key(
    x: Sequence[float],
    rate: int,
    beats: Sequence[float],
    key: ScaleKey | None,
    cancel: threading.Event | None,
) -> Melody:
    return melody_in_key_with_capture(x, rate, beats, key, None, None, CaptureLevel.MAX, cancel)


def melody_in_key_with_capture(
    x: Sequence[float],
    rate: int,
    beats: Sequence[float],
    key: ScaleKey | None,
    tag: TagTrack | None,
    stereo_pcm: tuple[Sequence[float], int, int] | None,
    capture: CaptureLevel,
    cancel: threading.Event | None,
    beats_per_bar: int = 4,
) -> Melody:
    t = transcribe_with_capture(x, rate, tag, stereo_pcm, capture, cancel)
    return t.with_sections(beats, key, beats_per_bar)
