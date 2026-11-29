"""Per-instrument mutes for playback (port of ``mixer.rs``, DSP mode).

The Rust engine renders a muted copy of the whole track with an STFT
overlap-add (HPSS for drums, harmonic notches for notes, a DUET pan mask for
two guitars). Pure Python cannot render that in time, so this port does the
same masking *live* in the playback pipeline: a :class:`MixPlan` tells the
player's ``equalizer-nbands`` which bands to cut for the audio that is about
to play (looked up per buffer by its stream time), and ``audiopanorama``
turns down one side for a muted, panned guitarist:

- ``bass``: low shelf −24 dB below ~180 Hz + notches on the bass notes' first three harmonics;
- ``drums``: around every detected hit (−35…+45 ms) cuts at the kick, snare body, snare
  crack and a −9 dB high shelf for the hats;
- melodic channels (``guitar``, ``guitar1``…, ``violin``, ``flute``, ``keys``,
  ``saxophone``, ``trumpet``, ``lead``): −18 dB notches on harmonics 1–7 of every note of
  that instrument while it sounds (``guitar`` also mutes ``guitar1``–``guitar3``);
- ``guitar1`` xor ``guitar2`` on a stereo track whose two guitars sit ≥ 0.16 apart in pan:
  the muted guitarist's side is turned down (−18 dB).

Cached neural stems (``<song>/stems/*.wav``) are reported by ``stems_status``
like the Rust engine, but not mixed: the mode is always ``dsp``.
"""

from __future__ import annotations

import json
import math
import os
from array import array

from . import fsutil

KNOWN_CHANNELS = (
    "guitar", "guitar1", "guitar2", "guitar3", "violin", "flute", "keys", "saxophone",
    "trumpet", "bass", "drums", "lead",
)
STEM_NAMES = ("drums", "bass", "guitar", "piano", "vocals", "other")
_BUCKET = 20.0  # buckets per second for the active-note index
_MAX_PEAKS = 30
_MAX_ANALYSIS_BYTES = 64 * 1024 * 1024


def stems_dir_for(audio_path: str) -> str:
    return os.path.join(os.path.dirname(audio_path), "stems")


def available_stems(audio_path: str | None) -> list[str]:
    if not audio_path:
        return []
    d = stems_dir_for(audio_path)
    return [n for n in STEM_NAMES if os.path.isfile(os.path.join(d, f"{n}.wav"))]


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


class MixData:
    def __init__(self, notes, bass_notes, drum_times):
        self.notes = notes            # (start, end, midi, instrument)
        self.bass_notes = bass_notes  # (start, end, midi)
        self.drum_times = drum_times

    @classmethod
    def from_analysis_json(cls, v) -> "MixData":
        notes, bass, drums = [], [], []
        if isinstance(v, dict):
            mel = v.get("melody") if isinstance(v.get("melody"), dict) else {}
            for item in mel.get("notes") or []:
                if not isinstance(item, dict):
                    continue
                s, e, m = _num(item.get("start")), _num(item.get("end")), item.get("midi")
                if s is None or e is None or not isinstance(m, int) or isinstance(m, bool):
                    continue
                inst = item.get("instrument")
                inst = inst.lower() if isinstance(inst, str) else "guitar"
                notes.append((s, e, m, inst))
            band = v.get("band") if isinstance(v.get("band"), dict) else {}
            for item in band.get("bass") or []:
                if not isinstance(item, dict):
                    continue
                s, e, m = _num(item.get("start")), _num(item.get("end")), item.get("midi")
                if s is None or e is None or not isinstance(m, int) or isinstance(m, bool):
                    continue
                bass.append((s, e, m))
            for item in band.get("drums") or []:
                if isinstance(item, dict) and _num(item.get("time")) is not None:
                    drums.append(_num(item.get("time")))
        drums.sort()
        return cls(notes, bass, drums)


def load_analysis_for(audio_path: str):
    """The sibling ``analysis.json`` of a library song (bounded, no symlinks)."""
    raw = fsutil.read_bounded(os.path.join(os.path.dirname(audio_path), "analysis.json"), _MAX_ANALYSIS_BYTES)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def learn_instrument_pans(stereo: array | None, rate: int, data: MixData) -> dict:
    """Mean stereo pan (−1 left … +1 right) of each instrument that has notes."""
    out: dict = {}
    if stereo is None or rate <= 0:
        return out
    total = len(stereo) // 2
    sums: dict = {}
    for s, e, _m, inst in data.notes:
        a = min(int(s * rate), total)
        b = min(int(e * rate), total)
        if b <= a:
            continue
        left = stereo[2 * a:2 * b:8]
        right = stereo[2 * a + 1:2 * b:8]
        el = sum(x * x for x in left)
        er = sum(x * x for x in right)
        tot = el + er
        if tot > 1e-12:
            pan = (er - el) / tot
            dur = max(e - s, 0.05)
            acc = sums.setdefault(inst, [0.0, 0.0])
            acc[0] += pan * dur
            acc[1] += dur
    for k, (sp, sw) in sums.items():
        if sw > 0.2:
            out[k] = sp / sw
    return out


