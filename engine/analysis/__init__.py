"""Chord, beat, key, melody, band, and instrument analysis of a mono 22050 Hz signal.

Port of Maprisma Chords `engine/src/analysis/mod.rs`.

Public API (per `docs/contract.md`):
- `Cancelled`
- `analyse(x, rate, *, stereo=None, cancel=None, progress=None, capture_level="max") -> dict`
- `analyse_melody(x, rate, *, beats=None, key=None, stereo=None, cancel=None, progress=None, capture_level="max", beats_per_bar=4) -> dict`
- `analyse_band(x, rate, *, beats=None, chords=None, sections=None, melody=None, tuning_cents=None, cancel=None, progress=None) -> dict`
"""

from __future__ import annotations

import math
import threading
from array import array
from typing import Any, Callable, Sequence

from . import band, beats, chords, melody, meter, spectrum, tagger, tagger_mel
from .fft import sanitize_samples
from .melody import CaptureLevel, ScaleKey
from .spectrum import Cancelled, ProgressTracker, check_cancel

__all__ = [
    "Cancelled",
    "CaptureLevel",
    "ScaleKey",
    "analyse",
    "analyse_melody",
    "analyse_band",
    "band",
    "beats",
    "chords",
    "melody",
    "meter",
    "spectrum",
    "tagger",
    "tagger_mel",
]

ProgressFn = Callable[[str, float], None]


def _round_half_away(x: float) -> float:
    if not math.isfinite(x):  # floor() raises on NaN/Inf (Rust's round() does not)
        return 0.0
    return math.floor(x + 0.5) if x >= 0.0 else -math.floor(-x + 0.5)


def _r3(x: float) -> float:
    v = _round_half_away(x * 1000.0) / 1000.0
    return 0.0 if v == 0.0 else v


def _r1(x: float) -> float:
    v = _round_half_away(x * 10.0) / 10.0
    return 0.0 if v == 0.0 else v


def _check_input(
    x: array | Sequence[float],
    rate: int,
    stereo: tuple[Sequence[float], int, int] | None,
) -> tuple[array, tuple[array, int, int] | None]:
    """Validate and clean the inputs once at the entry (agy H6/H7/L6).

    - ``rate`` must be a positive whole number of Hz (``ValueError`` else);
    - ``x``: every NaN/±Inf becomes 0.0 (no copy for a clean ``array('f')``);
    - ``stereo``: dropped unless it is ``(samples, 2, rate > 0)``; cleaned too."""
    if isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0:
        raise ValueError(f"invalid sample rate: {rate!r}")
    clean = sanitize_samples(x)
    st = None
    if stereo is not None:
        try:
            pcm, ch, sr = stereo
        except (TypeError, ValueError):
            pcm, ch, sr = None, 0, 0
        if (
            pcm is not None
            and ch == 2
            and isinstance(sr, int)
            and not isinstance(sr, bool)
            and sr > 0
            and len(pcm) >= 4
        ):
            st = (sanitize_samples(pcm), 2, sr)
    return clean, st


def _parse_capture(capture_level: str | CaptureLevel) -> CaptureLevel:
    if isinstance(capture_level, CaptureLevel):
        return capture_level
    parsed = CaptureLevel.parse(capture_level)
    if parsed is None:
        raise ValueError(f"invalid capture_level: {capture_level!r} (expected 'standard', 'high', or 'max')")
    return parsed


def _parse_scale_key(key: ScaleKey | dict[str, Any] | None) -> ScaleKey | None:
    if key is None or isinstance(key, ScaleKey):
        return key
    root_name = key.get("root")
    mode = key.get("mode")
    if not isinstance(root_name, str) or mode not in ("major", "minor"):
        return None
    if root_name in chords.SHARP_NAMES:
        root = chords.SHARP_NAMES.index(root_name)
    elif root_name in chords.FLAT_NAMES:
        root = chords.FLAT_NAMES.index(root_name)
    else:
        return None
    return ScaleKey(root=root, minor=(mode == "minor"))


TagProvider = Callable[[], "tagger.TagTrack | None"]


def _compute_tag_if_long(
    x: Sequence[float],
    rate: int,
    duration: float,
    cancel: threading.Event | None,
    tag_provider: TagProvider | None = None,
) -> tagger.TagTrack | None:
    """The instrument tag track for tracks >= 12 s (mirrors engine.rs).

    ``tag_provider`` (from the engine: its per-track cache, fed from the file
    at 32 kHz like ``Track::get_or_compute_tag``) replaces the computation
    from ``x``. A cancel raises :class:`Cancelled` (never a silent ``None``,
    agy M6)."""
    check_cancel(cancel)
    if duration < 12.0:
        return None
    tag = tag_provider() if tag_provider is not None else tagger.tag_audio(x, rate, cancel)
    check_cancel(cancel)
    return tag


