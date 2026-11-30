# `engine/analysis` — Pure-Python Audio Analysis Pipeline

Pure Python 3.14 standard-library port of Maprisma Chords' `engine/src/analysis/*.rs`
(v1.2.9). Runs inside the engine child process with zero required third-party dependencies
(no GStreamer inside `engine/analysis/`). **Optional:** when `numpy` + `onnxruntime`
(Arch: `python-onnxruntime-cpu`) import, the instrument tagger runs the original EfficientAT
model (`tagger_neural.py`, see *Instrument tagger* below); everything else stays stdlib.

## Public API

Exported by [`engine/analysis/__init__.py`](./__init__.py):

- `Cancelled` — exception raised whenever `cancel.is_set()` becomes true.
- `analyse(x, rate, *, stereo=None, cancel=None, progress=None, capture_level="max") -> dict`
- `analyse_melody(x, rate, *, beats=None, key=None, stereo=None, cancel=None, progress=None, capture_level="max") -> dict`
- `analyse_band(x, rate, *, beats=None, chords=None, sections=None, melody=None, tuning_cents=None, cancel=None, progress=None) -> dict`

Inputs: `x` is mono float32 (`array('f')` or float sequence) at `rate` Hz (typically 22050 Hz);
`stereo` is `(interleaved_f32, channels, stereo_rate) | None`; `progress(stage, fraction)`
reports stages `"analyse"`, `"melody"`, or `"band"` in `0.0..1.0`. Output dicts match the
*Analysis result* schema of Maprisma Chords (`key`, `tempo_bpm`, `tempo_alternatives`,
`time_signature`, `beats`, `downbeats`, `chords`, `tuning_cents`, `melody`, `band`; 3-decimal
timestamps; gapless chords covering `0.0..duration`; `downbeats` every `beats_per_bar`-th beat of
the detected metre).

## Modules

| File | Port of | Responsibility |
|---|---|---|
| `fft.py` | (`rustfft`) | Cached Hann-windowed Pease constant-geometry radix-2 real FFT + sample sanitisation |
| `spectrum.py` | `spectrum.rs` | STFT, parabolic peak picking, circular-mean tuning, semitone spectrum, harmonic suppression, log-whitened treble/bass chroma |
| `beats.py` | `beats.rs` | Log-magnitude spectral flux, autocorrelation tempo with metrical support + log-Gaussian prior, Ellis (2007) DP beat tracker |
| `chords.py` | `chords.rs` | Beat-sync median chroma, 84 templates + `N`, gate penalty, diatonic key bonus, two-pass Viterbi with downbeat bar-line preference, Krumhansl–Schmuckler key |
| `melody.py` | `melody.rs` | 2048/441 STFT, 10-cent harmonic-sum salience, voicing hysteresis, Viterbi pitch track, note splitting, speech phrase cues, octave guards, 6-class solo instrument classifier, dual/triple guitar clustering, stereo pan azimuth, polyphonic recovery passes, capture levels, solo/speech/rhythm sections |
| `meter.py` | `meter.rs` | Time signature (2/4, 3/4, 4/4, 5/4, 6/8, 7/4, 7/8): comb contrast over beat-synchronous chroma self-similarity, pass-1 chord-change and drum/onset autocorrelations, calibrated 4/4 prior; downbeat accents and tonic for the bar phase |
| `band.py` | `band.rs` | Stream A 128-band Wiener HPSS drum detector (kick/snare/hat + beat-lock gate); Stream B 8× zero-phase decimated HPSS bass tracker (MIDI 28–55, 29-state Viterbi, re-attack splitting, solo-guitar guard) |
| `tagger.py` / `tagger_mel.py` | `tagger.rs` / `tagger_mel.rs` | `TagTrack` / `TagWindow` / `InstProbs` / `InstStat`, presence gates, `probs_at`; `tag_audio()` picks the neural model or the hand-made fallback classifier; exact Kaldi mel tables |
| `tagger_neural.py` | `tagger.rs` (neural path) | EfficientAT `mn10_as` on ONNX Runtime: Kaldi log-mel front end, 10 s / 5 s windows, AudioSet label groups (numpy + onnxruntime, imported lazily) |
| `__init__.py` | `mod.rs` | Pipeline orchestration, chord minimum-length cleanup, flat/sharp spelling, JSON-ready dict output |

