"""Port of song_formats_test.dart (Song JSON, ChordPro, chords-over-lyrics, detect_format)."""

import json
import unittest

from chords.formats import ChordPro, ChordsOverLyrics, SheetFormat, detect_format, parse_sheet
from chords.simplifier import Simplifier
from chords.song import (AnalysisResult, ChordPlacement, DetectedKey, SectionKind, Song, SongLine, SongSection,
                         TimedChord)
from chords.theory import Chord, MusicalKey


def cp(offset, symbol):
    return ChordPlacement(offset=offset, chord=Chord.parse(symbol))


class SongJsonTest(unittest.TestCase):
    def test_round_trip_metadata_sections_comments_chords_timeline(self):
        song = Song(
            title="Campfire Song", artist="Acoustic Trio", key=MusicalKey.parse("G"), capo=2, tempo=96.5,
            sections=[SongSection(name="Verse 1", kind=SectionKind.verse, lines=[
                SongLine.make_comment("Strum softly"),
                SongLine(lyrics="Walking down the road today", chords=[cp(0, "G"), cp(17, "Cadd9"), cp(22, "D/F#")]),
            ])],
            timeline=[
                TimedChord(start=0.0, end=2.0, label="N", confidence=0.9),
                TimedChord(start=2.0, end=4.5, label="G", confidence=0.95),
                TimedChord(start=4.5, end=7.0, label="Em7", confidence=0.88),
            ],
        )
        # through real JSON text, as on disk
        round_tripped = Song.from_json(json.loads(json.dumps(song.to_json())))
        self.assertEqual(round_tripped, song)
        self.assertTrue(round_tripped.timeline[0].is_no_chord)
        self.assertEqual([str(c) for c in round_tripped.distinct_chords], ["G", "Cadd9", "D/F#"])

    def test_json_keys_match_maprisma(self):
        song = Song(title="T", key=MusicalKey.parse("Em"), sections=[
            SongSection(name="Pre", kind=SectionKind.pre_chorus, lines=[SongLine(lyrics="x", chords=[cp(0, "G")])])
        ], timeline=[TimedChord(start=0, end=1, label="G")])
        data = song.to_json()
        self.assertEqual(list(data), ["title", "artist", "key", "capo", "sections", "timeline"])
        self.assertEqual(data["key"], {"root": "E", "mode": "minor"})
        self.assertEqual(data["sections"][0]["kind"], "preChorus")
        self.assertEqual(data["sections"][0]["lines"][0], {"lyrics": "x", "chords": [{"offset": 0, "chord": "G"}]})
        self.assertEqual(data["timeline"][0], {"start": 0.0, "end": 1.0, "label": "G", "confidence": 1.0})
        self.assertEqual(SongLine.make_comment("c").to_json(), {"comment": "c"})

    def test_invalid_json_raises_value_error(self):
        for bad in ({"title": 3}, {"capo": "2"}, {"sections": {}}, {"sections": [{"lines": [{"chords": [{"offset": -1, "chord": "G"}]}]}]},
                    {"timeline": [{"start": 2, "end": 1, "label": "G"}]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                Song.from_json(bad)

    def test_analysis_result_round_trip(self):
        analysis = AnalysisResult(
            key=DetectedKey(key=MusicalKey.parse("Em"), confidence=0.87), tempo_bpm=118.0,
            beats=[0.0, 0.5, 1.0, 1.5], downbeats=[0.0],
            chords=[TimedChord(start=0.0, end=1.0, label="Em", confidence=0.91),
                    TimedChord(start=1.0, end=2.0, label="C", confidence=0.89)],
        )
        self.assertEqual(AnalysisResult.from_json(json.loads(json.dumps(analysis.to_json()))), analysis)

    def test_analysis_tempo_alternatives_and_bad_band(self):
        # review3: tempo_alternatives are read (40–240 BPM only) and round-trip
        result = AnalysisResult.from_json({"tempo_bpm": 120, "tempo_alternatives": [60, 240, 241, 39.9, "x", 80.5],
                                           "band": {"is_band": "nope", "bass": 5}})
        self.assertEqual(result.tempo_alternatives, (60.0, 240.0, 80.5))
        self.assertIsNone(result.band)
        self.assertEqual(AnalysisResult.from_json(result.to_json()), result)
        self.assertNotIn("tempo_alternatives", AnalysisResult(tempo_bpm=100).to_json())


CHORDPRO_SAMPLE = """
# Leading comment ignored
{title: Wonder Road}
{artist: Jane Doe}
{key: G}
{capo: 2}
{tempo: 92}

{start_of_verse: Verse 1}
{c: Fingerpick intro}
[G]Looking at the [D]sky tonight
[Em7]Everything will [Cadd9]be alright
{end_of_verse}

{soc}
[C]Sing it [G]loud [D/F#]again [x2]
{eoc}
"""


class ChordProTest(unittest.TestCase):
    def test_parses_directives_sections_comments_inline_chords(self):
        song = ChordPro.parse(CHORDPRO_SAMPLE)
        self.assertEqual(song.title, "Wonder Road")
        self.assertEqual(song.artist, "Jane Doe")
        self.assertEqual(song.key, MusicalKey.parse("G"))
        self.assertEqual(song.capo, 2)
        self.assertEqual(song.tempo, 92.0)
        self.assertEqual(len(song.sections), 2)
        verse = song.sections[0]
        self.assertEqual(verse.name, "Verse 1")
        self.assertEqual(verse.kind, SectionKind.verse)
        self.assertTrue(verse.lines[0].is_comment)
        self.assertEqual(verse.lines[0].comment, "Fingerpick intro")
        self.assertEqual(verse.lines[1].lyrics, "Looking at the sky tonight")
        self.assertEqual(list(verse.lines[1].chords), [cp(0, "G"), cp(15, "D")])
        chorus = song.sections[1]
        self.assertEqual(chorus.kind, SectionKind.chorus)
        self.assertEqual(chorus.lines[0].lyrics, "Sing it loud again [x2]")
        self.assertEqual([str(p.chord) for p in chorus.lines[0].chords], ["C", "G", "D/F#"])

    def test_write_and_reparse_round_trip_including_bar_lines(self):
        original = ChordPro.parse(CHORDPRO_SAMPLE)
        written = ChordPro.write(original)
        self.assertEqual(ChordPro.parse(written), original)

        bars_song = Simplifier.from_timeline(
            [TimedChord(start=0, end=2, label="G"), TimedChord(start=2, end=4, label="D")],
            [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5], title="Bars", key=MusicalKey.parse("G"),
        ).copy_with(clear_timeline=True)
        self.assertEqual(ChordPro.parse(ChordPro.write(bars_song)), bars_song)

    def test_written_text(self):
        song = Song(title="T", artist="A", key=MusicalKey.parse("Em"), capo=3, tempo=96.5, sections=[
            SongSection(name="Verse", kind=SectionKind.verse, lines=[SongLine(lyrics="Hello", chords=[cp(0, "Em"), cp(7, "C")])]),
            SongSection(name="", kind=SectionKind.other, lines=[SongLine(lyrics="plain")]),
        ])
        self.assertEqual(ChordPro.write(song),
                         "{title: T}\n{artist: A}\n{key: Em}\n{capo: 3}\n{tempo: 96.5}\n\n"
                         "{start_of_verse}\n[Em]Hello  [C]\n{end_of_verse}\n\nplain\n")
        self.assertIn("{tempo: 92}", ChordPro.write(Song(tempo=92.0)))

    def test_chordpro6_labels_and_part_sections(self):
        cp6 = '{title: Modern Song}\n{start_of_verse label="Verse 1"}\n[G]Line one\n{end_of_verse}\n'
        self.assertEqual(detect_format(cp6), SheetFormat.chord_pro)
        parsed = ChordPro.parse(cp6)
        self.assertEqual(len(parsed.sections), 1)
        self.assertEqual(parsed.sections[0].kind, SectionKind.verse)
        self.assertEqual(parsed.sections[0].name, "Verse 1")
        self.assertEqual(parsed.sections[0].lines[0].lyrics, "Line one")

        structured = Song(title="Sections Test", sections=[
            SongSection(name="Intro", kind=SectionKind.intro, lines=[SongLine(chords=[cp(0, "G")])]),
            SongSection(name="Pre-Chorus 1", kind=SectionKind.pre_chorus, lines=[SongLine(lyrics="Build up", chords=[cp(0, "C")])]),
            SongSection(name="Solo", kind=SectionKind.solo, lines=[SongLine(chords=[cp(0, "Em")])]),
            SongSection(name="Outro", kind=SectionKind.outro, lines=[SongLine(chords=[cp(0, "D")])]),
        ])
        self.assertEqual(ChordPro.parse(ChordPro.write(structured)), structured)

    def test_sanitizes_directive_values(self):
        hostile = Song(title="X}\n{capo: 9", artist="A}\n{key: F#", sections=[
            SongSection(name="Verse 1}\n{capo: 5", kind=SectionKind.verse, lines=[
                SongLine.make_comment("Note}\n{tempo: 200"),
                SongLine(lyrics="Safe line", chords=[cp(0, "G")]),
            ]),
        ])
        written = ChordPro.write(hostile)
        self.assertNotIn("{capo:", written)
        self.assertNotIn("{key:", written)
        self.assertNotIn("{tempo:", written)
        reparsed = ChordPro.parse(written)
        self.assertEqual(reparsed.capo, 0)
        self.assertIsNone(reparsed.key)
        self.assertIsNone(reparsed.tempo)

    def test_grapheme_columns_across_parse_and_write(self):
        sheet = "   G       C\n😀😀 hello world"
        self.assertEqual(detect_format(sheet), SheetFormat.chords_over_lyrics)
        parsed = ChordsOverLyrics.parse(sheet)
        line = parsed.sections[0].lines[0]
        self.assertEqual(line.chords[0], cp(3, "G"))
        self.assertEqual(line.chords[1], cp(11, "C"))
        written = ChordPro.write(parsed)
        written.encode("utf-8")  # no lone surrogates
        self.assertEqual(written.strip(), "😀😀 [G]hello wo[C]rld")
        self.assertEqual(ChordPro.parse(written), parsed)

    def test_melody_requires_transpose(self):
        from chords.melody import Melody
        with self.assertRaises(ValueError):
            ChordPro.write(Song(), melody=Melody())
        with self.assertRaises(ValueError):
            ChordPro.write(Song(), melody=Melody(), melody_transpose=25)
        self.assertEqual(ChordPro.write(Song(), melody=Melody(), melody_transpose=0), "")


COL_SAMPLE = """
Title: Morning Light
Artist: Folk Band
Key: C
Capo: 3
Tempo: 104

[Intro]
| C | G | Am | F |

[Verse 1]
C              G
Waking up with morning light
Am             F
Everything is shining bright

Chorus:
F       G        C
Hold on to the day
"""


class ChordsOverLyricsTest(unittest.TestCase):
    def test_parses_metadata_headers_bars_and_offsets(self):
        song = ChordsOverLyrics.parse(COL_SAMPLE)
        self.assertEqual(song.title, "Morning Light")
        self.assertEqual(song.artist, "Folk Band")
        self.assertEqual(song.key, MusicalKey.parse("C"))
        self.assertEqual(song.capo, 3)
        self.assertEqual(song.tempo, 104.0)
        self.assertEqual(len(song.sections), 3)
        intro = song.sections[0]
        self.assertEqual(intro.kind, SectionKind.intro)
        self.assertEqual(len(intro.lines), 1)
        self.assertTrue(intro.lines[0].is_chords_only)
        self.assertEqual([str(c.chord) for c in intro.lines[0].chords], ["C", "G", "Am", "F"])
        verse = song.sections[1]
        self.assertEqual(verse.name, "Verse 1")
        self.assertEqual(verse.lines[0].lyrics, "Waking up with morning light")
        self.assertEqual(verse.lines[0].chords[0], cp(0, "C"))
        self.assertEqual(verse.lines[0].chords[1], cp(15, "G"))
        chorus = song.sections[2]
        self.assertEqual(chorus.kind, SectionKind.chorus)
        self.assertEqual(len(chorus.lines), 1)
        self.assertEqual(chorus.lines[0].lyrics, "Hold on to the day")
        self.assertEqual([str(c.chord) for c in chorus.lines[0].chords], ["F", "G", "C"])

    def test_tabs_expand_to_four_columns(self):
        song = ChordsOverLyrics.parse("G\tC\nab\tcd")
        line = song.sections[0].lines[0]
        self.assertEqual(line.lyrics, "ab  cd")
        self.assertEqual(list(line.chords), [cp(0, "G"), cp(4, "C")])


class DetectFormatTest(unittest.TestCase):
    def test_distinguishes_formats(self):
        self.assertEqual(detect_format("{title: Test}\n[G]Hello [D]world"), SheetFormat.chord_pro)
        self.assertEqual(detect_format("[Am]Just inline [F]chords"), SheetFormat.chord_pro)
        self.assertEqual(detect_format("[Verse 1]\nG        D\nHello my friend"), SheetFormat.chords_over_lyrics)
        self.assertEqual(detect_format("Just some plain prose lyrics\nwithout any chords at all."), SheetFormat.plain_text)
        self.assertEqual(parse_sheet("[Am]Just inline [F]chords").all_chords, [Chord.parse("Am"), Chord.parse("F")])
        self.assertEqual(parse_sheet("plain words").sections[0].lines[0].lyrics, "plain words")

    def test_nc_repeat_and_bar_lines(self):
        bars = "| G | % | C |"
        self.assertEqual(detect_format(bars), SheetFormat.chords_over_lyrics)
        parsed = ChordsOverLyrics.parse(bars)
        self.assertTrue(parsed.sections[0].lines[0].is_chords_only)
        self.assertEqual([str(c.chord) for c in parsed.sections[0].lines[0].chords], ["G", "G", "C"])

        tight = "|G|%|C|"
        self.assertEqual(detect_format(tight), SheetFormat.chords_over_lyrics)
        self.assertEqual([str(c) for c in ChordsOverLyrics.parse(tight).all_chords], ["G", "G", "C"])

        with_nc = "N.C.   G   C\nWait   now go"
        self.assertEqual(detect_format(with_nc), SheetFormat.chords_over_lyrics)
        parsed_nc = ChordsOverLyrics.parse(with_nc)
        self.assertEqual(parsed_nc.sections[0].lines[0].lyrics, "Wait   now go")
        self.assertEqual([str(c.chord) for c in parsed_nc.sections[0].lines[0].chords], ["G", "C"])


if __name__ == "__main__":
    unittest.main()


class TabExportTest(unittest.TestCase):
    """Integration of ChordPro tab blocks with chords.tab (see also the melody/tab tests)."""

    @staticmethod
    def _n(start, end, midi):
        from chords.melody import MelodyNote
        return MelodyNote(start=start, end=end, midi=midi, velocity=0.8, confidence=0.9)

    def test_long_solo_wraps_and_round_trips(self):
        from chords.tab import TabMapper
        notes = [self._n(i * 0.25, i * 0.25 + 0.25, 64 + (i % 12)) for i in range(40)]
        block = ChordPro.format_tab(TabMapper.map(notes, beginner=True), label="Long Solo", max_line_width=36)
        sec = ChordPro.parse(block).sections
        self.assertEqual(len(sec), 1)
        self.assertEqual(sec[0].kind, SectionKind.tab)
        self.assertEqual(sec[0].name, "Long Solo")
        self.assertGreater(len(sec[0].lines), 6)
        self.assertTrue(all(len(l.lyrics) <= 36 for l in sec[0].lines))
        self.assertEqual(ChordPro.write(ChordPro.parse(block)), block)

    def test_custom_tuning_and_hostile_label(self):
        from chords.tab import TabMapper
        drop_d = [38, 45, 50, 55, 59, 64]
        block = ChordPro.format_tab(TabMapper.map([self._n(0.0, 0.5, 38)], tuning=drop_d), label="Solo}\n{capo: 9",
                                    tuning=drop_d)
        self.assertNotIn("{capo:", block)
        parsed = ChordPro.parse(block)
        self.assertEqual(parsed.capo, 0)
        lines = [l.lyrics for l in parsed.sections[0].lines]
        self.assertTrue(lines[0].startswith("e|"))
        self.assertTrue(lines[-1].startswith("D|-0-"))
        self.assertEqual(ChordPro.format_tab([]), "")