def analyse_melody(
    x: array | Sequence[float],
    rate: int,
    *,
    beats: Sequence[float] | None = None,
    key: ScaleKey | dict[str, Any] | None = None,
    stereo: tuple[Sequence[float], int, int] | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressFn | None = None,
    capture_level: str | CaptureLevel = "max",
    tag_provider: TagProvider | None = None,
    beats_per_bar: int = 4,
) -> dict[str, Any]:
    """Run only the melody stage. Returns `{"notes", "sections", ...}`.

    ``beats_per_bar`` is the bar length of the sections (the track's detected
    metre; 4 when unknown)."""
    if isinstance(beats_per_bar, bool) or not isinstance(beats_per_bar, int) or beats_per_bar < 1:
        beats_per_bar = 4
    check_cancel(cancel)
    x, stereo = _check_input(x, rate, stereo)
    cap = _parse_capture(capture_level)
    scale_key = _parse_scale_key(key)
    duration = len(x) / rate
    pt = ProgressTracker(progress, "melody")

    if beats is None:
        with pt.span(0.0, 0.25):
            beats_list = globals()["beats"].beats(x, rate, cancel).beats
    else:
        beats_list = list(beats)
    with pt.span(0.25, 0.35):
        tag = _compute_tag_if_long(x, rate, duration, cancel, tag_provider)
    with pt.span(0.35, 0.99):
        m = melody.melody_in_key_with_capture(x, rate, beats_list, scale_key, tag, stereo, cap, cancel, beats_per_bar)
    check_cancel(cancel)
    out = m.to_dict()
    pt.report(1.0)
    return out


def analyse_band(
    x: array | Sequence[float],
    rate: int,
    *,
    beats: Sequence[float] | None = None,
    chords: Sequence[dict[str, Any]] | None = None,
    sections: Sequence[dict[str, Any]] | None = None,
    melody: dict[str, Any] | melody.Melody | None = None,
    tuning_cents: float | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressFn | None = None,
    tag_provider: TagProvider | None = None,
) -> dict[str, Any]:
    """Run only the band/instrument separation stage.

    Returns `{"is_band", "instruments", "bass", "drums"}`.
    """
    check_cancel(cancel)
    x, _stereo = _check_input(x, rate, None)
    duration = len(x) / rate
    pt = ProgressTracker(progress, "band")
    with pt.span(0.0, 0.55):
        raw = band.extract(x, rate, cancel)

    if beats is None:
        with pt.span(0.55, 0.75):
            beats_list = globals()["beats"].beats(x, rate, cancel).beats
    else:
        beats_list = list(beats)

    chords_list = list(chords) if chords is not None else []
    if melody is not None:
        mel_obj: Any = melody
    elif sections is not None:
        mel_obj = {"sections": list(sections)}
    else:
        mel_obj = None

    if tuning_cents is not None and math.isfinite(tuning_cents):
        tuning = tuning_cents / 100.0
    else:
        with pt.span(0.75, 0.88):
            tuning = spectrum.chroma(x, rate, cancel).tuning

    with pt.span(0.88, 0.96):
        tag = _compute_tag_if_long(x, rate, duration, cancel, tag_provider)
    with pt.span(0.96, 0.995):
        out = raw.finalize_with_tag(beats_list, chords_list, mel_obj, tuning, duration, tag)
    check_cancel(cancel)
    d = out.to_dict()
    pt.report(1.0)
    return d


