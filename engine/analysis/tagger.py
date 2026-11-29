"""Hand-made acoustic timbre instrument tagger replacing the EfficientAT ONNX model.

Port of Maprisma Chords `engine/src/analysis/tagger.rs` interface and presence gates.

Because this pure-Python plugin runs on the standard library without ONNX Runtime,
`tag_audio()` replaces EfficientAT `mn10_as` inference with a lightweight acoustic
timbre classifier computed over 10-second sliding windows (5-second hop):
- spectral centroid and band-wise energy ratios
- spectral flatness (broadband, mid-band, high-band)
- onset flux burstiness and sub-bass / hi-hat transient ratios (drums/percussion)
- low-register tonal foundation (bass)
- harmonic partial profile (`h1_share`, `h2_h3_share`, `upper_ratio`) and envelope
  attack/decay shape (Guitar, Violin, Saxophone, Trumpet, Flute, Keys, Singing)

This is an acoustic approximation of the neural AudioSet tagger; it produces the
exact same `TagTrack` / `TagWindow` / `InstProbs` / `InstStat` structure and
implements the exact same presence gates (`allows_solo`, `allows_drum_kit`,
`allows_drums`, `allows_bass`, `allows_bass_with_dsp`) and `probs_at(t)`
interpolation as `tagger.rs`.

Which tagger runs: `tag_audio()` uses the original EfficientAT model through
`tagger_neural.py` when ``numpy`` + ``onnxruntime`` import and the bundled
model is there (`tagger_kind()` == ``"neural"``), else this hand-made
classifier (``"approximate"``). The hand-made result is marked
``neural=False``: melody/band then use it only to *veto* an instrument their
own DSP gates found, never to relax those gates (agy H8).
"""

from __future__ import annotations

import math
import os
import sys
import threading
from dataclasses import dataclass
from typing import Sequence

from .spectrum import Cancelled, Peak, check_cancel, pick_peaks, stft_for_each

TAGGER_RATE: int = 32_000
_WIN_SECONDS: float = 10.0
_HOP_SECONDS: float = 5.0
_STFT_N: int = 1024
_STFT_HOP: int = 1024  # ~21.5 frames/s at 22050 Hz (~1.6 s on a 4-min song)

_HARM_ST: tuple[float, ...] = (0.0, 12.0, 19.02, 24.0, 27.86, 31.02)


@dataclass(slots=True)
class InstProbs:
    """Per-window probability vector across musical instrument groups."""

    guitar: float = 0.0
    violin: float = 0.0
    flute: float = 0.0
    keys: float = 0.0
    saxophone: float = 0.0
    trumpet: float = 0.0
    bass: float = 0.0
    drums: float = 0.0
    percussion: float = 0.0
    singing: float = 0.0

    def solo_array(self) -> list[float]:
        """Solo-class probabilities `[Guitar, Violin, Saxophone, Trumpet, Flute, Keys]`."""
        return [self.guitar, self.violin, self.saxophone, self.trumpet, self.flute, self.keys]


@dataclass(slots=True)
class TagWindow:
    start: float
    end: float
    probs: InstProbs


@dataclass(slots=True)
class InstStat:
    max: float = 0.0
    p95: float = 0.0
    p85: float = 0.0
    mean: float = 0.0


