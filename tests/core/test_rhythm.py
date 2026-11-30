"""Comprehensive unit tests for v1.6.0 core features: TimeSignature, downbeat_phase_from_chords,
ChordPro {time:}, PracticeState.time_signature, chords.rhythm (presets, extraction, library,
curated packs, JSON import/export, SSRF-protected HTTPS fetch), FakeEngine/protocol rhythm
commands & events, and Ask AI rhythm preset parsing.
"""

from __future__ import annotations

import http.server
import json
import math
import os
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from chords.ai.prompts import (
    GUITAR_COACH_RHYTHM_SCHEMA,
    GUITAR_COACH_SCHEMA,
    ChordsAi,
    build_guitar_coach_prompt,
    parse_guitar_coach_answer,
)
from chords.band import BandAnalysis, DrumHit, DrumKind
from chords.engine import (
    EngineError,
    EngineProtocol,
    FakeEngine,
    RHYTHM_KITS,
    RhythmStoppedEvent,
    RhythmTickEvent,
    parse_event,
    rhythm_preview_hit_params,
    rhythm_start_params,
    rhythm_update_params,
)
from chords.formats import ChordPro, ChordsOverLyrics, SheetFormat, detect_format
from chords.library import PracticeState
from chords.paths import ChordsPaths, rhythms_dir
from chords.rhythm import (
    BUILT_IN_RHYTHM_PRESETS,
    CURATED_WEB_RHYTHM_PACKS,
    MAX_BEATS_PER_BAR,
    MAX_RHYTHM_BARS,
    MAX_RHYTHM_BPM,
    MAX_RHYTHM_DOWNLOAD_BYTES,
    MAX_RHYTHM_IMPORT_PRESETS,
    MAX_RHYTHM_SWING,
    MAX_SUBDIVISION,
    MIN_BEATS_PER_BAR,
    MIN_RHYTHM_BARS,
    MIN_RHYTHM_BPM,
    MIN_RHYTHM_SWING,
    MIN_SUBDIVISION,
    RhythmError,
    RhythmKit,
    RhythmLibrary,
    RhythmPreset,
    RhythmSource,
    RhythmStep,
    StrumStroke,
    export_pack_json,
    export_preset_json,
    extract_rhythm_preset,
    fetch_rhythm_presets_from_url,
    parse_rhythm_import_json,
)
from chords.song import AnalysisResult, Song, TimedChord, TimeSignature, downbeat_phase_from_chords
from chords.theory import MusicalKey


class TimeSignatureAndMeterTests(unittest.TestCase):
    def test_time_signature_basics_and_presets(self):
        ts = TimeSignature(5, 4)
        self.assertEqual(ts.label, "5/4")
        self.assertEqual(str(ts), "5/4")
        self.assertEqual(ts.secondary_accent_beat, 4)
        self.assertEqual(TimeSignature(4, 4).secondary_accent_beat, 3)
        self.assertEqual(TimeSignature(6, 8).secondary_accent_beat, 4)
        self.assertEqual(TimeSignature(7, 8).secondary_accent_beat, 5)
        self.assertEqual(TimeSignature(12, 8).secondary_accent_beat, 7)
        self.assertIsNone(TimeSignature(3, 4).secondary_accent_beat)
        self.assertIsNone(TimeSignature(2, 4).secondary_accent_beat)

        self.assertEqual(TimeSignature.COMMON, TimeSignature(4, 4))
        self.assertIn(TimeSignature(5, 4), TimeSignature.PRESETS)
        self.assertIn(TimeSignature(7, 8), TimeSignature.PRESETS)
        self.assertIn(TimeSignature(12, 8), TimeSignature.PRESETS)

        self.assertEqual(TimeSignature.from_dict(ts.to_dict()), ts)
        self.assertEqual(TimeSignature.try_parse(" 5 / 4 "), ts)
        self.assertEqual(TimeSignature.try_parse({"beats_per_bar": 6, "beat_unit": 8}), TimeSignature(6, 8))
        self.assertEqual(TimeSignature.try_parse(ts), ts)

        for bad in ("1/4", "13/4", "4/2", "4/16", "foo", "", None, 44, {"beats_per_bar": 5, "beat_unit": 2}):
            self.assertIsNone(TimeSignature.try_parse(bad), msg=f"expected None for {bad!r}")

        with self.assertRaises(ValueError):
            TimeSignature(1, 4)
        with self.assertRaises(ValueError):
            TimeSignature(13, 4)
        with self.assertRaises(ValueError):
            TimeSignature(4, 16)
        with self.assertRaises(ValueError):
            TimeSignature(True, 4)  # type: ignore[arg-type]

    def test_analysis_and_song_time_signature_round_trip_and_compat(self):
        # Backward compatibility: legacy analysis JSON without time_signature
        legacy = AnalysisResult.from_json({
            "tempo_bpm": 120.0,
            "beats": [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5],
            "downbeats": [],
            "chords": [],
        })
        self.assertIsNone(legacy.time_signature)
        self.assertEqual(legacy.effective_time_signature, TimeSignature(4, 4))

        # Inferred 5/4 from downbeat spacing when time_signature is absent
        beats_5 = [i * 0.5 for i in range(16)]
        inferred = AnalysisResult(tempo_bpm=120.0, beats=beats_5, downbeats=[0.0, 2.5, 5.0, 7.5])
        self.assertIsNone(inferred.time_signature)
        self.assertEqual(inferred.effective_time_signature, TimeSignature(5, 4))

        # Explicit time_signature round-trip
        explicit = AnalysisResult(tempo_bpm=170.0, time_signature=TimeSignature(5, 4))
        j = explicit.to_json()
        self.assertEqual(j["time_signature"], "5/4")
        self.assertEqual(AnalysisResult.from_json(j), explicit)
        cleared = explicit.copy_with(clear_time_signature=True)
        self.assertIsNone(cleared.time_signature)

        # Song.time_signature round-trip, transpose preservation, copy_with
        song = Song(title="Take Five", key=MusicalKey.parse("Ebm"), tempo=170.0, time_signature=TimeSignature(5, 4))
        sj = song.to_json()
        self.assertEqual(sj["time_signature"], "5/4")
        self.assertEqual(Song.from_json(sj), song)
        self.assertEqual(song.transpose(2).time_signature, TimeSignature(5, 4))
        self.assertIsNone(song.copy_with(clear_time_signature=True).time_signature)

        # Legacy Song JSON without time_signature
        legacy_song = Song.from_json({"title": "Old", "artist": "", "capo": 0, "sections": []})
        self.assertIsNone(legacy_song.time_signature)

    def test_downbeat_phase_from_chords(self):
        # Asymmetric 5/4 Take Five vamp shifted by phase 2 (Ebm x3 beats, Bbm7 x2 beats)
        bp = 60.0 / 170.0
        beats = [i * bp for i in range(5 * 6 + 3)]
        chords = []
        for bar in range(5):
            b0 = 2 + bar * 5
            chords.append(TimedChord(start=beats[b0], end=beats[b0 + 3], label="Ebm"))
            chords.append(TimedChord(start=beats[b0 + 3], end=beats[b0 + 5], label="Bbm7"))
        self.assertEqual(downbeat_phase_from_chords(beats, chords, 5, key=MusicalKey.parse("Ebm")), 2)
        self.assertEqual(downbeat_phase_from_chords(beats, chords, 5), 2)
        self.assertEqual(downbeat_phase_from_chords([], chords, 5), 0)
        self.assertEqual(downbeat_phase_from_chords(beats, [], 5), 0)

    def test_chordpro_and_plain_text_time_signature(self):
        src = "{title: Take Five}\n{artist: Dave Brubeck}\n{key: Ebm}\n{tempo: 170}\n{time: 5/4}\n\n[Ebm]One two three [Bbm7]four five\n"
        self.assertEqual(detect_format("{time: 5/4}\nHello"), SheetFormat.chord_pro)
        parsed = ChordPro.parse(src)
        self.assertEqual(parsed.time_signature, TimeSignature(5, 4))
        written = ChordPro.write(parsed)
        self.assertIn("{time: 5/4}", written)
        self.assertEqual(ChordPro.parse(written).time_signature, TimeSignature(5, 4))

        # {time_signature: ...} alias
        self.assertEqual(ChordPro.parse("{time_signature: 7/8}\n[Am]dance").time_signature, TimeSignature(7, 8))

        # ChordsOverLyrics Time: 5/4 header
        plain = "Title: Take Five\nTime: 5/4\nTempo: 170\n\nEbm          Bbm7\nOne two three four five\n"
        parsed_plain = ChordsOverLyrics.parse(plain)
        self.assertEqual(parsed_plain.title, "Take Five")
        self.assertEqual(parsed_plain.time_signature, TimeSignature(5, 4))
        self.assertEqual(parsed_plain.tempo, 170.0)

    def test_practice_state_time_signature(self):
        # Legacy practice.json without time_signature
        legacy = PracticeState.from_json({"speed": 0.8, "progress": 0.2})
        self.assertIsNone(legacy.time_signature)
        self.assertNotIn("time_signature", legacy.to_json())

        # Set and round-trip
        st = legacy.copy_with(time_signature="5/4")
        self.assertEqual(st.time_signature, "5/4")
        self.assertEqual(st.parsed_time_signature, TimeSignature(5, 4))
        j = st.to_json()
        self.assertEqual(j["time_signature"], "5/4")
        self.assertEqual(PracticeState.from_json(j), st)

        # Accepts TimeSignature instance too and normalizes to label
        st2 = PracticeState(time_signature=TimeSignature(6, 8))  # type: ignore[arg-type]
        self.assertEqual(st2.time_signature, "6/8")

        # Invalid value ignored safely on load & copy_with
        bad = PracticeState.from_json({"speed": 1.0, "time_signature": "99/3"})
        self.assertIsNone(bad.time_signature)
        self.assertEqual(st.copy_with(time_signature="invalid").time_signature, "5/4")
        self.assertIsNone(st.copy_with(clear_time_signature=True).time_signature)


