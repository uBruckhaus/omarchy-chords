"""Unit tests for `engine.analysis.melody` and `engine.analysis.analyse_melody`."""

from __future__ import annotations

import math
import threading
import unittest
from array import array

from engine.analysis import Cancelled, analyse_melody
from engine.analysis.melody import (
    HOP,
    N,
    Melody,
    Note,
    NoteFeat,
    NoteTimbre,
    ScaleKey,
    SoloInstrument,
    classify_solo_instruments,
    classify_solo_instruments_with_context,
    is_speech,
    melody,
    melody_in_key,
    octave_continuity,
    present_instruments,
    recover_keys_accompaniment,
    sections,
    spread_table,
    transcribe,
)
from engine.analysis.spectrum import Peak
from tests.analysis import synth

RATE = 22050
E_MINOR = ScaleKey(root=4, minor=True)


def _run(x: list[float] | array) -> Melody:
    return melody(x, RATE, [], None)


def _ks_melody(notes: list[tuple[int, float, float]], amp: float) -> array:
    x: list[float] = []
    for k, (m, s, l) in enumerate(notes):
        p = synth.ks_pluck(synth.midi_hz(float(m)), l, RATE, amp, 99 + k)
        synth.mix_at(x, p, int(s * RATE))
    return array("f", x)


def _e_minor_line() -> list[tuple[int, float, float]]:
    return [
        (m, 0.3 + i * 0.3, 0.28)
        for i, m in enumerate((64, 67, 69, 71, 74, 71, 69, 67, 64, 66, 67, 71))
    ]


def _shaped(path, secs: float) -> list[float]:
    x = synth.harmonic_tone(path, secs, RATE, 0.5)
    inv_r = 1.0 / RATE
    exp = math.exp
    return [v * exp(-(i * inv_r) * 1.5) for i, v in enumerate(x)]


def _lead_tone(m: float, secs: float) -> list[float]:
    n = int(secs * RATE)
    f = synth.midi_hz(m)
    amps = (1.0, 0.5, 0.35, 0.25, 0.18)
    inv_r = 1.0 / RATE
    tau = math.tau
    sin = math.sin
    exp = math.exp
    out = [0.0] * n
    for i in range(n):
        t = i * inv_r
        env = exp(-t * 2.5) * min(t / 0.005, 1.0)
        s = sum(a * sin(tau * f * (h + 1) * t) for h, a in enumerate(amps))
        out[i] = s * 0.25 * env
    return out


def _partials(m: float, secs: float, amps: tuple[float, ...], decay: float) -> list[float]:
    n = int(secs * RATE)
    f = synth.midi_hz(m)
    inv_r = 1.0 / RATE
    tau = math.tau
    sin = math.sin
    exp = math.exp
    out = [0.0] * n
    for i in range(n):
        t = i * inv_r
        rel = (secs - t) / 0.005
        rel = 0.0 if rel < 0.0 else (1.0 if rel > 1.0 else rel)
        env = exp(-t * decay) * min(t / 0.005, 1.0) * rel
        s = sum(a * sin(tau * f * (h + 1) * t) for h, a in enumerate(amps))
        out[i] = s * 0.2 * env
    return out


def _sequence(ms: list[int], length: float, amps: tuple[float, ...], decay: float) -> array:
    x: list[float] = []
    for m in ms:
        x.extend(_partials(float(m), length, amps, decay))
    return array("f", x)


def _mk_note(start: float, end: float, midi: int = 64) -> Note:
    return Note(
        start=start,
        end=end,
        midi=midi,
        cents=0.0,
        velocity=0.5,
        confidence=0.8,
        instrument=None,
        speech=False,
        bent=False,
        base=midi,
    )