@dataclass(slots=True)
class TagTrack:
    """Complete instrument tagging result for a track."""

    windows: list[TagWindow]
    guitar: InstStat
    violin: InstStat
    flute: InstStat
    keys: InstStat
    saxophone: InstStat
    trumpet: InstStat
    bass: InstStat
    drums: InstStat
    percussion: InstStat
    #: True for the EfficientAT model (trusted like tagger.rs); False for the
    #: hand-made classifier, which may only veto (agy H8).
    neural: bool = True

    def probs_at(self, t: float) -> InstProbs:
        """Smooth probability estimate at timestamp `t` (seconds)."""
        if not self.windows:
            return InstProbs()
        sg = sv = sf = sk = ss = st = sb = sd = sp = ssg = 0.0
        w_sum = 0.0
        for w in self.windows:
            if w.start <= t <= w.end:
                center = 0.5 * (w.start + w.end)
                half = max(0.5 * (w.end - w.start), 0.5)
                dist = min(abs(t - center) / half, 1.0)
                wt = 1.0 - 0.5 * dist
                p = w.probs
                sg += p.guitar * wt
                sv += p.violin * wt
                sf += p.flute * wt
                sk += p.keys * wt
                ss += p.saxophone * wt
                st += p.trumpet * wt
                sb += p.bass * wt
                sd += p.drums * wt
                sp += p.percussion * wt
                ssg += p.singing * wt
                w_sum += wt
        if w_sum <= 0.0:
            if t < self.windows[0].start:
                return self.windows[0].probs
            return self.windows[-1].probs
        inv = 1.0 / w_sum
        return InstProbs(
            guitar=sg * inv,
            violin=sv * inv,
            flute=sf * inv,
            keys=sk * inv,
            saxophone=ss * inv,
            trumpet=st * inv,
            bass=sb * inv,
            drums=sd * inv,
            percussion=sp * inv,
            singing=ssg * inv,
        )

    def allows_solo(self, class_idx: int) -> bool:
        """Whether solo class `[Guitar, Violin, Saxophone, Trumpet, Flute, Keys]` is present."""
        guitar_ok = self.guitar.p95 >= 0.14 and self.guitar.max >= 0.22
        violin_ok = self.violin.p95 >= 0.16 and self.violin.max >= 0.25
        sax_ok = self.saxophone.p95 >= 0.16 and self.saxophone.max >= 0.25
        trumpet_ok = self.trumpet.p95 >= 0.16 and self.trumpet.max >= 0.25
        flute_ok = self.flute.p95 >= 0.16 and self.flute.max >= 0.25
        keys_ok = (self.keys.p95 >= 0.16 and self.keys.max >= 0.24) or (
            not guitar_ok
            and self.keys.max >= 0.04
            and (sax_ok or trumpet_ok or flute_ok or self.allows_bass() or self.allows_drums())
        )
        any_ok = guitar_ok or violin_ok or sax_ok or trumpet_ok or flute_ok or keys_ok
        if class_idx == 0:
            return guitar_ok or not any_ok
        if class_idx == 1:
            return violin_ok
        if class_idx == 2:
            return sax_ok
        if class_idx == 3:
            return trumpet_ok
        if class_idx == 4:
            return flute_ok
        if class_idx == 5:
            return keys_ok
        return False

    def allows_drum_kit(self) -> bool:
        return self.drums.p95 >= 0.16 or (self.drums.max >= 0.35 and self.drums.p85 >= 0.10)

    def allows_drums(self) -> bool:
        return self.allows_drum_kit() or (self.percussion.p95 >= 0.25 and self.percussion.max >= 0.38)

    def allows_bass(self) -> bool:
        return self.allows_bass_with_dsp(False)

    def allows_bass_with_dsp(self, dsp_bass_standalone: bool) -> bool:
        return (
            self.bass.p95 >= 0.16
            or (self.bass.max >= 0.35 and self.bass.p85 >= 0.07)
            or (self.allows_drum_kit() and self.bass.max >= 0.15 and self.bass.p95 >= 0.05)
            or (dsp_bass_standalone and self.bass.max >= 0.30 and self.bass.p95 >= 0.05)
        )


def _clamp01(x: float) -> float:
    if x != x or x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    return x


def stat_of(vals: Sequence[float]) -> InstStat:
    if not vals:
        return InstStat()
    s = sorted(vals)
    n = len(s)

    def _pct(q: float) -> float:
        idx = int(math.floor((n - 1) * q + 0.5))
        if idx < 0:
            idx = 0
        elif idx >= n:
            idx = n - 1
        return s[idx]

    return InstStat(
        max=s[-1],
        p95=_pct(0.95),
        p85=_pct(0.85),
        mean=sum(vals) / n,
    )


def _band_rms(mag: Sequence[float], lo: int, hi: int) -> float:
    hi = min(hi, len(mag) - 1)
    if lo > hi:
        return 0.0
    s = 0.0
    for k in range(lo, hi + 1):
        v = mag[k]
        s += v * v
    return math.sqrt(s / (hi - lo + 1))


def _band_flatness(mag: Sequence[float], lo: int, hi: int) -> float:
    hi = min(hi, len(mag) - 1)
    if lo > hi:
        return 0.0
    n = hi - lo + 1
    log = math.log
    log_sum = 0.0
    arith = 0.0
    for k in range(lo, hi + 1):
        v = mag[k]
        a = v if v > 0.0 else 0.0
        log_sum += log(a + 1e-9)
        arith += a
    mean = arith / n
    if mean <= 1e-7:
        return 0.0
    return _clamp01(math.exp(log_sum / n) / mean)