class RhythmEnumsAndModelTests(unittest.TestCase):
    def test_enums_parse_wire_values_safely(self):
        for s in RhythmSource:
            self.assertIs(RhythmSource.try_parse(s.id), s)
            self.assertIs(RhythmSource.try_parse(s.id.upper()), s)
        self.assertIs(RhythmSource.BUILT_IN, RhythmSource.BUILTIN)
        self.assertIs(RhythmSource.try_parse("built_in"), RhythmSource.BUILTIN)
        self.assertIsNone(RhythmSource.try_parse("unknown"))
        self.assertIsNone(RhythmSource.try_parse(123))

        self.assertEqual(StrumStroke.REST.wire, "-")
        self.assertEqual(StrumStroke.DOWN.wire, "D")
        self.assertEqual(StrumStroke.UP.wire, "U")
        self.assertEqual(StrumStroke.MUTE.wire, "X")
        self.assertFalse(StrumStroke.REST.is_audible)
        self.assertTrue(StrumStroke.DOWN.is_audible)
        self.assertTrue(StrumStroke.UP.is_audible)
        self.assertTrue(StrumStroke.MUTE.is_audible)

        for st in StrumStroke:
            self.assertIs(StrumStroke.try_parse(st.wire), st)
        self.assertIs(StrumStroke.try_parse("d"), StrumStroke.DOWN)
        self.assertIs(StrumStroke.try_parse("up"), StrumStroke.UP)
        self.assertIs(StrumStroke.try_parse("x"), StrumStroke.MUTE)
        self.assertIs(StrumStroke.try_parse("-"), StrumStroke.REST)
        self.assertIsNone(StrumStroke.try_parse(""))
        self.assertIsNone(StrumStroke.try_parse("Z"))

    def test_rhythm_step_clamping_and_strict_json(self):
        clamped = RhythmStep(
            strum=StrumStroke.DOWN,
            kick=1.5,
            snare=-0.4,
            hat=math.nan,
            click=0.75,
            accent=True,
        )
        self.assertEqual(clamped.kick, 1.0)
        self.assertEqual(clamped.snare, 0.0)
        self.assertEqual(clamped.hat, 0.0)
        self.assertEqual(clamped.click, 0.75)
        self.assertTrue(clamped.accent)

        rt = RhythmStep.from_json(clamped.to_json())
        self.assertEqual(rt, clamped)
        self.assertEqual(hash(rt), hash(clamped))

        updated = clamped.copy_with(strum=StrumStroke.UP, snare=0.9, accent=False)
        self.assertIs(updated.strum, StrumStroke.UP)
        self.assertEqual(updated.snare, 0.9)
        self.assertFalse(updated.accent)

        for bad in (
            {"strum": "Q"},
            {"kick": 1.2},
            {"snare": -0.1},
            {"hat": math.inf},
            {"click": "loud"},
            {"accent": "yes"},
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                RhythmStep.from_json(bad)

    def test_all_14_builtin_presets_and_musical_signatures(self):
        self.assertEqual(len(BUILT_IN_RHYTHM_PRESETS), 14)
        ids = {p.id for p in BUILT_IN_RHYTHM_PRESETS}
        expected_ids = {
            "builtin_basic_rock",
            "builtin_campfire_folk",
            "builtin_pop_ballad",
            "builtin_blues_shuffle",
            "builtin_take_five_5_4",
            "builtin_jazz_swing",
            "builtin_waltz_3_4",
            "builtin_irish_6_8",
            "builtin_reggae_skank",
            "builtin_bossa_nova",
            "builtin_funk_16th",
            "builtin_country_boom_chick",
            "builtin_balkan_7_8",
            "builtin_acoustic_arpeggio",
        }
        self.assertEqual(ids, expected_ids)

        by_id = {p.id: p for p in BUILT_IN_RHYTHM_PRESETS}
        for preset in BUILT_IN_RHYTHM_PRESETS:
            self.assertIs(preset.source, RhythmSource.BUILTIN)
            self.assertTrue(preset.is_built_in)
            self.assertGreaterEqual(preset.bpm, MIN_RHYTHM_BPM)
            self.assertLessEqual(preset.bpm, MAX_RHYTHM_BPM)
            self.assertGreaterEqual(preset.beats_per_bar, MIN_BEATS_PER_BAR)
            self.assertLessEqual(preset.beats_per_bar, MAX_BEATS_PER_BAR)
            self.assertIn(preset.beat_unit, (4, 8))
            self.assertGreaterEqual(preset.subdivision, MIN_SUBDIVISION)
            self.assertLessEqual(preset.subdivision, MAX_SUBDIVISION)
            self.assertGreaterEqual(preset.swing, MIN_RHYTHM_SWING)
            self.assertLessEqual(preset.swing, MAX_RHYTHM_SWING)
            self.assertGreaterEqual(preset.bars, MIN_RHYTHM_BARS)
            self.assertLessEqual(preset.bars, MAX_RHYTHM_BARS)
            self.assertEqual(len(preset.steps), preset.beats_per_bar * preset.subdivision * preset.bars)
            self.assertEqual(preset.steps_per_bar, preset.beats_per_bar * preset.subdivision)
            self.assertTrue(any(s.strum.is_audible for s in preset.steps), msg=preset.id)
            self.assertTrue(any(s.click > 0 for s in preset.steps), msg=preset.id)
            self.assertEqual(len(preset.to_engine_steps_json()), len(preset.steps))
            self.assertEqual(RhythmPreset.from_json(preset.to_json()), preset, msg=preset.id)

        campfire = by_id["builtin_campfire_folk"]
        self.assertEqual(campfire.time_signature_label, "4/4")
        self.assertEqual(campfire.bpm, 100.0)
        self.assertEqual(campfire.strum_summary, "D - D U - U D U")

        take_five = by_id["builtin_take_five_5_4"]
        self.assertEqual(take_five.time_signature_label, "5/4")
        self.assertEqual(take_five.bpm, 170.0)
        self.assertAlmostEqual(take_five.swing, 0.30, places=3)
        self.assertEqual(len(take_five.steps), 10)
        self.assertTrue(take_five.steps[0].accent)
        self.assertTrue(take_five.steps[6].accent)

        waltz = by_id["builtin_waltz_3_4"]
        self.assertEqual(waltz.time_signature_label, "3/4")
        self.assertEqual(waltz.bpm, 108.0)

        irish = by_id["builtin_irish_6_8"]
        self.assertEqual(irish.time_signature_label, "6/8")
        self.assertEqual(irish.bpm, 138.0)
        self.assertTrue(irish.steps[0].accent)
        self.assertTrue(irish.steps[3].accent)

        balkan = by_id["builtin_balkan_7_8"]
        self.assertEqual(balkan.time_signature_label, "7/8")
        self.assertEqual(balkan.bpm, 156.0)
        self.assertTrue(balkan.steps[0].accent)
        self.assertTrue(balkan.steps[2].accent)
        self.assertTrue(balkan.steps[4].accent)

        reggae = by_id["builtin_reggae_skank"]
        self.assertEqual(reggae.strum_summary, "- U - U - U - U")
        self.assertEqual(reggae.steps[0].kick, 0.0)
        self.assertGreater(reggae.steps[4].kick, 0.8)
        self.assertGreater(reggae.steps[4].snare, 0.8)

        funk = by_id["builtin_funk_16th"]
        self.assertEqual(funk.subdivision, 4)
        self.assertEqual(len(funk.steps), 16)
        self.assertTrue(any(s.strum is StrumStroke.MUTE for s in funk.steps))

        bossa = by_id["builtin_bossa_nova"]
        self.assertEqual(bossa.bars, 2)
        self.assertEqual(len(bossa.steps), 16)
        self.assertIn(" | ", bossa.strum_summary)

        # Smart default percussion kits on the 14 built-in presets
        self.assertEqual(by_id["builtin_basic_rock"].kit, "acoustic")
        self.assertEqual(by_id["builtin_campfire_folk"].kit, "cajon")
        self.assertEqual(by_id["builtin_pop_ballad"].kit, "acoustic")
        self.assertEqual(by_id["builtin_blues_shuffle"].kit, "acoustic")
        self.assertEqual(by_id["builtin_take_five_5_4"].kit, "jazz")
        self.assertEqual(by_id["builtin_jazz_swing"].kit, "jazz")
        self.assertEqual(by_id["builtin_waltz_3_4"].kit, "acoustic")
        self.assertEqual(by_id["builtin_irish_6_8"].kit, "acoustic")
        self.assertEqual(by_id["builtin_reggae_skank"].kit, "latin")
        self.assertEqual(by_id["builtin_bossa_nova"].kit, "latin")
        self.assertEqual(by_id["builtin_funk_16th"].kit, "electronic")
        self.assertEqual(by_id["builtin_country_boom_chick"].kit, "cajon")
        self.assertEqual(by_id["builtin_balkan_7_8"].kit, "darbuka")
        self.assertEqual(by_id["builtin_acoustic_arpeggio"].kit, "cajon")

    def test_rhythm_kit_enum_and_preset_json_round_trip(self):
        expected = (
            "acoustic", "cajon", "latin", "jazz", "electronic", "woodblock",
            "tabla", "djembe", "darbuka", "taiko",
        )
        self.assertEqual(RHYTHM_KITS, expected)
        self.assertEqual(tuple(k.value for k in RhythmKit), expected)
        for k in RhythmKit:
            self.assertIs(RhythmKit.parse(k.value), k)
            self.assertIs(RhythmKit.parse(f"  {k.value.upper()}  "), k)
            self.assertIs(RhythmKit.parse(k), k)
            self.assertIs(RhythmKit.try_parse(k.value), k)
        for fallback in (None, "", "unknown", "kazoo", 123):
            self.assertIs(RhythmKit.parse(fallback), RhythmKit.ACOUSTIC)
            self.assertIsNone(RhythmKit.try_parse(fallback))

        base = BUILT_IN_RHYTHM_PRESETS[0]
        for kit_name in ("woodblock", "tabla", "djembe", "darbuka", "taiko"):
            preset_k = base.copy_with(kit=kit_name)
            self.assertEqual(preset_k.kit, kit_name)
            j = preset_k.to_json()
            self.assertEqual(j["kit"], kit_name)
            self.assertEqual(RhythmPreset.from_json(j), preset_k)

        wood = base.copy_with(kit="woodblock")
        j = wood.to_json()

        # Backward compatibility: legacy .rhythm.json without "kit" defaults to "acoustic"
        legacy = dict(j)
        legacy.pop("kit")
        self.assertEqual(RhythmPreset.from_json(legacy).kit, "acoustic")
        # Unknown kit string falls back safely to "acoustic"
        unknown_kit = dict(j, kit="future_synth")
        self.assertEqual(RhythmPreset.from_json(unknown_kit).kit, "acoustic")
        # Non-string kit is rejected
        with self.assertRaises(ValueError):
            RhythmPreset.from_json(dict(j, kit=42))

    def test_curated_web_packs_valid(self):
        self.assertGreaterEqual(len(CURATED_WEB_RHYTHM_PACKS), 4)
        for pack in CURATED_WEB_RHYTHM_PACKS:
            self.assertTrue(pack.url.startswith("https://"))
            self.assertTrue(pack.preview_presets)
            for preset in pack.preview_presets:
                self.assertEqual(len(preset.steps), preset.beats_per_bar * preset.subdivision * preset.bars)
                self.assertEqual(RhythmPreset.from_json(preset.to_json()), preset)

    def test_preset_json_validation_rejects_bad_values(self):
        base = BUILT_IN_RHYTHM_PRESETS[0].to_json()
        bad_overrides = [
            {"version": 2},
            {"id": ""},
            {"name": "   "},
            {"source": "mars"},
            {"bpm": 29},
            {"bpm": 241},
            {"bpm": math.nan},
            {"beats_per_bar": 1},
            {"beats_per_bar": 13},
            {"beat_unit": 2},
            {"beat_unit": 16},
            {"subdivision": 0},
            {"subdivision": 5},
            {"swing": -0.05},
            {"swing": 0.55},
            {"bars": 0},
            {"bars": 5},
            {"steps": []},
        ]
        for patch in bad_overrides:
            payload = dict(base)
            payload.update(patch)
            with self.assertRaises(ValueError, msg=f"expected ValueError for {patch!r}"):
                RhythmPreset.from_json(payload)


class RhythmLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="omarchy_rhythm_test_")
        self.paths = ChordsPaths(
            home=self.tmp.name,
            config=os.path.join(self.tmp.name, "config"),
            data=os.path.join(self.tmp.name, "data"),
        )
        self.now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        self.lib = RhythmLibrary(self.paths.rhythms_dir, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_custom(self, pid="custom_groove_1", name="My Custom Groove", style="rock", source=RhythmSource.CUSTOM):
        return BUILT_IN_RHYTHM_PRESETS[0].copy_with(id=pid, name=name, style=style, source=source)

    def test_paths_rhythms_dir_and_builtins(self):
        self.assertEqual(self.paths.rhythms_dir, os.path.join(self.paths.data, "rhythms"))
        rdir = rhythms_dir(self.paths.data)
        self.assertEqual(rdir, Path(self.paths.rhythms_dir))
        self.assertEqual(stat.S_IMODE(os.lstat(rdir).st_mode), 0o700)

        self.assertEqual(len(self.lib.all()), 14)
        take_five = self.lib.by_id("builtin_take_five_5_4")
        self.assertIsNotNone(take_five)
        assert take_five is not None
        self.assertEqual(take_five.beats_per_bar, 5)

    def test_crud_permissions_trash_and_undo(self):
        saved = self.lib.save(self._make_custom())
        self.assertEqual(saved.id, "custom_groove_1")
        self.assertEqual(saved.added_at, self.now)

        pfile = os.path.join(self.paths.rhythms_dir, "custom_groove_1.json")
        self.assertTrue(os.path.isfile(pfile))
        self.assertEqual(stat.S_IMODE(os.lstat(self.paths.rhythms_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(pfile).st_mode), 0o600)

        # Reload from disk
        lib2 = RhythmLibrary(self.paths.rhythms_dir, clock=lambda: self.now)
        self.assertEqual(lib2.get("custom_groove_1"), saved)
        self.assertEqual(len(lib2.list()), 15)
        self.assertEqual(len(lib2.list(include_built_ins=False)), 1)

        # Built-ins are read-only
        with self.assertRaises(RhythmError) as ctx:
            self.lib.save(BUILT_IN_RHYTHM_PRESETS[0])
        self.assertEqual(ctx.exception.code, "builtin_readonly")
        with self.assertRaises(RhythmError) as ctx2:
            self.lib.delete("builtin_basic_rock")
        self.assertEqual(ctx2.exception.code, "builtin_readonly")

        # Soft-delete -> .trash/
        self.lib.delete("custom_groove_1")
        self.assertIsNone(self.lib.get("custom_groove_1"))
        self.assertEqual([p.id for p in self.lib.list_trash()], ["custom_groove_1"])

        # Restore via undo_delete()
        restored = self.lib.undo_delete("custom_groove_1")
        self.assertEqual(restored, saved)
        self.assertEqual(self.lib.get("custom_groove_1"), saved)
        self.assertEqual(self.lib.list_trash(), [])

        # Delete & empty_trash
        self.lib.delete("custom_groove_1")
        self.lib.empty_trash()
        self.assertEqual(self.lib.list_trash(), [])

    def test_favourites_and_last_played_persistence(self):
        custom = self.lib.save(self._make_custom(pid="my_jazz", name="Club Swing", style="jazz"))
        fav_bi = self.lib.toggle_favourite("builtin_take_five_5_4")
        self.assertTrue(fav_bi.favourite)
        self.assertTrue(os.path.isfile(self.lib.favourites_file))

        fav_user = self.lib.toggle_favourite(custom.id)
        self.assertTrue(fav_user.favourite)

        self.now = self.now + timedelta(minutes=5)
        played_bi = self.lib.touch_played("builtin_take_five_5_4")
        played_user = self.lib.touch_played(custom.id)
        self.assertEqual(played_bi.last_played_at, self.now)
        self.assertEqual(played_user.last_played_at, self.now)

        reloaded = RhythmLibrary(self.paths.rhythms_dir)
        self.assertEqual({p.id for p in reloaded.list(favourite_only=True)}, {"builtin_take_five_5_4", custom.id})
        self.assertEqual(reloaded.get("builtin_take_five_5_4").last_played_at, self.now)
        self.assertEqual(reloaded.get(custom.id).last_played_at, self.now)

        unfav = reloaded.toggle_favourite("builtin_take_five_5_4")
        self.assertFalse(unfav.favourite)
        self.assertEqual([p.id for p in reloaded.list(favourite_only=True)], [custom.id])

    def test_filters_and_import_presets(self):
        self.lib.save(self._make_custom(pid="song_extract_1", name="Wonder Groove", style="rock", source=RhythmSource.SONG))
        self.lib.toggle_favourite("builtin_balkan_7_8")

        self.assertEqual([p.id for p in self.lib.list(search="take five")], ["builtin_take_five_5_4"])
        self.assertEqual([p.id for p in self.lib.list(search="7/8")], ["builtin_balkan_7_8"])
        self.assertEqual({p.id for p in self.lib.list(style="jazz")}, {"builtin_take_five_5_4", "builtin_jazz_swing"})
        self.assertEqual([p.id for p in self.lib.list(source=RhythmSource.SONG)], ["song_extract_1"])
        self.assertEqual([p.id for p in self.lib.list(beats_per_bar=5)], ["builtin_take_five_5_4"])
        self.assertEqual([p.id for p in self.lib.list(favourite_only=True)], ["builtin_balkan_7_8"])

        imported = self.lib.import_presets(CURATED_WEB_RHYTHM_PACKS[0].preview_presets)
        self.assertEqual(len(imported), 3)
        for p in imported:
            self.assertIsNotNone(self.lib.get(p.id))


class RhythmExtractionTests(unittest.TestCase):
    def test_extracts_take_five_5_4_and_swung_drums(self):
        bpm = 170.0
        bp = 60.0 / bpm
        bars = 12
        beats = [i * bp for i in range(bars * 5 + 1)]
        chords = []
        drums = []
        for bar in range(bars):
            b0 = bar * 5
            chords.append(TimedChord(start=beats[b0], end=beats[b0 + 3], label="Ebm"))
            chords.append(TimedChord(start=beats[b0 + 3], end=beats[b0 + 5], label="Bbm7"))
            drums.append(DrumHit(time=beats[b0], kind=DrumKind.kick, velocity=0.92))
            drums.append(DrumHit(time=beats[b0 + 3], kind=DrumKind.kick, velocity=0.85))
            drums.append(DrumHit(time=beats[b0 + 1], kind=DrumKind.snare, velocity=0.80))
            drums.append(DrumHit(time=beats[b0 + 4], kind=DrumKind.snare, velocity=0.84))
            drums.append(DrumHit(time=beats[b0], kind=DrumKind.hat, velocity=0.88))
            drums.append(DrumHit(time=beats[b0 + 1], kind=DrumKind.hat, velocity=0.82))
            drums.append(DrumHit(time=beats[b0 + 1] + bp * 0.66, kind=DrumKind.hat, velocity=0.65))
            drums.append(DrumHit(time=beats[b0 + 2], kind=DrumKind.hat, velocity=0.78))
            drums.append(DrumHit(time=beats[b0 + 3], kind=DrumKind.hat, velocity=0.86))
            drums.append(DrumHit(time=beats[b0 + 3] + bp * 0.66, kind=DrumKind.hat, velocity=0.66))
            drums.append(DrumHit(time=beats[b0 + 4], kind=DrumKind.hat, velocity=0.76))

        analysis = AnalysisResult(
            tempo_bpm=bpm,
            beats=beats,
            chords=chords,
            band=BandAnalysis(is_band=True, instruments=("drums", "piano"), drums=drums),
        )
        preset = extract_rhythm_preset(title="Take Five", analysis=analysis, song_id="take-five-id", style="jazz")

        self.assertIs(preset.source, RhythmSource.SONG)
        self.assertEqual(preset.source_song_id, "take-five-id")
        self.assertEqual(preset.beats_per_bar, 5)
        self.assertEqual(preset.beat_unit, 4)
        self.assertEqual(preset.time_signature_label, "5/4")
        self.assertAlmostEqual(preset.bpm, 170.0, delta=1.0)
        self.assertTrue(0.24 <= preset.swing <= 0.38)
        self.assertEqual(len(preset.steps), 10)
        self.assertGreater(preset.steps[0].kick, 0.6)
        self.assertGreater(preset.steps[6].kick, 0.5)
        self.assertGreater(preset.steps[2].snare, 0.5)
        self.assertGreater(preset.steps[8].snare, 0.5)
        self.assertTrue(preset.steps[0].accent)
        self.assertTrue(preset.steps[6].accent)

    def test_extracts_3_4_waltz(self):
        bpm = 108.0
        bp = 60.0 / bpm
        bars = 12
        beats = [i * bp for i in range(bars * 3 + 1)]
        prog = ["G", "D", "Em", "C"]
        chords = []
        drums = []
        for bar in range(bars):
            b0 = bar * 3
            chords.append(TimedChord(start=beats[b0], end=beats[b0 + 3], label=prog[bar % 4]))
            drums.append(DrumHit(time=beats[b0], kind=DrumKind.kick, velocity=0.95))
            drums.append(DrumHit(time=beats[b0 + 1], kind=DrumKind.snare, velocity=0.70))
            drums.append(DrumHit(time=beats[b0 + 2], kind=DrumKind.snare, velocity=0.65))
            drums.append(DrumHit(time=beats[b0], kind=DrumKind.hat, velocity=0.70))
            drums.append(DrumHit(time=beats[b0 + 1], kind=DrumKind.hat, velocity=0.55))
            drums.append(DrumHit(time=beats[b0 + 2], kind=DrumKind.hat, velocity=0.55))

        analysis = AnalysisResult(tempo_bpm=bpm, beats=beats, chords=chords, band=BandAnalysis(is_band=True, drums=drums))
        preset = extract_rhythm_preset(title="Morning Waltz", analysis=analysis, style="folk")
        self.assertEqual(preset.time_signature_label, "3/4")
        self.assertEqual(preset.swing, 0.0)
        self.assertEqual(len(preset.steps), 6)
        self.assertGreater(preset.steps[0].kick, 0.7)
        self.assertGreater(preset.steps[2].snare, 0.4)
        self.assertGreater(preset.steps[4].snare, 0.4)

    def test_extracts_4_4_rock_and_drumless_with_override_meter(self):
        bpm = 96.0
        bp = 60.0 / bpm
        bars = 8
        beats = [i * bp for i in range(bars * 4 + 1)]
        prog = ["C", "G", "Am", "F"]
        chords = [TimedChord(start=beats[bar * 4], end=beats[(bar + 1) * 4], label=prog[bar % 4]) for bar in range(bars)]
        analysis = AnalysisResult(tempo_bpm=bpm, beats=beats, chords=chords)

        song = Song(title="Acoustic Ballad")
        preset = extract_rhythm_preset(song, analysis, existing_strum="D - D U - U D U")
        self.assertEqual(preset.time_signature_label, "4/4")
        self.assertAlmostEqual(preset.bpm, 96.0, delta=0.5)
        self.assertEqual(preset.strum_summary, "D - D U - U D U")
        self.assertGreater(preset.steps[0].kick, 0.5)
        self.assertGreater(preset.steps[2].snare, 0.4)
        self.assertIn("acoustic", preset.tags)

        overridden = extract_rhythm_preset(song, analysis, override_meter=TimeSignature(6, 8), tempo_factor=0.5)
        self.assertEqual(overridden.time_signature_label, "6/8")
        self.assertAlmostEqual(overridden.bpm, 48.0, delta=0.5)
        self.assertEqual(len(overridden.steps), 6)


class RhythmImportExportAndFetchTests(unittest.TestCase):
    def test_import_export_round_trip_and_caps(self):
        rock = BUILT_IN_RHYTHM_PRESETS[0]
        single_raw = export_preset_json(rock)
        imported_single = parse_rhythm_import_json(single_raw, default_source=RhythmSource.FILE)
        self.assertEqual(len(imported_single), 1)
        self.assertNotEqual(imported_single[0].id, rock.id)
        self.assertIs(imported_single[0].source, RhythmSource.FILE)
        self.assertEqual(imported_single[0].name, rock.name)
        self.assertEqual(imported_single[0].steps, rock.steps)

        pack_raw = export_pack_json("Starter Duo", BUILT_IN_RHYTHM_PRESETS[:2])
        imported_pack = parse_rhythm_import_json(
            pack_raw,
            default_source=RhythmSource.WEB,
            source_url="https://maprisma.com/chords/rhythms/demo.json",
        )
        self.assertEqual(len(imported_pack), 2)
        self.assertEqual(len({p.id for p in imported_pack}), 2)
        for p in imported_pack:
            self.assertIs(p.source, RhythmSource.WEB)
            self.assertEqual(p.source_url, "https://maprisma.com/chords/rhythms/demo.json")
            self.assertFalse(p.id.startswith("builtin_"))

        # Cap at 100 presets
        tiny_step = {"strum": "D", "kick": 1, "snare": 0, "hat": 0, "click": 1, "accent": True}
        tiny_preset = {
            "id": "x", "name": "Tiny", "bpm": 100, "beats_per_bar": 2, "beat_unit": 4,
            "subdivision": 1, "bars": 1, "steps": [tiny_step, tiny_step],
        }
        big_pack = json.dumps({"version": 1, "pack": "105 Grooves", "presets": [tiny_preset] * 105})
        imported_big = parse_rhythm_import_json(big_pack)
        self.assertEqual(len(imported_big), MAX_RHYTHM_IMPORT_PRESETS)
        self.assertEqual(len({p.id for p in imported_big}), MAX_RHYTHM_IMPORT_PRESETS)

        # Oversized & malformed payloads rejected
        oversized = '{"name":"x","pad":"' + ("a" * (MAX_RHYTHM_DOWNLOAD_BYTES + 100)) + '"}'
        for bad in (
            oversized,
            "",
            "[]",
            '{"version": 2, "presets": []}',
            '{"version": 1, "presets": []}',
            '{"name":"Bad","bpm":999,"beats_per_bar":4,"subdivision":2,"steps":[]}',
        ):
            with self.assertRaises(ValueError):
                parse_rhythm_import_json(bad)

    def test_ssrf_blocking_initial_urls(self):
        invalid_urls = [
            "http://example.com/pack.json",
            "file:///etc/passwd",
            "https://user:pass@example.com/pack.json",
        ]
        for u in invalid_urls:
            with self.assertRaises(RhythmError, msg=u) as ctx:
                fetch_rhythm_presets_from_url(u)
            self.assertEqual(ctx.exception.code, "invalid_url", msg=u)

        blocked_hosts = [
            "https://127.0.0.1/pack.json",
            "https://localhost/pack.json",
            "https://sub.localhost/pack.json",
            "https://printer.local/pack.json",
            "https://meta.internal/pack.json",
            "https://10.0.0.5/pack.json",
            "https://172.16.0.1/pack.json",
            "https://192.168.1.10/pack.json",
            "https://169.254.169.254/latest/meta-data",
            "https://100.64.0.1/pack.json",
            "https://0.0.0.0/pack.json",
            "https://224.0.0.1/pack.json",
            "https://[::1]/pack.json",
            "https://[fe80::1]/pack.json",
            "https://[fc00::1]/pack.json",
            "https://[::ffff:127.0.0.1]/pack.json",
        ]
        for u in blocked_hosts:
            with self.assertRaises(RhythmError, msg=u) as ctx:
                fetch_rhythm_presets_from_url(u)
            self.assertEqual(ctx.exception.code, "blocked_host", msg=u)

    def test_fetch_local_http_server_redirects_ssrf_and_streaming_cap(self):
        valid_pack = export_pack_json("Local Pack", BUILT_IN_RHYTHM_PRESETS[:2]).encode("utf-8")
        valid_single = export_preset_json(BUILT_IN_RHYTHM_PRESETS[4]).encode("utf-8")  # Take Five 5/4
        huge_chunks_sent = [0]

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path == "/pack.json":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(valid_pack)))
                    self.end_headers()
                    self.wfile.write(valid_pack)
                elif self.path == "/single.json":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(valid_single)))
                    self.end_headers()
                    self.wfile.write(valid_single)
                elif self.path == "/redirect-ok":
                    self.send_response(302)
                    self.send_header("Location", "/single.json")
                    self.end_headers()
                elif self.path == "/redirect-ssrf":
                    self.send_response(302)
                    self.send_header("Location", "https://169.254.169.254/latest/meta-data")
                    self.end_headers()
                elif self.path == "/redirect-loop":
                    self.send_response(302)
                    self.send_header("Location", "/redirect-loop")
                    self.end_headers()
                elif self.path == "/huge-stream":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    chunk = b" " * 4096
                    for _ in range(100):
                        try:
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                            self.wfile.flush()
                            huge_chunks_sent[0] += 1
                        except OSError:
                            break
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        pass
                elif self.path == "/bad-json":
                    body = b"{not valid json"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/bad-utf8":
                    body = b"\xff\xfe\xfd"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"

            # Blocked without allow_loopback_for_test
            with self.assertRaises(RhythmError) as ctx:
                fetch_rhythm_presets_from_url(f"{base}/pack.json")
            self.assertEqual(ctx.exception.code, "invalid_url")

            # Valid pack download
            pack = fetch_rhythm_presets_from_url(f"{base}/pack.json", allow_loopback_for_test=True)
            self.assertEqual(len(pack), 2)
            self.assertIs(pack[0].source, RhythmSource.WEB)

            # Valid redirect
            redirected = fetch_rhythm_presets_from_url(f"{base}/redirect-ok", allow_loopback_for_test=True)
            self.assertEqual(len(redirected), 1)
            self.assertEqual(redirected[0].time_signature_label, "5/4")

            # Redirect to blocked metadata IP MUST be blocked!
            with self.assertRaises(RhythmError) as ctx_ssrf:
                fetch_rhythm_presets_from_url(f"{base}/redirect-ssrf", allow_loopback_for_test=True)
            self.assertEqual(ctx_ssrf.exception.code, "blocked_host")

            # Redirect loop rejected
            with self.assertRaises(RhythmError) as ctx_loop:
                fetch_rhythm_presets_from_url(
                    f"{base}/redirect-loop",
                    allow_loopback_for_test=True,
                    max_redirects=2,
                )
            self.assertEqual(ctx_loop.exception.code, "too_many_redirects")

            # Streaming byte cap aborts without draining
            with self.assertRaises(RhythmError) as ctx_big:
                fetch_rhythm_presets_from_url(
                    f"{base}/huge-stream",
                    allow_loopback_for_test=True,
                    max_bytes=8192,
                )
            self.assertEqual(ctx_big.exception.code, "response_too_large")

            # Bad JSON & bad UTF-8
            with self.assertRaises(RhythmError) as ctx_json:
                fetch_rhythm_presets_from_url(f"{base}/bad-json", allow_loopback_for_test=True)
            self.assertEqual(ctx_json.exception.code, "invalid_payload")

            with self.assertRaises(RhythmError) as ctx_utf8:
                fetch_rhythm_presets_from_url(f"{base}/bad-utf8", allow_loopback_for_test=True)
            self.assertEqual(ctx_utf8.exception.code, "invalid_payload")

            # HTTP 404
            with self.assertRaises(RhythmError) as ctx_404:
                fetch_rhythm_presets_from_url(f"{base}/missing", allow_loopback_for_test=True)
            self.assertEqual(ctx_404.exception.code, "http_error")
        finally:
            server.shutdown()
            server.server_close()