## FFT Choice

We chose a **pure-Python Pease constant-geometry radix-2 real FFT** (`fft.py`) backed by
half-size complex butterflies vectorised through CPython's C-level `map()` and `operator`
(`add`, `sub`, `mul`, `itemgetter`) with precomputed bit-reversal plans, Hann windows,
stage twiddles, and real-unpack coefficients.

Why pure-Python Pease RFFT instead of GStreamer `spectrum`:

1. **Exact STFT fidelity:** GStreamer's `spectrum` element aggregates over nanosecond
   `interval` buckets, clamps magnitudes at a dB `threshold`, and does not expose sample-exact
   hops (`256`, `441`, `512`, `128`, `2048`) or non-integer decimated sample rates
   (`2756.25 Hz` in `band.py` Stream B). Our Pease RFFT matches the exact DFT to `~1.7e-15`
   and preserves every Rust threshold and parabolic peak refinement verbatim.
2. **Speed well inside budget:** Single-threaded per-frame timings on this desktop:
   - `N = 1024`: **0.318 ms/frame**
   - `N = 2048`: **0.639 ms/frame**
   - `N = 4096`: **1.329 ms/frame**
3. **Zero GLib/GStreamer coupling:** Works cleanly headless in `unittest`, avoids pipeline
   setup overhead on short clips, and honours `threading.Event` cancellation immediately.

Additional pure-Python speedups preserving exact Rust math:
- `math.sumprod` (C-speed in Python 3.14) for autocorrelation, cosine similarity, and vibrato autocorrelation.
- C-level `map(add/mul, ...)` slice pipelines for `band.py`'s 8× zero-phase half-band FIR decimation (`1.30 s` for 5.29M samples).
- `bisect.insort` sliding-window medians for long `K=15` HPSS columns.
- Precomputed transition matrices (`_BASS_TRANS` 29×29, Ellis DP penalty tables) and pre-logged peak frequencies in bass salience.

## Differences from Rust (`maprisma-chords`)

1. **Instrument tagger:** see the next section. When onnxruntime is missing, `tag_audio()`
   uses a **hand-made acoustic timbre classifier** (documented
   approximation) over the same 10-second windows (5-second hop) using spectral centroid,
   band ratios (sub-guitar 40–80 Hz, bass 40–130 Hz, mid 165–1500 Hz, brilliance 5–10.5 kHz),
   mid/high spectral flatness, onset flux burstiness, harmonic partial profiles (`h1_share`,
   `h2_h3_share`, `upper_ratio`), and temporal envelope decay. It emits the exact same
   `TagTrack` / `TagWindow` / `InstProbs` / `InstStat` structures and uses the exact same
   presence-gate thresholds (`allows_solo`, `allows_drum_kit`, `allows_drums`, `allows_bass`,
   `allows_bass_with_dsp`) and `probs_at(t)` interpolation. Its result is marked
   `neural=False` and is used **only to veto** an instrument the DSP gates of `melody.py` /
   `band.py` found; it never relaxes those gates (`band_mix`, `neural_drums`, per-note boosts)
   the way the trained model does (agy H8). With it the results equal those of the Rust
   engine without its model file.
2. **Concurrency:** Rust runs chroma/beats, melody, and band extraction in parallel threads
   via `std::thread::scope`. Because CPython CPU-bound bytecode is GIL-bound and `fork()` is
   unsafe in a multi-threaded GStreamer engine process, stages run sequentially in one thread
   (still completing a 4-minute song in ~35 s, well below the 90 s budget).
3. **Floating-point width:** Python `float` is IEEE-754 float64 internally (input PCM is
   `array('f')` float32), matching Rust `f32`/`f64` results within numerical tolerance.

## Instrument tagger: which one runs

`tagger.tagger_kind()` → `"neural"` or `"approximate"`; the engine reports it as the extra
`hello` field `"tagger"` (the protocol is otherwise unchanged).