def _peak_amp(peaks: Sequence[Peak], midi: float) -> float:
    log2 = math.log2
    inv_440 = 1.0 / 440.0
    best = 0.0
    for p in peaks:
        pm = 69.0 + 12.0 * log2(p.freq * inv_440)
        if abs(pm - midi) < 0.45 and p.amp > best:
            best = p.amp
    return best


def _pct(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    idx = int(math.floor((n - 1) * q + 0.5))
    return sorted_vals[0 if idx < 0 else (n - 1 if idx >= n else idx)]


def _score_window(
    feats: list[tuple[float, float, float, float, float, float, float, float, float, float, float, float, float]],
) -> InstProbs:
    """Compute acoustic timbre probabilities for one 10-second window.

    Each frame tuple contains:
      (rms, sub_rms [40..80Hz], bass_rms [40..130Hz], mid_rms [165..1500Hz],
       hi_rms [5000..10500Hz], centroid, flat_mid, flat_hi,
       flux, sub_flux, h1_share, h23_share, upper_ratio)
    """
    if not feats:
        return InstProbs()

    peak_rms = max(f[0] for f in feats)
    if peak_rms <= 1e-6:
        return InstProbs()
    active = [f for f in feats if f[0] >= 0.10 * peak_rms]
    if len(active) < 3:
        return InstProbs()

    n = float(len(active))
    mid_sorted = sorted(f[3] for f in active)
    mid_p75 = max(_pct(mid_sorted, 0.75), 1e-6)
    mid_p90 = max(_pct(mid_sorted, 0.90), 1e-6)

    sub_sorted = sorted(f[1] for f in active)
    sub_p75 = _pct(sub_sorted, 0.75)
    sub_p90 = _pct(sub_sorted, 0.90)

    bass_sorted = sorted(f[2] for f in active)
    bass_p75 = _pct(bass_sorted, 0.75)

    hi_sorted = sorted(f[4] for f in active)
    hi_p90 = _pct(hi_sorted, 0.90)

    sub_ratio_p75 = sub_p75 / mid_p75
    sub_ratio_p90 = sub_p90 / mid_p90
    bass_ratio_p75 = bass_p75 / mid_p75
    hi_ratio_p90 = hi_p90 / mid_p90

    centroid = sum(f[5] for f in active) / n
    flat_mid_sorted = sorted(f[6] for f in active)
    flat_mid = sum(flat_mid_sorted) / n
    flat_mid_p90 = _pct(flat_mid_sorted, 0.90)
    flat_hi_sorted = sorted(f[7] for f in active)
    flat_hi_p90 = _pct(flat_hi_sorted, 0.90)

    fluxes = sorted(f[8] for f in active)
    flux_mean = sum(fluxes) / n
    flux_p90 = _pct(fluxes, 0.90)
    flux_burst = flux_p90 / (flux_mean + 1e-6)

    sub_fluxes = sorted(f[9] for f in active)
    sub_flux_mean = sum(sub_fluxes) / n
    sub_flux_p90 = _pct(sub_fluxes, 0.90)
    sub_burst = sub_flux_p90 / (sub_flux_mean + 1e-6)

    # Harmonic frames (any frame with detected fundamental/partials, including pure sine/flute)
    harm_frames = [f for f in active if (f[10] + f[11] + f[12]) > 0.0]
    if harm_frames:
        hn = float(len(harm_frames))
        h1_share = sum(f[10] for f in harm_frames) / hn
        h23_share = sum(f[11] for f in harm_frames) / hn
        upper_ratio = sum(f[12] for f in harm_frames) / hn
    else:
        h1_share = 0.35
        h23_share = 0.35
        upper_ratio = 0.35

    # Temporal envelope dynamics (RMS CV & positive-drop ratio for plucked vs sustained)
    rms_vals = [f[0] for f in active]
    rms_mean = sum(rms_vals) / n
    rms_std = math.sqrt(sum((r - rms_mean) ** 2 for r in rms_vals) / n)
    rms_cv = rms_std / (rms_mean + 1e-6)
    decays = sum(1 for i in range(1, len(rms_vals)) if rms_vals[i] < 0.90 * rms_vals[i - 1])
    decay_rate = decays / max(1, len(rms_vals) - 1)

    # 1. Drums & percussion: transient bursts on 90th percentile (kick + snare + hi-hat)
    kick_cue = _clamp01((sub_ratio_p90 - 0.16) / 0.35) * _clamp01((sub_burst - 1.5) / 1.8)
    hat_cue = _clamp01((hi_ratio_p90 - 0.08) / 0.25) * _clamp01((flat_hi_p90 - 0.45) / 0.35)
    snare_cue = _clamp01((flat_mid_p90 - 0.28) / 0.35) * _clamp01((flux_burst - 1.6) / 2.0)
    active_cues = sum(1 for c in (kick_cue, hat_cue, snare_cue) if c >= 0.25)
    drums_raw = 0.45 * kick_cue + 0.40 * hat_cue + 0.35 * snare_cue
    # Require either kit diversity (>=2 cues) or a very strong single drum cue to block guitar pick noise
    if active_cues < 2:
        drums_raw *= 0.45
    drums = _clamp01(drums_raw)
    percussion = _clamp01(
        0.55 * snare_cue
        + 0.35 * _clamp01((flux_burst - 2.0) / 2.5) * _clamp01((flat_mid_p90 - 0.22) / 0.35)
    )

    # 2. Bass: strong sub-guitar (40..80 Hz) tonal foundation below guitar's low E2 (82.4 Hz)
    bass_sub = _clamp01((sub_ratio_p75 - 0.14) / 0.32)
    bass_low = _clamp01((bass_ratio_p75 - 0.28) / 0.45) * (1.0 - 0.45 * _clamp01((flat_mid - 0.35) / 0.4))
    bass = _clamp01(0.75 * bass_sub + 0.35 * bass_low * (1.0 if sub_ratio_p75 >= 0.08 else 0.25))

    # 3. Guitar: plucked decay/modulation, mid centroid (400..2600 Hz), moderate harmonics
    c_gtr = 1.0 - _clamp01(abs(centroid - 1150.0) / 1400.0)
    pluck_cue = _clamp01((decay_rate - 0.12) / 0.35) + 0.4 * _clamp01((rms_cv - 0.18) / 0.40)
    harm_gtr = 1.0 - _clamp01((h1_share - 0.65) / 0.25)
    guitar = _clamp01(0.42 * c_gtr + 0.36 * _clamp01(pluck_cue) + 0.22 * harm_gtr)
    if flat_mid > 0.55:
        guitar *= 0.3

    # 4. Violin: sustained bright upper harmonics, higher centroid (1100..3500 Hz), low pluck decay
    sustain_cue = 1.0 - _clamp01((decay_rate - 0.22) / 0.30)
    c_vln = _clamp01((centroid - 900.0) / 1600.0)
    vln_harm = _clamp01((upper_ratio - 0.28) / 0.55) * (1.0 - _clamp01((h1_share - 0.55) / 0.25))
    violin = _clamp01(0.42 * vln_harm + 0.33 * sustain_cue + 0.25 * c_vln)
    if decay_rate > 0.40:
        violin *= 0.35

    # 5. Flute: pure fundamental (high h1_share, very low upper_ratio), sustained
    flt_harm = _clamp01((h1_share - 0.55) / 0.30) * (1.0 - _clamp01((upper_ratio - 0.18) / 0.25))
    flute = _clamp01(0.75 * flt_harm + 0.25 * sustain_cue)
    if upper_ratio > 0.35 or decay_rate > 0.30:
        flute *= 0.20

    # 6. Trumpet: very bright upper harmonics + low h1_share + sustained
    trp_harm = _clamp01((upper_ratio - 0.62) / 0.55) * _clamp01((0.42 - h1_share) / 0.25)
    trumpet = _clamp01(0.70 * trp_harm + 0.30 * sustain_cue)

    # 7. Saxophone: warm h2+h3 reed profile + mid centroid + sustained
    sax_harm = (
        _clamp01((h23_share - 0.38) / 0.25)
        * (1.0 - _clamp01(abs(upper_ratio - 0.45) / 0.40))
        * (1.0 - _clamp01(abs(centroid - 1050.0) / 1100.0))
    )
    saxophone = _clamp01(0.70 * sax_harm + 0.30 * sustain_cue)

    # 8. Keys: clean harmonic chords/notes with low flatness, moderate centroid, balanced decay
    keys_clean = (1.0 - _clamp01((flat_mid - 0.20) / 0.30)) * (1.0 - _clamp01(abs(centroid - 1000.0) / 1300.0))
    keys_harm = _clamp01((h1_share + h23_share - 0.55) / 0.35)
    keys = _clamp01(0.50 * keys_clean + 0.30 * keys_harm + 0.20 * (1.0 - abs(decay_rate - 0.20) * 2.0))
    if decay_rate > 0.42:
        keys *= 0.45

    # 9. Singing: mid-band formant centroid (600..2200 Hz) + syllabic modulation
    singing = _clamp01(
        0.5
        * (1.0 - _clamp01(abs(centroid - 1200.0) / 1200.0))
        * _clamp01((rms_cv - 0.25) / 0.45)
        * (1.0 - _clamp01((flat_mid - 0.35) / 0.35))
    )

    return InstProbs(
        guitar=guitar,
        violin=violin,
        flute=flute,
        keys=keys,
        saxophone=saxophone,
        trumpet=trumpet,
        bass=bass,
        drums=drums,
        percussion=percussion,
        singing=singing,
    )


_KIND: str | None = None


def tagger_kind() -> str:
    """``"neural"`` when the EfficientAT model can run here (``numpy`` and
    ``onnxruntime`` import and the bundled model file exists), else
    ``"approximate"``. Imports lazily, once; later failures of the model
    switch it to ``"approximate"``. ``CHORDS_TAGGER=approximate`` in the
    environment forces the hand-made classifier (tests, comparisons)."""
    global _KIND
    if _KIND is None and os.environ.get("CHORDS_TAGGER") == "approximate":
        _KIND = "approximate"  # debug/test switch: never load the model
    if _KIND is None:
        try:
            from . import tagger_neural
        except Exception:  # noqa: BLE001 - ImportError, or a broken native library
            _KIND = "approximate"
        else:
            _KIND = "neural" if tagger_neural.model_available() else "approximate"
    return _KIND


def tag_audio(
    mono: Sequence[float],
    rate: int,
    cancel: threading.Event | None,
) -> TagTrack | None:
    """Tag mono audio across sliding 10-second windows (5-second hop): the
    neural EfficientAT model when available, else the hand-made classifier.

    Returns `None` if audio is shorter than 1 second; a cancel raises
    :class:`Cancelled`.
    """
    global _KIND
    check_cancel(cancel)
    if len(mono) < rate:
        return None
    if tagger_kind() == "neural":
        from . import tagger_neural

        try:
            tag = tagger_neural.tag_audio(mono, rate, cancel)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001 - never lose the analysis over the tagger
            print(f"chords engine: neural tagger failed: {e}", file=sys.stderr)
            tag = None
        if tag is not None:
            return tag
        if tagger_neural.session_failed():
            _KIND = "approximate"
    return tag_audio_approximate(mono, rate, cancel)


def tag_audio_approximate(
    mono: Sequence[float],
    rate: int,
    cancel: threading.Event | None,
) -> TagTrack | None:
    """Tag mono audio across sliding 10-second windows (5-second hop) using the
    hand-made acoustic timbre classifier (no ONNX runtime required).

    Returns `None` if audio is shorter than 1 second; a cancel raises.
    """
    check_cancel(cancel)  # a cancel raises, never a silent None (agy M6)
    if len(mono) < rate:
        return None

    duration = len(mono) / rate
    hop = max(512, int(round(_STFT_HOP * (rate / 22050.0))))
    bin_hz = rate / _STFT_N
    max_bin = _STFT_N // 2

    def _b(hz: float) -> int:
        k = int(round(hz / bin_hz))
        return 1 if k < 1 else (max_bin if k > max_bin else k)

    k_40 = _b(40.0)
    k_80 = _b(80.0)
    k_130 = _b(130.0)
    k_165 = _b(165.0)
    k_200 = _b(200.0)
    k_1500 = _b(1500.0)
    k_4000 = _b(4000.0)
    k_5000 = _b(5000.0)
    k_8000 = _b(min(8000.0, rate * 0.45))
    k_10500 = _b(min(10500.0, rate * 0.48))

    freqs = [k * bin_hz for k in range(max_bin + 1)]
    log = math.log
    log2 = math.log2
    inv_440 = 1.0 / 440.0

    frame_times: list[float] = []
    frame_feats: list[tuple[float, float, float, float, float, float, float, float, float, float, float, float, float]] = []
    prev_log_mag: list[float] = []

    def _per_frame(t_idx: int, mag: list[float]) -> None:
        nonlocal prev_log_mag
        t_s = (t_idx * hop + _STFT_N // 2) / rate
        rms = _band_rms(mag, 1, max_bin)
        sub_rms = _band_rms(mag, k_40, k_80)
        bass_rms = _band_rms(mag, k_40, k_130)
        mid_rms = _band_rms(mag, k_165, k_1500)
        hi_rms = _band_rms(mag, k_5000, k_10500)

        # Spectral centroid over 60..8000 Hz
        num = 0.0
        den = 0.0
        for k in range(k_40, k_8000 + 1):
            m = mag[k]
            if m > 0.0:
                num += freqs[k] * m
                den += m
        centroid = num / den if den > 1e-9 else 0.0

        flat_mid = _band_flatness(mag, k_200, k_4000)
        flat_hi = _band_flatness(mag, k_5000, k_10500)

        cur_log = [log(1.0 + 50.0 * (m if m > 0.0 else 0.0)) for m in mag[: k_8000 + 1]]
        if not prev_log_mag:
            flux = 0.0
            sub_flux = 0.0
        else:
            f_all = 0.0
            f_sub = 0.0
            for k, (c, p) in enumerate(zip(cur_log, prev_log_mag)):
                d = c - p
                if d > 0.0:
                    f_all += d
                    if k_40 <= k <= k_130:
                        f_sub += d
            flux = f_all / max(1, len(cur_log))
            sub_flux = f_sub / max(1, k_130 - k_40 + 1)
        prev_log_mag = cur_log

        # Harmonic profile from strongest spectral peaks
        h1_share = 0.0
        h23_share = 0.0
        upper_ratio = 0.0
        if rms > 1e-5:
            peaks = pick_peaks(mag, float(rate), _STFT_N, 80.0, min(4800.0, rate * 0.45))
            if peaks:
                # Pick strongest peak below 1600 Hz as candidate fundamental
                cand = [p for p in peaks if 80.0 <= p.freq <= 1600.0]
                if cand:
                    best_p = max(cand, key=lambda p: p.amp)
                    midi = 69.0 + 12.0 * log2(best_p.freq * inv_440)
                    h = [_peak_amp(peaks, midi + st) for st in _HARM_ST]
                    low = h[0] + h[1]
                    hi = h[2] + h[3] + h[4] + h[5]
                    tot = low + hi
                    if tot > 1e-6:
                        h1_share = h[0] / tot
                        h23_share = (h[1] + h[2]) / tot
                        upper_ratio = min(hi / max(low, 1e-6), 8.0)

        frame_times.append(t_s)
        frame_feats.append(
            (
                rms,
                sub_rms,
                bass_rms,
                mid_rms,
                hi_rms,
                centroid,
                flat_mid,
                flat_hi,
                flux,
                sub_flux,
                h1_share,
                h23_share,
                upper_ratio,
            )
        )

    stft_for_each(mono, _STFT_N, hop, cancel, _per_frame)
    check_cancel(cancel)

    # Build sliding 10-second windows with 5-second hop (matching tagger.rs)
    if duration <= _WIN_SECONDS:
        n_win = 1
    else:
        n_win = int((duration - _WIN_SECONDS) // _HOP_SECONDS) + 1

    windows: list[TagWindow] = []
    fi_start = 0
    n_frames = len(frame_times)
    for wi in range(n_win):
        check_cancel(cancel)
        w_start = wi * _HOP_SECONDS
        w_end = min(w_start + _WIN_SECONDS, duration)
        while fi_start < n_frames and frame_times[fi_start] < w_start:
            fi_start += 1
        fi_end = fi_start
        while fi_end < n_frames and frame_times[fi_end] <= w_end:
            fi_end += 1
        probs = _score_window(frame_feats[fi_start:fi_end])
        windows.append(TagWindow(start=w_start, end=w_end, probs=probs))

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
        neural=False,
    )