class TestMelody(unittest.TestCase):
    def _check_notes(self, found: list[Note], truth: list[tuple[int, float, float]]) -> None:
        self.assertEqual(len(found), len(truth), f"{found}")
        for f, t in zip(found, truth):
            self.assertLessEqual(abs(f.midi - t[0]), 1, f"pitch {f} vs {t}")
            self.assertLessEqual(abs(f.start - t[1]), 0.04, f"onset {f} vs {t}")

    def test_plucked_melody_alone(self) -> None:
        truth = _e_minor_line()
        m = _run(_ks_melody(truth, 0.6))
        self._check_notes(m.notes, truth)

    def test_plucked_melody_over_chords(self) -> None:
        truth = _e_minor_line()
        x = list(_ks_melody(truth, 0.6))
        chords = ([52, 55, 59], [48, 52, 55], [50, 54, 57], [52, 55, 59])
        pad: list[float] = []
        for c in chords:
            pad.extend(v * 0.25 for v in synth.chord_tone(c, 1.0, RATE, 0.0))
        synth.mix_at(x, pad, 0)
        m = _run(array("f", x))
        self._check_notes(m.notes, truth)

    def test_vibrato_is_one_note(self) -> None:
        x = synth.harmonic_tone(lambda t: 69.0 + 0.4 * math.sin(math.tau * 5.5 * t), 1.5, RATE, 0.5)
        m = _run(x)
        self.assertEqual(len(m.notes), 1, f"{m.notes}")
        self.assertEqual(m.notes[0].midi, 69)

    def test_silence_and_noise_have_no_notes(self) -> None:
        self.assertEqual(_run(array("f", [0.0]) * (RATE * 3)).notes, [])
        s = 5
        inv_23 = 1.0 / float(1 << 23)
        noise = array("f", [0.0]) * (RATE * 3)
        for i in range(RATE * 3):
            s = (s * 1664525 + 1013904223) & 0xFFFFFFFF
            noise[i] = ((s >> 9) * inv_23 * 2.0 - 1.0) * 0.3
        m = _run(noise)
        self.assertEqual(m.notes, [], f"{m.notes}")

    def test_speech_like_signal_is_no_solo(self) -> None:
        with_speech = 0
        for seed in (777, 1234, 4242, 99, 31337):
            x = synth.speech_like(6.0, RATE, seed)
            m = melody_in_key(x, RATE, [], E_MINOR, None)
            self.assertTrue(all(s.kind != "solo" for s in m.sections), f"seed {seed}: {m.sections}")
            if any(s.kind == "speech" for s in m.sections):
                with_speech += 1
        self.assertGreaterEqual(with_speech, 3, f"speech labelled in {with_speech} of 5")

    def test_higher_and_paused_speech_is_no_solo(self) -> None:
        keys = (E_MINOR, ScaleKey(root=0, minor=False), ScaleKey(root=9, minor=True))
        kinds = (
            ("tenor", 145.0, 80.0, 0.05, 0.1),
            ("female", 180.0, 90.0, 0.05, 0.1),
            ("paused mid", 165.0, 130.0, 0.28, 0.14),
            ("paused female", 233.0, 182.0, 0.28, 0.14),
        )
        for name, lo, span, glo, gspan in kinds:
            for seed in (777, 1234, 31337, 404, 606):
                x = synth.speech_like_with(6.0, RATE, seed, lo, span, glo, gspan)
                tr = transcribe(x, RATE, None)
                for key in keys:
                    m = tr.with_sections([], key)
                    self.assertTrue(
                        all(s.kind != "solo" for s in m.sections),
                        f"{name} seed {seed} {key}: {m.sections}",
                    )

    def test_bend_and_vibrato_solos_stay_solos(self) -> None:
        a_minor = ScaleKey(root=9, minor=True)
        for line, length in (
            ([69, 72, 74, 76, 74, 72, 69, 67], 0.25),
            ([69, 72, 74, 76, 74, 72, 69, 67], 0.45),
            ([52, 55, 57, 60, 57, 55, 52, 50], 0.45),
        ):
            x: list[float] = []
            for k in range(24):
                m = float(line[k % len(line)])
                bend = (k % 2) == 1
                x.extend(_shaped((lambda t, mm=m, bd=bend: mm + 0.5 * min(t / 0.08, 1.0) if bd else mm), length))
            mel = melody_in_key(array("f", x), RATE, [], a_minor, None)
            self.assertGreaterEqual(len(mel.notes), 21, f"{length}s {line[0]}: {len(mel.notes)} notes")
            if line[0] >= 60:
                self.assertTrue(any(s.kind == "solo" for s in mel.sections), f"{length}s: {mel.sections}")

        lens = (0.125, 0.25, 0.5, 0.125, 0.125, 0.25, 0.5, 0.25)
        line = (64, 67, 69, 71, 74, 71, 69, 67)
        for depth in (0.55, 0.35):
            for seed, vrate in ((1, 4.5), (2, 5.5), (3, 5.0)):
                x = []
                for k in range(24):
                    m = float(line[k % 8])
                    ph = (seed * 1.7 + k * 0.9) % math.tau
                    x.extend(_shaped((lambda t, mm=m, dp=depth, vr=vrate, p=ph: mm + dp * math.sin(math.tau * vr * t + p)), lens[k % 8]))
                mel = melody_in_key(array("f", x), RATE, [], E_MINOR, None)
                self.assertGreaterEqual(len(mel.notes), 20, f"+-{depth} seed {seed}: {len(mel.notes)} notes")
                self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"+-{depth} seed {seed}: {mel.sections}")
                if depth < 0.4:
                    self.assertTrue(any(s.kind == "solo" for s in mel.sections), f"+-{depth} seed {seed}: {mel.sections}")

    def test_gentle_vibrato_run_is_not_speech(self) -> None:
        line = (45, 47, 48, 50, 52, 50, 48, 47)
        x: list[float] = []
        for k in range(16):
            m = float(line[k % 8])
            x.extend(synth.harmonic_tone(lambda t, mm=m: mm + 0.35 * math.sin(math.tau * 5.0 * t), 0.2, RATE, 0.5))
        mel = _run(array("f", x))
        self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"{mel.sections}")
        self.assertGreaterEqual(len(mel.notes), 13, f"{len(mel.notes)} notes")

    def test_solo_section_found_and_sections_cover_the_track(self) -> None:
        truth = [((64, 67, 69, 71)[i % 4], 2.0 + i * 0.25, 0.24) for i in range(20)]
        x = list(_ks_melody(truth, 0.6))
        if len(x) < RATE * 10:
            x.extend([0.0] * (RATE * 10 - len(x)))
        beats = [i * 0.5 for i in range(20)]
        m = melody(array("f", x), RATE, beats, None)
        solo = [s for s in m.sections if s.kind == "solo"]
        self.assertEqual(len(solo), 1, f"{m.sections}")
        self.assertLess(abs(solo[0].start - 2.0), 0.1)
        self.assertLess(abs(solo[0].end - 7.0), 0.2)
        self.assertEqual(m.sections[0].start, 0.0)
        self.assertEqual(m.sections[-1].end, 10.0)
        for i in range(len(m.sections) - 1):
            self.assertEqual(m.sections[i].end, m.sections[i + 1].start)
            self.assertNotEqual(m.sections[i].kind, m.sections[i + 1].kind)
        self.assertTrue(all(s.end - s.start >= 0.05 for s in m.sections), f"{m.sections}")

    def test_speech_rule(self) -> None:
        def f(cents: float, glide: bool, frames: int, midi: float, drift: float) -> NoteFeat:
            return NoteFeat(cents=cents, glide=glide, frames=frames, midi=midi, drift=drift, swell=False, grid=0.9, slope=0.0)

        self.assertTrue(is_speech([f(30.0, True, 7, 50.0, 1.5), f(-25.0, False, 6, 48.0, 1.5), f(40.0, True, 9, 51.0, 1.5)]))
        self.assertFalse(is_speech([f(5.0, False, 15, 52.0, 0.4), f(-8.0, False, 12, 50.0, 0.4), f(3.0, True, 20, 53.0, 0.3)]))

    def test_grid_edges_e2_and_e6(self) -> None:
        for m in (40.0, 88.0):
            x = synth.harmonic_tone(lambda _t, mm=m: mm, 1.0, RATE, 0.5)
            notes = _run(x).notes
            self.assertEqual(len(notes), 1, f"midi {m}: {notes}")
            self.assertEqual(notes[0].midi, int(m), f"midi {m}: {notes}")
        x = synth.ks_pluck(synth.midi_hz(40.0), 1.0, RATE, 0.6, 7)
        notes = _run(x).notes
        self.assertTrue(len(notes) == 1 and notes[0].midi == 40 and notes[0].start < 0.25, f"{notes}")

    def test_vibrato_notes_are_not_speech(self) -> None:
        cases = [(69.0, d) for d in (0.3, 0.5, 0.8, 1.0, 1.2)]
        for m in (45.0, 52.0):
            for d in (0.3, 0.7, 1.2, 2.0):
                cases.append((m, d))
        for m, d in cases:
            x = synth.harmonic_tone(lambda t, mm=m: mm + 0.4 * math.sin(math.tau * 5.5 * t), d, RATE, 0.5)
            mel = _run(x)
            self.assertEqual(len(mel.notes), 1, f"midi {m} {d}s: {mel.notes}")
            self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"midi {m} {d}s: {mel.sections}")

        for m in (45.0, 52.0, 64.0):
            x: list[float] = []
            for k, step in enumerate((0.0, 2.0, 4.0, 5.0)):
                tone = synth.harmonic_tone(lambda t, mm=m + step: mm + 0.45 * math.sin(math.tau * 5.5 * t), 0.5, RATE, 0.5)
                synth.mix_at(x, tone, int(k * 0.5 * RATE))
            mel = _run(array("f", x))
            self.assertEqual(len(mel.notes), 4, f"phrase at {m}: {mel.notes}")
            self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"phrase at {m}: {mel.sections}")

    def test_sections_keep_notes_out_of_speech(self) -> None:
        notes = [_mk_note(2.546, 2.826)]
        speech = [(0.086, 2.27), (3.12, 5.15)]
        secs = sections(notes, speech, [], 7.0, E_MINOR)
        for s in secs:
            if s.kind == "speech":
                self.assertFalse(any(s.start <= n.start < s.end for n in notes), f"{secs}")
        self.assertEqual(sum(1 for s in secs if s.kind == "speech"), 2, f"{secs}")

        notes = []
        t = 0.0
        while t < 26.0:
            if not (5.9 <= t < 7.3):
                notes.append(_mk_note(t, t + 0.25))
            t += 0.3
        beats = [i * 1.5 for i in range(20)]
        speech = [(6.0, 7.2)]
        secs = sections(notes, speech, beats, 26.0, E_MINOR)
        sp = [s for s in secs if s.kind == "speech"]
        self.assertEqual(len(sp), 1, f"{secs}")
        self.assertLess(abs(sp[0].start - 6.0), 0.01)
        self.assertLess(abs(sp[0].end - 7.2), 0.01)
        self.assertTrue(any(s.kind == "solo" and s.start >= 7.2 for s in secs), f"{secs}")

    def test_non_finite_sample_keeps_onsets(self) -> None:
        x: list[float] = []
        for _ in range(4):
            x.extend(synth.harmonic_tone(lambda _t: 64.0, 0.5, RATE, 0.5))
        self.assertEqual(len(_run(array("f", x)).notes), 4)
        x[RATE // 10] = float("inf")
        x[RATE] = float("nan")
        self.assertEqual(len(_run(array("f", x)).notes), 4)

    def test_no_octave_drop_over_low_accompaniment(self) -> None:
        line = [60, 62, 64, 65, 67, 65, 64, 62, 60]
        x: list[float] = []
        for k, m in enumerate(line):
            synth.mix_at(x, _lead_tone(float(m), 0.4), int(k * 0.4 * RATE))
        inv_r = 1.0 / RATE
        tau = math.tau
        sin = math.sin
        exp = math.exp
        for k, m in enumerate(line):
            f = synth.midi_hz(float(m - 12))
            n_s = int(0.4 * RATE)
            low = [0.0] * n_s
            for i in range(n_s):
                t = i * inv_r
                w = tau * f * t
                env = exp(-t * 2.5) * min(t / 0.005, 1.0)
                low[i] = env * (0.17 * sin(w) + 0.06 * sin(3.0 * w))
            synth.mix_at(x, low, int(k * 0.4 * RATE))
        notes = _run(array("f", x)).notes
        self.assertEqual(len(notes), len(line), f"{notes}")
        for n, m in zip(notes, line):
            self.assertEqual(n.midi, m, f"{notes}")

    def test_octave_continuity_inside_a_phrase(self) -> None:
        ph = [_mk_note(i * 0.3, i * 0.3 + 0.25, m) for i, m in enumerate((71, 48, 72, 71))]
        octave_continuity(ph)
        self.assertEqual([n.midi for n in ph], [71, 72, 72, 71])
        ph2 = [_mk_note(i * 0.3, i * 0.3 + 0.25, m) for i, m in enumerate((64, 55, 64))]
        octave_continuity(ph2)
        self.assertEqual(ph2[1].midi, 55)

    def test_octave_continuity_across_short_gaps(self) -> None:
        ns = [_mk_note(108.01, 108.29, 71), _mk_note(108.57, 108.85, 48), _mk_note(109.13, 109.27, 72)]
        octave_continuity(ns)
        self.assertEqual(ns[1].midi, 72)
        far = [_mk_note(0.0, 0.2, 64), _mk_note(1.5, 1.7, 40), _mk_note(3.0, 3.2, 64)]
        octave_continuity(far)
        self.assertEqual(far[1].midi, 40)

    def test_low_runs_are_not_solos(self) -> None:
        low = [_mk_note(i * 0.3, i * 0.3 + 0.25, 40 + (i % 3) * 3) for i in range(20)]
        self.assertTrue(all(s.kind != "solo" for s in sections(low, [], [], 8.0, E_MINOR)))
        high = [_mk_note(i * 0.3, i * 0.3 + 0.25, 64 + (i % 3) * 3) for i in range(20)]
        self.assertTrue(any(s.kind == "solo" for s in sections(high, [], [], 8.0, E_MINOR)))

    def test_fast_legato_runs_are_music(self) -> None:
        warm = (1.0, 0.5, 0.3, 0.2)
        high = [64, 67, 69, 71, 74, 71, 69, 67] * 3
        low = [45, 47, 48, 50, 52, 50, 48, 47] * 3
        for ms, length in ((high, 0.125), (low, 0.125), (low, 0.25)):
            x = _sequence(ms, length, warm, 1.0)
            mel = _run(x)
            self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"{length}s: {mel.sections}")
            self.assertGreaterEqual(len(mel.notes), 0.8 * len(ms), f"{length}s: {len(mel.notes)} notes")
            ok = sum(1 for n in mel.notes if n.midi in ms)
            self.assertGreaterEqual(ok, 0.8 * len(mel.notes), f"{length}s: {mel.notes}")

    def test_bright_notes_keep_their_octave(self) -> None:
        bright = (0.65, 1.0, 0.55, 0.4, 0.3, 0.2)
        for m in (45, 48, 52, 60, 64, 69):
            x = array("f", _partials(float(m), 1.0, bright, 2.5))
            notes = _run(x).notes
            self.assertTrue(notes and all(n.midi == m for n in notes), f"midi {m}: {notes}")
        line = [40, 43, 45, 47, 48, 47, 45, 43] * 3
        mel = _run(_sequence(line, 0.35, bright, 2.5))
        ok = sum(1 for n in mel.notes if n.midi in line)
        self.assertGreaterEqual(ok, 0.9 * len(mel.notes), f"{mel.notes}")
        self.assertTrue(all(s.kind != "solo" for s in mel.sections), f"{mel.sections}")

    def test_alternating_octave_riff_survives(self) -> None:
        ms = [52, 64, 52, 64, 52, 64, 52, 64]
        r = [_mk_note(i * 0.3, i * 0.3 + 0.15, m) for i, m in enumerate(ms)]
        octave_continuity(r)
        self.assertEqual([n.midi for n in r], ms)

    def test_riff_and_solo_next_to_talking_survive(self) -> None:
        warm = (1.0, 0.5, 0.3, 0.2)
        riff = [45, 47, 48, 50, 52, 50, 48, 47] * 8
        solo = [64, 67, 69, 71, 74, 71, 69, 67] * 6
        gap = [0.0] * (RATE // 2)
        for ms, want_solo in ((riff, False), (solo, True)):
            x = list(synth.speech_like(3.0, RATE, 777))
            x.extend(gap)
            start = len(x) / RATE
            x.extend(_sequence(ms, 0.15, warm, 1.0))
            end = len(x) / RATE
            x.extend(gap)
            x.extend(synth.speech_like(3.0, RATE, 1234))
            mel = _run(array("f", x))
            inside = sum(1 for n in mel.notes if start - 0.05 <= n.start < end)
            self.assertGreaterEqual(inside, 0.9 * len(ms), f"{inside} of {len(ms)} notes")
            if want_solo:
                self.assertTrue(
                    any(s.kind == "solo" and s.start < start + 1.0 and s.end > end - 1.0 for s in mel.sections),
                    f"{mel.sections}",
                )
            self.assertTrue(
                all(s.kind != "speech" or s.end <= start + 0.05 or s.start >= end - 0.05 for s in mel.sections),
                f"{mel.sections}",
            )

    def test_one_cycle_vibrato_runs_stay_music(self) -> None:
        steps = (0.0, 2.0, 3.0, 5.0, 7.0, 5.0, 3.0, 2.0)
        for base, length in ((45.0, 0.18), (52.0, 0.18), (64.0, 0.16), (45.0, 0.15)):
            x: list[float] = []
            for k in range(16):
                m = base + steps[k % 8]
                x.extend(synth.harmonic_tone(lambda t, mm=m: mm + 0.45 * math.sin(math.tau * 5.5 * t), length, RATE, 0.5))
            mel = _run(array("f", x))
            self.assertTrue(all(s.kind != "speech" for s in mel.sections), f"{base} {length}: {mel.sections}")
            self.assertGreaterEqual(len(mel.notes), 13, f"{base} {length}: {len(mel.notes)} notes")

    def test_moving_octave_riffs_survive(self) -> None:
        for ms in ([52, 64, 54, 66, 55, 67, 57, 69], [45, 57, 45, 57, 48, 60, 50, 62]):
            r = [_mk_note(i * 0.3, i * 0.3 + 0.15, m) for i, m in enumerate(ms)]
            octave_continuity(r)
            self.assertEqual([n.midi for n in r], ms)
        r2 = [_mk_note(i * 0.3, i * 0.3 + 0.15, m) for i, m in enumerate((64, 67, 57, 71, 74))]
        octave_continuity(r2)
        self.assertEqual(r2[2].midi, 69)

    def test_solo_instruments_classify_timbres_and_dual_guitars(self) -> None:
        def mk_tb(midi, dur, atk, sus, tilt, upper, h1, h23, vib, swell) -> NoteTimbre:
            return NoteTimbre(
                midi=midi,
                dur_s=dur,
                weight=math.sqrt(dur),
                attack_ms=atk,
                sustain_db_s=sus,
                tilt_drop_db=tilt,
                upper_ratio=upper,
                h1_share=h1,
                h2_h3_share=h23,
                vib_score=vib,
                grid=0.9,
                attacked=atk <= 25.0,
                swell=swell,
                bent=False,
            )

        # 1. Violin + Guitar song
        notes: list[Note] = []
        timbres: list[NoteTimbre] = []
        for i in range(24):
            t = i * 0.30
            notes.append(_mk_note(t, t + 0.25, 52 + (i % 5)))
            timbres.append(mk_tb(float(52 + (i % 5)), 0.25, 10.0, -10.0, 6.5, 0.35, 0.40, 0.38, 0.05, False))
        for i in range(24):
            t = 10.0 + i * 0.30
            notes.append(_mk_note(t, t + 0.25, 76 + (i % 5)))
            timbres.append(mk_tb(float(76 + (i % 5)), 0.25, 70.0, -1.2, 0.8, 0.45, 0.35, 0.35, 0.48, True))
        classify_solo_instruments(notes, timbres)
        self.assertEqual(notes[0].instrument, SoloInstrument.GUITAR)
        self.assertEqual(notes[30].instrument, SoloInstrument.VIOLIN)
        self.assertEqual(present_instruments(notes), [SoloInstrument.GUITAR, SoloInstrument.VIOLIN])

        # 2. Saxophone, Trumpet & Flute song
        winds: list[Note] = []
        wtb: list[NoteTimbre] = []
        for i in range(22):
            t = i * 0.30
            winds.append(_mk_note(t, t + 0.25, 60 + (i % 5)))
            wtb.append(mk_tb(float(60 + (i % 5)), 0.25, 42.0, -1.5, 0.5, 0.42, 0.34, 0.54, 0.35, False))
        for i in range(22):
            t = 10.0 + i * 0.30
            winds.append(_mk_note(t, t + 0.25, 69 + (i % 5)))
            wtb.append(mk_tb(float(69 + (i % 5)), 0.25, 28.0, -1.0, -1.5, 1.15, 0.24, 0.34, 0.15, False))
        for i in range(22):
            t = 20.0 + i * 0.30
            winds.append(_mk_note(t, t + 0.25, 74 + (i % 5)))
            wtb.append(mk_tb(float(74 + (i % 5)), 0.25, 45.0, -1.5, 0.5, 0.12, 0.74, 0.20, 0.25, True))
        classify_solo_instruments(winds, wtb)
        self.assertEqual(winds[5].instrument, SoloInstrument.SAXOPHONE)
        self.assertEqual(winds[28].instrument, SoloInstrument.TRUMPET)
        self.assertEqual(winds[50].instrument, SoloInstrument.FLUTE)

        # 3. Dual guitars
        dual: list[Note] = []
        dtb: list[NoteTimbre] = []
        for ph in range(3):
            for i in range(10):
                t = ph * 5.0 + i * 0.28
                dual.append(_mk_note(t, t + 0.24, 45 + (i % 5)))
                dtb.append(mk_tb(float(45 + (i % 5)), 0.24, 10.0, -12.0, 7.0, 0.18, 0.48, 0.36, 0.04, False))
        for ph in range(3):
            for i in range(10):
                t = 20.0 + ph * 5.0 + i * 0.28
                dual.append(_mk_note(t, t + 0.24, 66 + (i % 5)))
                dtb.append(mk_tb(float(66 + (i % 5)), 0.24, 12.0, -6.5, 6.2, 0.85, 0.28, 0.34, 0.06, False))
        classify_solo_instruments(dual, dtb)
        insts = present_instruments(dual)
        self.assertIn(SoloInstrument.GUITAR1, insts)
        self.assertIn(SoloInstrument.GUITAR2, insts)
        self.assertNotIn(SoloInstrument.GUITAR3, insts)

        # 4. Triple stereo-panned guitars
        trio: list[Note] = []
        ttb: list[NoteTimbre] = []
        tpans: list[float] = []
        for gi, (pan, base_m, upper) in enumerate(((-0.75, 46, 0.22), (0.0, 57, 0.52), (0.75, 68, 0.85))):
            for ph in range(3):
                for i in range(10):
                    t = (gi * 3 + ph) * 5.0 + i * 0.25
                    trio.append(_mk_note(t, t + 0.22, base_m + (i % 5)))
                    ttb.append(mk_tb(float(base_m + (i % 5)), 0.22, 11.0, -10.0, 6.5, upper, 0.40, 0.35, 0.05, False))
                    tpans.append(pan)
        classify_solo_instruments_with_context(trio, ttb, None, tpans)
        tinsts = present_instruments(trio)
        self.assertIn(SoloInstrument.GUITAR1, tinsts)
        self.assertIn(SoloInstrument.GUITAR2, tinsts)
        self.assertIn(SoloInstrument.GUITAR3, tinsts)

    def test_duet_recovers_violin_over_simultaneous_guitar_chords(self) -> None:
        r = float(RATE)
        total_s = 14.0
        x = [0.0] * int(total_s * r)
        tau = math.tau
        sin = math.sin
        exp = math.exp

        def add_bowed(t0: float, dur: float, midi: float, amp: float) -> None:
            f0 = 440.0 * (2.0 ** ((midi - 69.0) / 12.0))
            a = int(t0 * r)
            b = min(int((t0 + dur) * r), len(x))
            phase = 0.0
            for idx in range(a, b):
                t = (idx - a) / r
                atk = min(t / 0.08, 1.0)
                rel = max(0.0, min((dur - t) / 0.04, 1.0))
                vib = 1.0 + 0.008 * sin(tau * 5.8 * t)
                phase += tau * f0 * vib / r
                s = (
                    sin(phase)
                    + sin(phase * 2.0) / (2.0 ** 0.9)
                    + sin(phase * 3.0) / (3.0 ** 0.9)
                    + sin(phase * 4.0) / (4.0 ** 0.9)
                    + sin(phase * 5.0) / (5.0 ** 0.9)
                )
                x[idx] += amp * atk * rel * s * 0.45

        def add_plucked(t0: float, dur: float, midi: float, amp: float) -> None:
            f0 = 440.0 * (2.0 ** ((midi - 69.0) / 12.0))
            a = int(t0 * r)
            b = min(int((t0 + dur) * r), len(x))
            for idx in range(a, b):
                t = (idx - a) / r
                atk = min(t / 0.005, 1.0)
                s = (
                    sin(tau * f0 * t) * exp(-4.3 * t)
                    + sin(tau * f0 * 2.0 * t) * exp(-6.1 * t) * 0.5
                    + sin(tau * f0 * 3.0 * t) * exp(-7.9 * t) / 3.0
                    + sin(tau * f0 * 4.0 * t) * exp(-9.7 * t) * 0.25
                )
                x[idx] += amp * atk * s * 0.5

        solo_pitches = (76.0, 79.0, 81.0, 79.0, 76.0, 74.0, 76.0)
        for i in range(21):
            add_bowed(0.2 + i * 0.40, 0.34, solo_pitches[i % len(solo_pitches)], 0.45)

        for t0, vm in ((9.0, 67.0), (10.0, 64.0), (11.0, 71.0), (12.0, 62.0)):
            add_plucked(t0, 0.95, 40.0, 0.50)
            add_plucked(t0, 0.95, 47.0, 0.42)
            add_plucked(t0, 0.95, 52.0, 0.45)
            add_bowed(t0 + 0.04, 0.86, vm, 0.42)

        tr = transcribe(array("f", x), RATE, None)
        duet_v = [n.midi for n in tr.notes if n.start >= 8.8 and n.end <= 13.5 and n.instrument == SoloInstrument.VIOLIN]
        self.assertGreaterEqual(len(duet_v), 3, f"expected violin notes recovered, got {duet_v}")

    def test_keys_accompaniment_is_recovered_under_simultaneous_lead_solo(self) -> None:
        n_frames = 350
        table = spread_table()
        all_peaks: list[list[Peak]] = []
        louds = [0.8] * n_frames
        fluxes = [0.1] * n_frames
        for i in range(n_frames):
            t = (i * HOP + N // 2) / RATE
            pks: list[Peak] = []
            if 1.0 <= t <= 3.4:
                f_sax = synth.midi_hz(77.0)
                for k in range(1, 6):
                    pks.append(Peak(f_sax * k, 1.0 / k))
                piano_m = 58.0 if t < 1.8 else (63.0 if t < 2.6 else 58.0)
                f_key = synth.midi_hz(piano_m)
                for k in range(1, 6):
                    pks.append(Peak(f_key * k, 0.55 / k))
            all_peaks.append(pks)

        notes = [
            Note(0.2, 0.9, 58, 0.0, 0.8, 0.8, SoloInstrument.KEYS, False, False, 58),
            Note(1.0, 3.4, 77, 0.0, 0.9, 0.9, SoloInstrument.SAXOPHONE, False, False, 77),
        ]
        recover_keys_accompaniment(notes, all_peaks, louds, fluxes, 0.0, table, RATE, 0.8, 0.1, 1.0, None)
        rec_keys = [n.midi for n in notes if n.start >= 0.95 and n.instrument == SoloInstrument.KEYS]
        self.assertIn(58, rec_keys, f"{rec_keys}")
        self.assertIn(63, rec_keys, f"{rec_keys}")

    def test_standalone_analyse_melody_api(self) -> None:
        truth = _e_minor_line()
        x = _ks_melody(truth, 0.6)
        events: list[tuple[str, float]] = []
        res = analyse_melody(
            x,
            RATE,
            beats=[],
            key={"root": "E", "mode": "minor"},
            cancel=threading.Event(),
            progress=lambda stage, frac: events.append((stage, frac)),
            capture_level="standard",
        )
        self.assertIn("notes", res)
        self.assertIn("sections", res)
        self.assertEqual(res.get("capture"), "standard")
        self.assertTrue(events and all(s == "melody" for s, _ in events))
        self.assertEqual(events[-1][1], 1.0)

        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            analyse_melody(x, RATE, cancel=ev)


if __name__ == "__main__":
    unittest.main()