def _f0(midi: int) -> float:
    return 440.0 * 2.0 ** ((midi - 69) / 12.0)


class MixPlan:
    """What to cut, as a function of the stream time (seconds)."""

    def __init__(self, muted, sample_rate, data: MixData, pans: dict, stereo: bool):
        self.muted = list(muted)
        m = set(muted)
        self.sample_rate = sample_rate
        self.nyq = 0.45 * sample_rate
        self.low_shelf = -24.0 if "bass" in m else 0.0
        self.mute_drums = "drums" in m
        self.drum_times = data.drum_times if self.mute_drums else []
        melodic = {x for x in m if x not in ("drums", "bass")}
        self.pan = 0.0
        g1, g2 = "guitar1" in m, "guitar2" in m
        if stereo and (g1 ^ g2):
            p1, p2 = pans.get("guitar1"), pans.get("guitar2")
            if p1 is not None and p2 is not None and abs(p1 - p2) >= 0.16:
                target, keep = (p1, p2) if g1 else (p2, p1)
                # audiopanorama (simple): +p turns the left side down, −p the right side.
                self.pan = 0.875 if target < keep else -0.875
        events = []  # (start, end, midi, harmonics)
        for s, e, midi, inst in data.notes:
            hit = inst in melodic or ("guitar" in m and inst in ("guitar1", "guitar2", "guitar3"))
            if hit:
                events.append((max(0.0, s - 0.015), e + 0.025, midi, 7))
        if "bass" in m:
            for s, e, midi in data.bass_notes:
                events.append((max(0.0, s - 0.015), e + 0.025, midi, 3))
        self.buckets: dict[int, list] = {}
        for ev in events:
            for b in range(int(ev[0] * _BUCKET), int(ev[1] * _BUCKET) + 1):
                self.buckets.setdefault(b, []).append(ev)
        self.time_varying = bool(self.buckets) or bool(self.drum_times)

    def _near_drum(self, t: float) -> bool:
        import bisect
        dt = self.drum_times
        if not dt:
            return False
        i = bisect.bisect_left(dt, t - 0.045)
        return i < len(dt) and dt[i] <= t + 0.035

    def bands_at(self, t: float):
        """(low shelf dB, high shelf dB, ((freq, bandwidth, gain dB), …)) for stream time ``t``."""
        peaks = []
        high = 0.0
        if self.mute_drums and self._near_drum(t):
            peaks += [(70.0, 90.0, -20.0), (220.0, 160.0, -15.0), (3500.0, 2500.0, -10.0)]
            high = -9.0
        active = []
        for ev in self.buckets.get(int(t * _BUCKET), ()):
            if ev[0] <= t <= ev[1]:
                active.append(ev)
        # Low harmonics first, so the fundamentals of every note get a band.
        for h in range(1, 8):
            for _s, _e, midi, nh in active:
                if h > nh:
                    continue
                f = _f0(midi) * h
                if f > self.nyq:
                    continue
                peaks.append((round(f, 1), round(max(0.065 * f, 12.0), 1), -18.0))
                if len(peaks) >= _MAX_PEAKS:
                    break
            if len(peaks) >= _MAX_PEAKS:
                break
        return (self.low_shelf, high, tuple(peaks))


def normalise_muted(raw) -> list[str]:
    """Known channel names, lower case, without duplicates, in request order."""
    out: list[str] = []
    for s in raw:
        norm = s.strip().lower()
        if norm in KNOWN_CHANNELS and norm not in out:
            out.append(norm)
    return out


def build_plan(muted: list[str], sample_rate: int, analysis, audio_path: str,
               stereo: array | None, stereo_rate: int, cancel=None) -> MixPlan | None:
    """The plan for ``muted`` (``None`` = play the track as it is)."""
    if not muted:
        return None
    if analysis is None:
        analysis = load_analysis_for(audio_path)
    data = MixData.from_analysis_json(analysis) if analysis is not None else MixData([], [], [])
    if cancel is not None and cancel.is_set():
        return None
    pans = {}
    if stereo is not None and ("guitar1" in muted) != ("guitar2" in muted):
        pans = learn_instrument_pans(stereo, stereo_rate, data)
    return MixPlan(muted, sample_rate, data, pans, stereo is not None)