class EngineRhythmProtocolAndFakeTests(unittest.TestCase):
    def test_parse_rhythm_events(self):
        ev = parse_event({
            "event": "rhythm_tick",
            "playing": True,
            "counting_in": False,
            "bar": 2,
            "beat": 4,
            "step": 6,
            "step_progress": 0.5,
            "bpm": 170.0,
        })
        self.assertEqual(ev, RhythmTickEvent(
            playing=True, counting_in=False, bar=2, beat=4, step=6, step_progress=0.5, bpm=170.0,
        ))
        self.assertEqual(parse_event({"event": "rhythm_stopped", "reason": "audio_error"}),
                         RhythmStoppedEvent("audio_error"))
        self.assertIsNone(parse_event({"event": "rhythm_stopped", "reason": "other"}))
        self.assertIsNone(parse_event({"event": "rhythm_tick", "playing": "yes"}))

        proto = EngineProtocol()
        items = proto.feed(
            json.dumps({
                "event": "rhythm_tick", "playing": True, "counting_in": True,
                "bar": 0, "beat": 1, "step": 0, "step_progress": 0.25, "bpm": 110,
            }) + "\n"
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][0], "event")
        self.assertIsInstance(items[0][1], RhythmTickEvent)

    def test_rhythm_param_validation_and_fake_engine(self):
        steps = BUILT_IN_RHYTHM_PRESETS[4].to_engine_steps_json()  # Take Five 5/4
        params = rhythm_start_params(
            bpm=170.0, beats_per_bar=5, beat_unit=4, subdivision=2, swing=0.3,
            count_in_bars=1, steps=steps, mutes={"click": False}, volumes={"kick": 0.9},
        )
        self.assertEqual(params["beats_per_bar"], 5)
        self.assertEqual(len(params["steps"]), 10)

        with self.assertRaises(ValueError):
            rhythm_start_params(bpm=20.0, beats_per_bar=4, steps=steps)
        with self.assertRaises(ValueError):
            rhythm_start_params(bpm=120.0, beats_per_bar=1, steps=steps)
        with self.assertRaises(ValueError):
            rhythm_start_params(bpm=120.0, beats_per_bar=4, beat_unit=2, steps=steps)
        with self.assertRaises(ValueError):
            rhythm_start_params(bpm=120.0, beats_per_bar=4, steps=[])
        with self.assertRaises(ValueError):
            rhythm_preview_hit_params(kind="cowbell")
        with self.assertRaises(ValueError):
            rhythm_preview_hit_params(kind="kick", velocity=1.5)
        # the engine's wire shape: a flat ramp (ramp_bars 0 = off) and a master volume
        self.assertEqual(rhythm_update_params(clear_ramp=True), {"ramp_bars": 0})
        flat = rhythm_update_params(ramp={"bars": 4, "step_bpm": 5, "max_bpm": 140}, volume=0.7)
        self.assertNotIn("ramp", flat)
        self.assertEqual(flat, {"ramp_bars": 4, "ramp_step_bpm": 5.0, "ramp_max_bpm": 140.0, "volume": 0.7})
        start = rhythm_start_params(bpm=120.0, beats_per_bar=4, steps=steps, volume=0.5,
                                    ramp={"every_bars": 2, "step_bpm": 3, "target_bpm": 160})
        self.assertEqual((start["ramp_bars"], start["ramp_step_bpm"], start["ramp_max_bpm"], start["volume"]),
                         (2, 3.0, 160.0, 0.5))
        with self.assertRaises(ValueError):
            rhythm_update_params(volume=1.5)

        # kit parameter on start / update / preview
        self.assertNotIn("kit", rhythm_start_params(bpm=120.0, beats_per_bar=4, steps=steps))
        self.assertNotIn("kit", rhythm_update_params(bpm=120.0))
        self.assertNotIn("kit", rhythm_preview_hit_params(kind="kick"))
        for kit in RHYTHM_KITS:
            self.assertEqual(rhythm_start_params(bpm=120.0, beats_per_bar=4, steps=steps, kit=kit)["kit"], kit)
            self.assertEqual(rhythm_update_params(kit=kit)["kit"], kit)
            self.assertEqual(rhythm_preview_hit_params(kind="kick", kit=kit)["kit"], kit)
        with self.assertRaises(ValueError):
            rhythm_start_params(bpm=120.0, beats_per_bar=4, steps=steps, kit="kazoo")
        with self.assertRaises(ValueError):
            rhythm_update_params(kit="kazoo")
        with self.assertRaises(ValueError):
            rhythm_preview_hit_params(kind="kick", kit="kazoo")

        eng = FakeEngine()
        ticks: list[RhythmTickEvent] = []
        stops: list[RhythmStoppedEvent] = []
        cancel_ticks = eng.rhythm_tick_events(ticks.append)
        eng.rhythm_stopped_events(stops.append)

        eng.rhythm_start(bpm=170.0, beats_per_bar=5, subdivision=2, swing=0.3, steps=steps, kit="jazz")
        self.assertTrue(eng.rhythm_playing)
        self.assertEqual(eng.rhythm_bpm, 170.0)
        self.assertEqual(eng.rhythm_kit, "jazz")
        self.assertEqual(eng.rhythm_params["kit"], "jazz")
        self.assertTrue(eng.rhythm_update(bpm=180.0, kit="cajon"))
        self.assertEqual(eng.rhythm_bpm, 180.0)
        self.assertEqual(eng.rhythm_kit, "cajon")
        self.assertEqual(eng.rhythm_params["kit"], "cajon")
        # the fake takes the master volume like the real bridge (ui/model.py passes it)
        self.assertTrue(eng.rhythm_update(volume=0.4, clear_ramp=True))
        self.assertEqual(eng.rhythm_volume, 0.4)
        self.assertEqual(eng.rhythm_params, {"ramp_bars": 0, "volume": 0.4})
        eng.emit_rhythm_tick(bar=1, beat=4, step=6, step_progress=0.5)
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0].beat, 4)
        self.assertEqual(ticks[0].bpm, 180.0)

        eng.rhythm_preview_hit(kind="kick", velocity=0.9, kit="electronic")
        self.assertEqual(eng.commands[-1]["kit"], "electronic")
        eng.emit_rhythm_stopped("audio_error")
        self.assertFalse(eng.rhythm_playing)
        self.assertEqual(stops, [RhythmStoppedEvent("audio_error")])

        eng.rhythm_stop()
        self.assertFalse(eng.rhythm_playing)
        cancel_ticks()

        # Busy when capturing
        eng.capture_start(dest_dir="/tmp")
        with self.assertRaises(EngineError) as ctx:
            eng.rhythm_start(bpm=120.0, beats_per_bar=4, steps=steps)
        self.assertEqual(ctx.exception.code, "busy")


