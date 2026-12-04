"""Unit tests for chords.tuner, chords.song.downbeat_phase, tuner settings, and FakeEngine tuner commands."""

from __future__ import annotations

import math
import unittest

from chords.engine import EngineError, FakeEngine, TunerEvent, TunerStoppedEvent, parse_event
from chords.settings import SETTING_DEFAULTS, Settings, SettingsStore
from chords.song import downbeat_phase
from chords.theory import NoteNaming
from chords.tuner import (
    ENGINE_MAX_TUNER_HZ,
    ENGINE_MIN_TUNER_HZ,
    TunerDirection,
    TunerInstrument,
    TunerStabilizer,
    default_preset_for,
    hz_to_midi_float,
    match_chromatic,
    match_preset_string,
    midi_to_hz,
    preset_by_id,
    tuner_detection_range,
)


class TunerCoreTests(unittest.TestCase):
    def test_default_presets_cover_guitar_violin_bass(self):
        g = default_preset_for(TunerInstrument.guitar)
        self.assertEqual([s.label() for s in g.strings], ["E2", "A2", "D3", "G3", "B3", "E4"])
        self.assertEqual([s.string_number for s in g.strings], [6, 5, 4, 3, 2, 1])

        v = default_preset_for(TunerInstrument.violin)
        self.assertEqual([s.label() for s in v.strings], ["G3", "D4", "A4", "E5"])

        b4 = default_preset_for(TunerInstrument.bass)
        self.assertEqual([s.label() for s in b4.strings], ["E1", "A1", "D2", "G2"])

        b5 = preset_by_id("bass_standard_5")
        self.assertEqual([s.label() for s in b5.strings], ["B0", "E1", "A1", "D2", "G2"])
        self.assertAlmostEqual(b5.strings[0].hz(), 30.8677, places=2)

        u = default_preset_for(TunerInstrument.ukulele)
        self.assertEqual([s.label() for s in u.strings], ["G4", "C4", "E4", "A4"])
        self.assertEqual([s.string_number for s in u.strings], [4, 3, 2, 1])

        ul = preset_by_id("ukulele_low_g")
        self.assertEqual([s.label() for s in ul.strings], ["G3", "C4", "E4", "A4"])
        self.assertAlmostEqual(ul.strings[0].hz(), 196.0, places=1)

    def test_chromatic_matching_across_full_range(self):
        # Exact A4 (440 Hz)
        m = match_chromatic(hz=440.0)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.detected_midi, 69)
        self.assertEqual(m.string.index, -1)
        self.assertEqual(m.direction, TunerDirection.in_tune)
        self.assertAlmostEqual(m.cents, 0.0, places=2)

        # Low B0 (30.87 Hz) slightly flat, and high F6 (1396.9 Hz) slightly sharp
        low_hz = midi_to_hz(23) * (2.0 ** (-15.0 / 1200.0))
        low = match_chromatic(hz=low_hz)
        assert low is not None
        self.assertEqual(low.detected_midi, 23)
        self.assertEqual(low.direction, TunerDirection.flat)
        self.assertAlmostEqual(low.cents, -15.0, places=1)

        hi_hz = midi_to_hz(89) * (2.0 ** (12.0 / 1200.0))
        hi = match_chromatic(hz=hi_hz)
        assert hi is not None
        self.assertEqual(hi.detected_midi, 89)
        self.assertEqual(hi.direction, TunerDirection.sharp)
        self.assertAlmostEqual(hi.cents, 12.0, places=1)

        self.assertIsNone(match_chromatic(hz=0.0))
        self.assertIsNone(match_chromatic(hz=math.nan))

    def test_note_naming_conventions(self):
        g = default_preset_for(TunerInstrument.guitar)
        b_string = g.strings[4]
        self.assertEqual(b_string.label(naming=NoteNaming.standard), "B3")
        self.assertEqual(b_string.label(naming=NoteNaming.german), "H3")
        self.assertEqual(b_string.label(naming=NoteNaming.solfege), "Si3")

        eb = preset_by_id("guitar_eb")
        self.assertEqual(eb.strings[4].label(naming=NoteNaming.standard), "Bb3")
        self.assertEqual(eb.strings[4].label(naming=NoteNaming.german), "B3")
        self.assertEqual(eb.strings[4].label(naming=NoteNaming.solfege), "Sib3")

    def test_pitch_math_and_matching(self):
        self.assertAlmostEqual(midi_to_hz(69, a4_hz=442.0), 442.0, places=5)
        self.assertAlmostEqual(hz_to_midi_float(442.0, a4_hz=442.0), 69.0, places=5)

        g = default_preset_for(TunerInstrument.guitar)
        exact = match_preset_string(hz=110.0, preset=g)
        self.assertIsNotNone(exact)
        assert exact is not None
        self.assertEqual(exact.string.index, 1)
        self.assertEqual(exact.direction, TunerDirection.in_tune)
        self.assertTrue(exact.in_tune)

        flat_hz = midi_to_hz(40) * (2.0 ** (-20.0 / 1200.0))
        flat = match_preset_string(hz=flat_hz, preset=g)
        assert flat is not None
        self.assertEqual(flat.string.index, 0)
        self.assertEqual(flat.direction, TunerDirection.flat)
        self.assertAlmostEqual(flat.cents, -20.0, places=1)

        locked = match_preset_string(hz=110.0, preset=g, locked_index=0)
        assert locked is not None
        self.assertEqual(locked.string.index, 0)
        self.assertEqual(locked.direction, TunerDirection.sharp)
        self.assertEqual(locked.gauge_cents, 50.0)

        self.assertIsNone(match_preset_string(hz=0.0, preset=g))
        self.assertIsNone(match_preset_string(hz=math.nan, preset=g))

    def test_detection_range_and_stabilizer(self):
        guitar = default_preset_for(TunerInstrument.guitar)
        lo, hi = tuner_detection_range(guitar)
        self.assertAlmostEqual(lo, 61.74, delta=0.2)
        self.assertAlmostEqual(hi, 440.0, delta=0.2)

        uke = default_preset_for(TunerInstrument.ukulele)
        ulo, uhi = tuner_detection_range(uke)
        self.assertAlmostEqual(ulo, 196.0, delta=0.3)
        self.assertAlmostEqual(uhi, 587.33, delta=0.3)

        self.assertEqual(tuner_detection_range(guitar, chromatic=True), (ENGINE_MIN_TUNER_HZ, ENGINE_MAX_TUNER_HZ))

        stab = TunerStabilizer()
        # Out-of-band 50 Hz hum ignored in Auto mode.
        self.assertIsNone(stab.update(hz=50.0, rms=0.05, clarity=0.9, preset=guitar))

        # High E4 (index 5) locked immediately.
        m1 = stab.update(hz=329.63, rms=0.08, clarity=0.92, preset=guitar)
        assert m1 is not None
        self.assertEqual(m1.string.index, 5)
        self.assertTrue(m1.in_tune)

        # Sympathetic E2 glitch (2400c jump) does not hijack E4.
        self.assertEqual(stab.update(hz=82.41, rms=0.07, clarity=0.90, preset=guitar).string.index, 5)
        self.assertEqual(stab.update(hz=82.41, rms=0.07, clarity=0.90, preset=guitar).string.index, 5)
        self.assertEqual(stab.update(hz=329.50, rms=0.06, clarity=0.91, preset=guitar).string.index, 5)

        # Brief unvoiced dropout holds E4 instead of flickering off.
        d1 = stab.update(hz=None, rms=0.01, clarity=0.40, preset=guitar)
        assert d1 is not None
        self.assertEqual(d1.string.index, 5)
        self.assertTrue(stab.is_holding_dropout)

        # Switching to G3 (index 3) confirms in 2 frames.
        self.assertEqual(stab.update(hz=196.0, rms=0.14, clarity=0.94, preset=guitar).string.index, 5)
        s2 = stab.update(hz=196.0, rms=0.14, clarity=0.95, preset=guitar)
        assert s2 is not None
        self.assertEqual(s2.string.index, 3)
        self.assertFalse(stab.is_holding_dropout)

        # Extended silence returns to idle.
        for _ in range(4):
            self.assertIsNotNone(stab.update(hz=None, rms=0.0, clarity=0.0, preset=guitar))
        self.assertIsNone(stab.update(hz=None, rms=0.0, clarity=0.0, preset=guitar))

    def test_downbeat_phase(self):
        beats = [0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 4.5]
        self.assertEqual(downbeat_phase(beats, [1.0, 3.0]), 1)
        self.assertEqual(downbeat_phase(beats, [1.51, 3.49]), 2)
        self.assertEqual(downbeat_phase(beats, []), 0)
        self.assertEqual(downbeat_phase([], [1.0]), 0)

    def test_settings_defaults_and_validation(self):
        self.assertIs(SETTING_DEFAULTS["timeline_beat"], True)
        self.assertEqual(SETTING_DEFAULTS["tuner_instrument"], "guitar")
        self.assertEqual(SETTING_DEFAULTS["tuner_a4_hz"], 440)
        self.assertTrue(SettingsStore.valid("timeline_beat", True))
        self.assertTrue(SettingsStore.valid("tuner_instrument", "violin"))
        self.assertTrue(SettingsStore.valid("tuner_instrument", "ukulele"))
        self.assertFalse(SettingsStore.valid("tuner_instrument", "banjo"))
        self.assertTrue(SettingsStore.valid("tuner_a4_hz", 442))
        self.assertFalse(SettingsStore.valid("tuner_a4_hz", 400))
        self.assertTrue(SettingsStore.valid("tuner_preset", "bass_standard_5"))
        s = Settings.from_json({"timeline_beat": True, "tuner_instrument": "bass", "tuner_a4_hz": 442})
        self.assertTrue(s.timeline_beat)
        self.assertEqual(s.tuner_instrument, "bass")
        self.assertEqual(s.tuner_a4_hz, 442)

    def test_protocol_events_and_fake_engine_tuner(self):
        ev = parse_event({"event": "tuner", "hz": 110.0, "midi": 45, "cents": -1.2, "clarity": 0.95, "rms": 0.12})
        self.assertIsInstance(ev, TunerEvent)
        assert isinstance(ev, TunerEvent)
        self.assertTrue(ev.voiced)
        self.assertEqual(ev.midi, 45)

        unvoiced = parse_event({"event": "tuner", "hz": None, "midi": None, "cents": None, "clarity": 0.0, "rms": 0.0})
        self.assertIsInstance(unvoiced, TunerEvent)
        assert isinstance(unvoiced, TunerEvent)
        self.assertFalse(unvoiced.voiced)

        stopped = parse_event({"event": "tuner_stopped", "reason": "source_ended"})
        self.assertEqual(stopped, TunerStoppedEvent("source_ended"))

        eng = FakeEngine()
        eng.tuner_start(a4_hz=442.0)
        self.assertTrue(eng.tuning)
        with self.assertRaises(EngineError) as ctx:
            eng.tuner_start()
        self.assertEqual(ctx.exception.code, "busy")
        with self.assertRaises(EngineError) as ctx2:
            eng.capture_start(dest_dir="/tmp")
        self.assertEqual(ctx2.exception.code, "busy")
        eng.play_tone(hz=82.41, instrument="guitar", duration=2.0)
        self.assertEqual(eng.playing_tone_hz, 82.41)
        eng.stop_tone()
        self.assertIsNone(eng.playing_tone_hz)
        eng.tuner_stop()
        self.assertFalse(eng.tuning)


if __name__ == "__main__":
    unittest.main()