- **`"neural"`** (`numpy` and `onnxruntime` import, `engine/models/efficientat-mn10-as-mel.onnx`
  is there, MIT licence in `engine/models/LICENSE.efficientat`): the port of `tagger.rs`.
  Same constants (32 kHz, 10 s windows, 5 s hop, pre-emphasis 0.97, reflect padding 512,
  800-point Hann centred in 1024, hop 320, power spectrum, the 948 Kaldi mel weights,
  `(ln(x + 1e-5) + 4.5) · 0.2`, layout `[1, 1, 128, 1000]`), same AudioSet label groups,
  `stat_of` percentiles and gates. Input like Rust (which resamples the original PCM): the
  engine streams the file again at 32 kHz (`decode.stream_mono`, GStreamer `audioresample
  quality=10`) into `tagger_neural.tag_blocks` and caches the tag per track
  (`engine.track_tag` = `Track::get_or_compute_tag`), passing it to `analyse` / `analyse_melody`
  / `analyse_band` as `tag_provider`. A direct API call without a provider (tests) upsamples
  the 22 050 Hz analysis copy (FFT resampler with a 5 % raised-cosine roll-off). ONNX Runtime:
  one session per tagging run (made in ~30 ms, dropped after, so ~65 MB are not held by the
  engine between runs), `intra_op_num_threads` = half the CPUs, at most 4, no spinning, one
  window per run (batching was not faster and cost ~110 MB more).
- **`"approximate"`**: the hand-made classifier (below). Any failure of the model (load or
  run) also falls back to it, directly and once (no second model run on the analysis copy).
  Only when the file itself cannot be streamed (gone, no audio, broken) does `track_tag`
  tag the analysis copy instead; an error of the input iterator leaves `tag_blocks`
  unchanged, and a cancel while it decodes is `Cancelled` (agy NM7). `tag_blocks` cleans
  NaN/Inf and clamps samples to −1…1 (agy L4). `model_available()` applies the loader's
  checks (regular file, last link not followed, 1 B…64 MiB; agy L5).
  `CHORDS_TAGGER=approximate` in the environment forces it.

Cross-check against the Rust engine 1.2.9 release binary (with and without its model, same
WAV/M4A, `load` + `analyse`): the synthetic 14.5 s band clip of `tests/analysis/test_band.py`
at 22 050 Hz and 44 100 Hz and a 4-minute synthetic song give the **same** `is_band`,
instrument list, drum/bass counts and note counts in both modes (neural ↔ Rust with model,
approximate ↔ Rust without model).

## Measured Timings

Current numbers (after the Group E review fixes) are in `docs/review/fixes-E.md`; the table
below is the original 0.1.0 breakdown.

Measured on a **4-minute (240.0 s, 5,292,000 samples @ 22050 Hz)** synthetic full-band song
(strummed guitar chords at 120 BPM + electric bass + kick/snare/hi-hat drums + Karplus–Strong
lead solo sections) on this desktop (Python 3.14.10, single-threaded):

| Stage | Time | Share |
|---|---:|---:|
| Acoustic timbre tagger (`tagger.tag_audio`, 47 × 10 s windows) | 2.44 s | 6.9% |
| Chroma (`spectrum.chroma`, 2,583 × 4096-pt FFTs) | 3.93 s | 11.1% |
| Beats (`beats.beats`, 20,668 × 1024-pt FFTs + autocorr + DP) | 7.53 s | 21.3% |
| Melody (`melody.transcribe_with_capture`, 11,996 × 2048-pt FFTs + salience + Viterbi + classify) | 11.33 s | 32.1% |
| Band extract (`band.extract`, 10,335 Stream A + 8× decimation + 5,161 Stream B + Wiener HPSS) | 8.91 s | 25.2% |
| Chord 2-pass Viterbi, downbeats & band finalisation | 1.14 s | 3.2% |
| **Total `analyse()` (240 s song)** | **35.32 s** | **100%** |

Budget target: `< ~90 s` (achieved **35.32 s**, ~2.5× faster than budget, ~6.8× faster than real time).

## Known Gaps

- Without onnxruntime the hand-made classifier only vetoes, so the instrument results are
  those of the DSP gates alone (Rust without its model): fewer instruments are rejected than
  with the trained CNN on dense live mixes.
- Multi-core speedup is not used (single-threaded GIL-safe design); if needed later, FFT
  stages could be dispatched via a dedicated worker pool outside GTK/GStreamer threads.