class AskAiRhythmPresetTests(unittest.TestCase):
    def test_rhythm_prompt_and_compact_preset_parsing(self):
        prompt = build_guitar_coach_prompt(question="Give me a 5/4 Take Five groove", category="rhythm")
        self.assertIn('"preset"', prompt)
        self.assertIn("beats_per_bar", prompt)

        non_rhythm = build_guitar_coach_prompt(question="How do I play F major?", category="chords")
        self.assertNotIn('"preset"', non_rhythm)

        answer = json.dumps({
            "answer": "Count 1-2-3 4-5 with a swung ride feel.",
            "tips": ["Accent beats 1 and 4", "Keep the upstrokes light"],
            "preset": {
                "name": "Take Five Practice",
                "description": "Swung 5/4 jazz vamp in 3+2.",
                "style": "jazz",
                "bpm": 170,
                "beats_per_bar": 5,
                "beat_unit": 4,
                "subdivision": 2,
                "swing": 0.30,
                "strum": "D - D U D - D - D U",
                "kick": [0.9, 0, 0, 0, 0, 0, 0.85, 0, 0, 0],
                "snare": [0, 0, 0.75, 0, 0.5, 0, 0, 0, 0.8, 0],
                "hat": [0.9, 0, 0.8, 0.6, 0.75, 0, 0.85, 0.6, 0.75, 0.5],
            },
        })
        parsed = parse_guitar_coach_answer(answer)
        self.assertEqual(parsed.answer, "Count 1-2-3 4-5 with a swung ride feel.")
        self.assertEqual(len(parsed.tips), 2)
        self.assertIsNotNone(parsed.rhythm_preset)
        assert parsed.rhythm_preset is not None
        self.assertIs(parsed.rhythm_preset.source, RhythmSource.AI)
        self.assertEqual(parsed.rhythm_preset.time_signature_label, "5/4")
        self.assertEqual(parsed.rhythm_preset.bpm, 170.0)
        self.assertAlmostEqual(parsed.rhythm_preset.swing, 0.30, places=2)
        self.assertEqual(len(parsed.rhythm_preset.steps), 10)
        self.assertEqual(parsed.rhythm_preset.strum_summary, "D - D U D - D - D U")
        self.assertIn("preset", parsed.to_json())

    def test_full_steps_preset_and_malformed_preset_fallback(self):
        # Full steps object format
        steps = [s.to_json() for s in BUILT_IN_RHYTHM_PRESETS[0].steps]
        raw_full = json.dumps({
            "answer": "Here is a rock beat.",
            "tips": [],
            "preset": {
                "name": "AI Rock",
                "style": "rock",
                "bpm": 115,
                "beats_per_bar": 4,
                "beat_unit": 4,
                "subdivision": 2,
                "swing": 0.0,
                "steps": steps,
            },
        })
        res = parse_guitar_coach_answer(raw_full)
        self.assertIsNotNone(res.rhythm_preset)
        assert res.rhythm_preset is not None
        self.assertEqual(res.rhythm_preset.name, "AI Rock")
        self.assertEqual(len(res.rhythm_preset.steps), 8)

        # Malformed preset (missing name / empty lanes) -> safely ignored, answer preserved
        raw_bad = json.dumps({
            "answer": "Practice slowly.",
            "tips": ["Use a metronome"],
            "preset": {"name": "", "bpm": "fast"},
        })
        res_bad = parse_guitar_coach_answer(raw_bad)
        self.assertEqual(res_bad.answer, "Practice slowly.")
        self.assertIsNone(res_bad.rhythm_preset)

        # ChordsAi selects GUITAR_COACH_RHYTHM_SCHEMA for category="rhythm"
        seen_schemas = []

        def fake_ask(_hid, _prompt, schema, _task):
            seen_schemas.append(schema)
            return raw_full

        ai = ChordsAi(
            enabled=lambda: True,
            states_override=lambda: [{"id": "claude", "signed_in": True}],
            ask_override=fake_ask,
        )
        r_rhythm = ai.guitar_coach("Give me a rock beat", category="rhythm")
        self.assertIsNotNone(r_rhythm.rhythm_preset)
        ai.guitar_coach("How to hold a pick?", category="chords")
        self.assertEqual(seen_schemas[0], GUITAR_COACH_RHYTHM_SCHEMA)
        self.assertEqual(seen_schemas[1], GUITAR_COACH_SCHEMA)


class PinnedConnectionTest(unittest.TestCase):
    def test_failed_tls_handshake_closes_the_raw_socket(self):
        import socket
        import ssl
        from unittest import mock
        from chords import rhythm as rhythm_mod

        closed = []

        class Raw:
            def close(self):
                closed.append(True)

        ctx = ssl.create_default_context()
        conn = rhythm_mod._PinnedHTTPSConnection("example.com", 443, pinned_ip="127.0.0.1", timeout=1.0,
                                                 context=ctx)
        with mock.patch.object(socket, "create_connection", return_value=Raw()), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=ssl.SSLError("handshake")):
            with self.assertRaises(ssl.SSLError):
                conn.connect()
        self.assertEqual(closed, [True])


if __name__ == "__main__":
    unittest.main()