def analyse(
    x: array | Sequence[float],
    rate: int,
    *,
    stereo: tuple[Sequence[float], int, int] | None = None,
    cancel: threading.Event | None = None,
    progress: ProgressFn | None = None,
    capture_level: str | CaptureLevel = "max",
    tag_provider: TagProvider | None = None,
) -> dict[str, Any]:
    """Run the full analysis pipeline (key, tempo, beats, downbeats, chords,
    tuning, melody, band) and return the exact Analysis result dict.

    ``tag_provider()`` (optional) supplies the instrument tag track instead of
    tagging ``x`` here (the engine caches it per track).
    """
    check_cancel(cancel)
    x, stereo = _check_input(x, rate, stereo)
    cap = _parse_capture(capture_level)
    duration = len(x) / rate
    # Spans follow the measured share of each stage (STFTs report inside).
    pt = ProgressTracker(progress, "analyse")

    with pt.span(0.0, 0.07):
        tag = _compute_tag_if_long(x, rate, duration, cancel, tag_provider)
    with pt.span(0.07, 0.19):
        cr = spectrum.chroma(x, rate, cancel)
    with pt.span(0.19, 0.42):
        br = beats.beats(x, rate, cancel)
    with pt.span(0.42, 0.72):
        trans = melody.transcribe_with_capture(x, rate, tag, stereo, cap, cancel)
    with pt.span(0.72, 0.97):
        band_raw = band.extract(x, rate, cancel)

    check_cancel(cancel)

    # Segment boundaries: start, beats, end; a 0.5 s grid when no beats.
    bounds: list[float] = [0.0]
    if len(br.beats) >= 2:
        for b in br.beats:
            if 0.1 < b < duration - 0.1:
                bounds.append(b)
    else:
        t = 0.5
        while t < duration - 0.1:
            bounds.append(t)
            t += 0.5
    bounds.append(duration)

    segs = chords.beat_sync(cr.frames, cr.hop_s, cr.offset_s, bounds)

    # Key from the duration-weighted, normalised beat chroma.
    chroma_sum = [0.0] * 12
    for s in segs:
        tn = math.sqrt(sum(v * v for v in s.treble))
        bn = max(s.bass) if s.bass else 0.0
        d = s.end - s.start
        if tn > 1e-6:
            inv_tn = d / tn
            for pc in range(12):
                chroma_sum[pc] += inv_tn * s.treble[pc]
        if bn > 1e-6:
            inv_bn = 0.5 * d / bn
            for pc in range(12):
                chroma_sum[pc] += inv_bn * s.bass[pc]

    key = chords.find_key(chroma_sum)

    pt.report(0.975)
    # Pass 1 finds the metre and the bar lines, pass 2 prefers chord changes on them.
    spans1, _ = chords.decode(segs, key, None)
    pt.report(0.98)
    # Beat-level drum/bass levels from the band extraction (no extra FFT).
    levels = band_raw.beat_levels(br.beats)
    beats_per_bar, beat_unit = meter.detect_meter(br.beats, segs, spans1, br.onset, levels, br.tempo_bpm)
    # Bar phase from the chord changes, plus the kick / low band when they vary.
    accents = meter.downbeat_accents(levels, len(br.beats))

    def phase_of(sp: Sequence[chords.ChordSpan]) -> int:
        return chords.downbeat_phase_with_accents(br.beats, sp, segs, beats_per_bar, accents)

    phase1 = phase_of(spans1)
    mel = trans.with_sections(
        br.beats,
        ScaleKey(root=key.root, minor=key.minor) if key is not None else None,
        beats_per_bar,
    )
    # The beat a segment starts on: a binary search per segment (agy M7).
    beat_times = br.beats
    beats_sorted = chords.sorted_by(beat_times)
    on_bar: list[bool] = []
    for s in segs:
        j = chords.first_near(beat_times, beats_sorted, s.start, 1e-6)
        on_bar.append(j is not None and j % beats_per_bar == phase1)

    if len(br.beats) >= 2 * beats_per_bar:
        spans, _ = chords.decode(segs, key, on_bar)
    else:
        spans = spans1

    # Minimum length: one beat (with jitter); shorter spans join a neighbour.
    lens = sorted(s.end - s.start for s in segs)
    beat_len = lens[len(lens) // 2] if lens else 0.5
    i = 0
    while len(spans) > 1 and i < len(spans):
        if spans[i].end - spans[i].start < 0.75 * beat_len:
            if i + 1 < len(spans):
                spans[i + 1].start = spans[i].start
            else:
                spans[i - 1].end = spans[i].end
            spans.pop(i)
            if i > 0 and i < len(spans) and spans[i - 1].state == spans[i].state:
                spans[i - 1].end = spans[i].end
                spans.pop(i)
        else:
            i += 1

    # Chords always cover 0 .. duration (also for tiny or empty tracks).
    if not spans:
        spans.append(chords.ChordSpan(start=0.0, end=duration, state=chords.N_STATE, confidence=1.0))
    spans[0].start = 0.0
    spans[-1].end = duration

    flats = key.uses_flats() if key is not None else False
    phase = phase_of(spans)
    downbeats = [_r3(b) for idx, b in enumerate(br.beats) if idx % beats_per_bar == phase]

    chords_out = [
        {
            "start": _r3(s.start),
            "end": _r3(s.end),
            "label": chords.label(s.state, flats),
            "confidence": _r3(s.confidence),
        }
        for s in spans
    ]

    check_cancel(cancel)
    with pt.span(0.985, 0.999):
        band_out = band_raw.finalize_with_tag(br.beats, chords_out, mel, cr.tuning, duration, tag)
    del band_raw  # the per-frame band matrices are not needed any more
    check_cancel(cancel)

    tuning_cents = float(_round_half_away(cr.tuning * 100.0))
    if tuning_cents == 0.0:
        tuning_cents = 0.0

    tempo_bpm = _r1(br.tempo_bpm)
    tempo_alternatives = [
        _r1(t)
        for t in (br.tempo_bpm / 2.0, br.tempo_bpm * 2.0)
        if br.tempo_bpm > 0.0 and 40.0 <= t <= 240.0
    ]

    key_out = (
        {
            "root": key.root_name(),
            "mode": "minor" if key.minor else "major",
            "confidence": _r3(key.confidence),
        }
        if key is not None
        else None
    )

    result = {
        "key": key_out,
        "tempo_bpm": tempo_bpm,
        "tempo_alternatives": tempo_alternatives,
        "time_signature": meter.label(beats_per_bar, beat_unit),
        "beats": [_r3(b) for b in br.beats],
        "downbeats": downbeats,
        "chords": chords_out,
        "tuning_cents": tuning_cents,
        "melody": mel.to_dict(),
        "band": band_out.to_dict(),
    }
    pt.report(1.0)
    return result
