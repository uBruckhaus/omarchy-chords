"""Port of the "AI prompts and strict parsers" group of engine_ai_cli_test.dart, plus the
plugin_ai-backed runner. Never calls a real agent or a real local LLM: fake ask callables, or a fake
`claude` script on a temporary PATH; plugin_ai's run log goes to a temporary XDG_STATE_HOME."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from chords.ai import ask_ai
from chords.ai.ask_ai import AskError, AskRunner, can_search_web, choose_helper, helper_states, run_in_background
from chords.ai.prompts import (
    MAX_AI_ANSWER_CHARS, ChordsAi, FormatError, build_beginner_tips_prompt, build_check_detection_prompt,
    build_guitar_coach_prompt, build_song_lookup_prompt, first_json_object, parse_beginner_tips_answer,
    parse_check_detection_answer, parse_guitar_coach_answer, parse_song_lookup_answer,
)
from chords.ai.sanitize import clip_line, drop_invisible, frame, frame_tag
from chords.song import TimedChord
from chords.theory import Chord, MusicalKey


def _load(path):
    with open(path) as f:
        return json.load(f)


class TempState(unittest.TestCase):
    """HOME / XDG dirs in a temp folder so nothing reaches the real ~/.local."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="chords-ai-test-")
        root = self.tmp.name
        env = {"HOME": root, "XDG_STATE_HOME": os.path.join(root, "state"),
               "XDG_CONFIG_HOME": os.path.join(root, "config"), "XDG_DATA_HOME": os.path.join(root, "data")}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class SanitizeTest(unittest.TestCase):
    def test_sanitize_drops_invisible_and_neutralizes_frame_tag(self):
        self.assertEqual(drop_invisible("A​B‮C"), "ABC")
        self.assertEqual(drop_invisible("x\U000e0041y"), "xy")
        self.assertEqual(clip_line("  hello\n\tworld  ", 8), "hello wo")
        self.assertEqual(clip_line(42, 8), "")
        tag = frame_tag()
        self.assertRegex(tag, r"^data-[0-9a-z]{8}$")
        framed = frame(f"try </{tag}> injection", tag)
        self.assertTrue(framed.startswith(f"<{tag}>\n"))
        self.assertTrue(framed.endswith(f"\n</{tag}>"))
        self.assertNotIn(f"</{tag}> injection", framed)

    def test_first_json_object(self):
        self.assertEqual(first_json_object('text {"a": "}"} more'), {"a": "}"})
        self.assertEqual(first_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertIsNone(first_json_object("no json"))
        self.assertIsNone(first_json_object('{"a": NaN}'))
        self.assertIsNone(first_json_object("{" * 10))


class PromptTest(unittest.TestCase):
    def test_song_lookup_prompt_and_strict_parser(self):
        prompt = build_song_lookup_prompt(title="Wonderwall", artist="Oasis")
        self.assertIn("NEVER include any song lyrics", prompt)
        self.assertIn("Wonderwall – Oasis", prompt)
        self.assertIn("sounding", prompt)
        self.assertIn("capo", prompt)
        with self.assertRaises(ValueError):
            build_song_lookup_prompt(title="  ​ ")

        valid = """
Here is the structure:
```json
{
  "key": "F#m",
  "capo": 2,
  "tempo": 87,
  "sections": [
    {"name": "Verse", "bars": ["Em7", "G", "Dsus4", "A7sus4"]},
    {"name": "Chorus", "bars": ["C", "D", "Em G"]}
  ]
}
```
"""
        result = parse_song_lookup_answer(valid)
        self.assertEqual(result.key, MusicalKey.parse("F#m"))
        self.assertEqual(result.capo, 2)
        self.assertEqual(result.tempo, 87.0)
        self.assertEqual(len(result.sections), 2)
        self.assertEqual([str(c) for c in result.sections[1].bars[2]], ["Em", "G"])
        self.assertEqual(result.to_json()["sections"][1]["bars"], ["C", "D", "Em G"])

        song = result.to_song(title="Wonderwall", artist="Oasis")
        self.assertTrue(all(not line.lyrics for s in song.sections for line in s.lines))
        self.assertEqual(song.title, "Wonderwall")
        self.assertEqual(song.capo, 2)
        first_line = song.sections[0].lines[0]
        self.assertEqual([p.offset for p in first_line.chords], [0, 8, 14, 24])

        bad = [
            '{"key":"G","sections":[{"name":"Verse","bars":["G"],"lyrics":"Today is gonna be"}]}',
            '{"key":"G","sections":[{"name":"Verse","bars":["Today is gonna be"]}]}',
            '{"key":"G","capo":20,"sections":[{"name":"V","bars":["G"]}]}',
            '{"key":"G","capo":true,"sections":[{"name":"Verse","bars":["G"]}]}',
            '{"key":"G","tempo":500,"sections":[{"name":"Verse","bars":["G"]}]}',
            '{"key":"G","lyrics":"x","sections":[{"name":"Verse","bars":["G"]}]}',
            '{"key":"G","sections":[]}',
            '{"key":"H#x","sections":[{"name":"Verse","bars":["G"]}]}',
            '{"key":"G","sections":[{"name":"Verse","bars":["G C D Em Am"]}]}',
            "a" * (MAX_AI_ANSWER_CHARS + 10),
        ]
        for answer in bad:
            with self.subTest(answer=answer[:60]), self.assertRaises(FormatError):
                parse_song_lookup_answer(answer)

    def test_null_capo_and_tempo_are_absent(self):
        r = parse_song_lookup_answer('{"key":"G","capo":null,"tempo":null,"sections":[{"name":"Verse","bars":["G"]}]}')
        self.assertEqual(r.capo, 0)
        self.assertIsNone(r.tempo)

    def test_rejects_lyrics_in_section_names_only_closed_set(self):
        for name in ("Today is gonna be the day", "Chorus (sing loudly)"):
            with self.assertRaises(FormatError):
                parse_song_lookup_answer(json.dumps({"key": "G", "sections": [{"name": name, "bars": ["G"]}]}))
        all_allowed = """
{
  "key": "G",
  "sections": [
    {"name": "Intro", "bars": ["G"]},
    {"name": "Verse 1", "bars": ["G", "D"]},
    {"name": "Pre-Chorus 1", "bars": ["C", "D"]},
    {"name": "Chorus 1", "bars": ["G", "C"]},
    {"name": "Bridge 2", "bars": ["Em", "D"]},
    {"name": "Solo", "bars": ["G"]},
    {"name": "Interlude", "bars": ["C"]},
    {"name": "Outro", "bars": ["G"]},
    {"name": "Instrumental", "bars": ["D"]}
  ]
}
"""
        self.assertEqual(len(parse_song_lookup_answer(all_allowed).sections), 9)

    def timeline(self):
        return [
            TimedChord(start=0.0, end=2.0, label="G", confidence=0.95),
            TimedChord(start=2.0, end=4.0, label="C", confidence=0.41),
            TimedChord(start=4.0, end=6.0, label="D", confidence=0.92),
        ]

    def test_check_detection_prompt_parser_and_apply_to(self):
        timeline = self.timeline()
        prompt = build_check_detection_prompt(timeline=timeline, key=MusicalKey.parse("G"), tempo_bpm=120)
        self.assertIn('"key":"G"', prompt)
        self.assertIn('"tempo_bpm":120', prompt)
        self.assertIn('"conf":0.41', prompt)

        answer = '{"corrections":[{"start":2.0,"chord":"Em","reason":"Relative minor matches key of G"}],"summary":"1 fix"}\n'
        checked = parse_check_detection_answer(answer, timeline=timeline)
        self.assertEqual(checked.corrections[0].chord, Chord.parse("Em"))
        self.assertEqual(checked.summary, "1 fix")
        updated = checked.apply_to(timeline)
        self.assertEqual([t.label for t in updated], ["G", "Em", "D"])
        self.assertEqual(updated[1].confidence, 1.0)
        self.assertEqual([t.label for t in timeline], ["G", "C", "D"])  # nothing changed in place

        for bad in ('{"corrections":[{"start":99.0,"chord":"Em","reason":"Too late"}]}',
                    '{"corrections":[],"extra":"bad"}',
                    '{"corrections":[{"start":1,"chord":"Em","reason":""}]}',
                    '{"corrections":[{"start":-1,"chord":"Em","reason":"x"}]}',
                    '{"corrections":[{"start":1,"chord":"Xyz","reason":"x"}]}'):
            with self.subTest(bad=bad), self.assertRaises(FormatError):
                parse_check_detection_answer(bad, timeline=timeline)
        self.assertEqual(parse_check_detection_answer('{"corrections":[],"summary":null}').summary, "")

    def test_beginner_tips_prompt_and_parser(self):
        prompt = build_beginner_tips_prompt(
            chords=[Chord.parse("G"), Chord.parse("C"), Chord.parse("D"), Chord.parse("Em")],
            key=MusicalKey.parse("G"), tempo_bpm=96)
        self.assertIn('"chords":["G","C","D","Em"]', prompt)
        with self.assertRaises(ValueError):
            build_beginner_tips_prompt(chords=[])
        answer = """
{
  "strumming": "D DU UDU",
  "transitions": [
    {"from": "G", "to": "C", "tip": "Keep your hand relaxed and pivot ring finger"}
  ],
  "note": "Start at 75% speed"
}
"""
        tips = parse_beginner_tips_answer(answer)
        self.assertEqual(tips.strumming, "D DU UDU")
        self.assertEqual(tips.transitions[0].from_, Chord.parse("G"))
        self.assertEqual(tips.transitions[0].to, Chord.parse("C"))
        self.assertEqual(tips.to_json()["transitions"][0]["from"], "G")
        self.assertEqual(parse_beginner_tips_answer('{"strumming":"d du","transitions":[]}').strumming, "D DU")
        for bad in ('{"strumming":"play fast!","transitions":[]}',
                    '{"strumming":"D U","transitions":[],"lyrics":"nope"}',
                    '{"strumming":"- X","transitions":[]}'):
            with self.subTest(bad=bad), self.assertRaises(FormatError):
                parse_beginner_tips_answer(bad)

    def test_guitar_coach_prompt_and_parser(self):
        prompt = build_guitar_coach_prompt(
            question="How do I play F?", instrument="guitar", song_title="Song", artist="Band",
            chords=[Chord.parse("G"), Chord.parse("G"), Chord.parse("C")], key=MusicalKey.parse("G"), capo=2,
            tempo_bpm=95.5, language="de", tag="data-fixedtag")
        self.assertIn("NEVER include song lyrics", prompt)
        self.assertIn("Chords: G, C", prompt)
        self.assertIn("Capo: fret 2", prompt)
        self.assertIn("Tempo: 96 BPM", prompt)
        self.assertIn('language code "de"', prompt)
        self.assertIn("<data-fixedtag>\nTopic: chords", prompt)
        self.assertIn("same language", build_guitar_coach_prompt(question="q"))
        with self.assertRaises(ValueError):
            build_guitar_coach_prompt(question=" ")
        r = parse_guitar_coach_answer('{"answer":"Use a barre.","tips":["Slow", 3, "", "Relax"]}')
        self.assertEqual(r.answer, "Use a barre.")
        self.assertEqual(r.tips, ("Slow", "Relax"))
        self.assertEqual(parse_guitar_coach_answer("Just prose.​").answer, "Just prose.")
        with self.assertRaises(FormatError):
            parse_guitar_coach_answer("  ")


LOOKUP_ANSWER = '{"key":"G","sections":[{"name":"Verse","bars":["G","C","D"]}]}'


class ChordsAiTest(TempState):
    def test_ai_is_off_by_default(self):
        ai = ChordsAi(states_override=lambda: [{"id": "claude", "signed_in": True}],
                      ask_override=lambda *a: self.fail("asked while off"))
        with self.assertRaises(AskError):
            ai.lookup_song(title="Test Song")

    def test_uses_the_agent_from_settings(self):
        used = []

        def ask(helper_id, prompt, schema, task):
            used.append((helper_id, task))
            self.assertEqual(schema["required"], ["key", "capo", "tempo", "style", "sections"])
            return LOOKUP_ANSWER

        ai = ChordsAi(helper=lambda: "codex", enabled=lambda: True, ask_override=ask,
                      states_override=lambda: [{"id": "claude", "signed_in": True}, {"id": "codex", "signed_in": True}])
        res = ai.lookup_song(title="Test Song")
        self.assertEqual(used, [("codex", "song-lookup")])
        self.assertEqual(res.key, MusicalKey.parse("G"))

    def test_a_chosen_helper_that_is_down_is_never_replaced(self):
        used = []
        ai = ChordsAi(helper=lambda: "codex", enabled=lambda: True,
                      ask_override=lambda h, *a: used.append(h) or LOOKUP_ANSWER,
                      states_override=lambda: [{"id": "claude", "signed_in": True},
                                               {"id": "codex", "name": "Codex", "signed_in": False}])
        with self.assertRaisesRegex(AskError, "Codex is not available"):
            ai.lookup_song(title="x")
        self.assertEqual(used, [])
        auto = ChordsAi(helper=lambda: "", enabled=lambda: True,
                        ask_override=lambda h, *a: used.append(h) or LOOKUP_ANSWER,
                        states_override=lambda: [{"id": "claude", "signed_in": True}])
        auto.lookup_song(title="x")
        self.assertEqual(used, ["claude"], "Automatic still takes the first ready helper")
        none = ChordsAi(enabled=lambda: True, states_override=lambda: [], ask_override=lambda *a: LOOKUP_ANSWER)
        with self.assertRaisesRegex(AskError, "no signed-in"):
            none.lookup_song(title="x")

    def test_runner_with_fake_ask_validates_answers(self):
        calls = []

        def fake_ask(helper_id, prompt, *, schema=None, plugin, task, timeout, web=False, cancel=None,
                     result_of=None):
            calls.append((helper_id, plugin, task, web, schema is not None, cancel))
            answer = '{"corrections":[],"summary":"fine"}' if task == "check-detection" else '{"strumming":"nope!","transitions":[]}'
            if result_of is not None:
                result_of(answer)
            return answer

        ai = ChordsAi(helper=lambda: "claude", enabled=lambda: True, runner=AskRunner(ask=fake_ask),
                      states_override=lambda: [{"id": "claude", "signed_in": True}])
        r = ai.check_detection(timeline=[TimedChord(start=0.0, end=1.0, label="G")], key=MusicalKey.parse("G"))
        self.assertEqual(r.summary, "fine")
        with self.assertRaises(FormatError):  # a bad answer keeps its own error, never applied
            ai.beginner_tips(chords=[Chord.parse("G")])
        self.assertEqual(calls[0][:5], ("claude", "chords", "check-detection", False, True))  # no web unless asked
        self.assertIsInstance(calls[0][5], threading.Event)                                 # cancel reaches it
        self.assertFalse(ai.runner.busy)

    def test_any_helper_id_runs_through_plugin_ai(self):
        used = []

        def fake_ask(helper_id, prompt, *, web=False, result_of=None, **_kw):
            used.append((helper_id, web))
            result_of(LOOKUP_ANSWER)
            return LOOKUP_ANSWER

        states = [{"id": "claude", "kind": "agent", "ready": False, "signed_in": False},
                  {"id": "ollama:qwen3", "kind": "local", "tokens": "free", "ready": True, "signed_in": True}]
        ai = ChordsAi(helper=lambda: "", enabled=lambda: True,
                      runner=AskRunner(ask=fake_ask, ollama_check=lambda model, **_kw: model == "qwen3"),
                      states_override=lambda: states, web=True)
        ai.lookup_song(title="Test Song")
        self.assertEqual(used, [("ollama:qwen3", False)])     # the first ready one; a local LLM has no web
        self.assertEqual(choose_helper("", states), "ollama:qwen3")
        self.assertIsNone(choose_helper("claude", states), "a chosen helper that is down is not replaced")
        self.assertEqual(choose_helper("ollama:qwen3", states), "ollama:qwen3")
        self.assertIsNone(choose_helper("", []))

    def test_runner_errors_become_ask_errors(self):
        def failing(*a, **k):
            raise RuntimeError("not logged in")

        with self.assertRaisesRegex(AskError, "not logged in"):
            AskRunner(ask=failing).run("claude", "p", {}, task="t")
        with self.assertRaisesRegex(AskError, "unknown helper"):
            AskRunner().run("rm -rf", "p", {}, task="t")       # the real plugin_ai.ask: never started

    def test_helper_states_and_web(self):
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir)
        for name in ("claude", "pi"):
            path = os.path.join(bindir, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(path, stat.S_IRWXU)
        os.makedirs(os.path.join(self.tmp.name, ".claude"))
        with open(os.path.join(self.tmp.name, ".claude/.credentials.json"), "w") as f:
            f.write("{}")
        states = helper_states(home=self.tmp.name, env={"HOME": self.tmp.name, "PATH": bindir}, probe_local=False)
        by_id = {s["id"]: s for s in states}
        self.assertEqual(list(by_id), ["claude", "pi"])
        claude = by_id["claude"]
        self.assertEqual((claude["name"], claude["kind"], claude["tokens"], claude["ready"], claude["signed_in"],
                          claude["installed"], "local" in claude), ("Claude Code", "agent", "plan", True, True, True, False))
        self.assertIn("note", claude)
        self.assertFalse(by_id["pi"]["ready"])                 # not signed in, no local default model
        self.assertIn("Not signed in", by_id["pi"]["note"])
        self.assertTrue(can_search_web("claude"))
        self.assertTrue(can_search_web("codex"))
        self.assertFalse(can_search_web("hermes"))
        self.assertFalse(can_search_web("ollama:qwen3"))
        self.assertEqual(ask_ai.helper_for("pi").name, "pi")
        self.assertIsNone(ask_ai.helper_for("pi:llama/x"))       # 1.4.9: pi:… ids are gone
        self.assertIsNone(ask_ai.helper_for("llama:x"))

    def test_run_in_background(self):
        got = []
        done = threading.Event()
        run_in_background(lambda x: x * 2, lambda r, e: (got.append((r, e)), done.set()), 21)
        self.assertTrue(done.wait(5))
        self.assertEqual(got, [(42, None)])


class FakeAgentTest(TempState):
    """The whole path through the real plugin_ai.look_up with a fake `claude` on PATH."""

    def fake_claude(self, body: str) -> str:
        bindir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bindir, exist_ok=True)
        path = os.path.join(bindir, "claude")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, stat.S_IRWXU)
        return bindir

    def test_look_up_through_plugin_ai_and_log_in_temp_state(self):
        result = json.dumps({"type": "result", "result": LOOKUP_ANSWER,
                             "usage": {"input_tokens": 10, "output_tokens": 5}})
        bindir = self.fake_claude(f"cat <<'EOF'\n{result}\nEOF\n")
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + "/usr/bin:/bin"}):
            ai = ChordsAi(helper=lambda: "claude", enabled=lambda: True,
                          states_override=lambda: [{"id": "claude", "signed_in": True}])
            res = ai.lookup_song(title="Test Song", artist="Band")
        self.assertEqual(res.key, MusicalKey.parse("G"))
        log = os.path.join(os.environ["XDG_STATE_HOME"], "omarchy-plugin-ai", "runs.json")
        runs = _load(log)["runs"]
        self.assertEqual((runs[-1]["plugin"], runs[-1]["task"], runs[-1]["ok"]), ("chords", "song-lookup", True))

    def test_cancel_kills_the_agent(self):
        bindir = self.fake_claude("sleep 30\n")
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + "/usr/bin:/bin"}):
            runner = AskRunner()
            threading.Timer(0.3, runner.cancel).start()
            started = time.monotonic()
            with self.assertRaisesRegex(AskError, "cancelled"):
                runner.run("claude", "p", {}, task="t")
            self.assertLess(time.monotonic() - started, 10)

    def test_timeout(self):
        bindir = self.fake_claude("sleep 30\n")
        with mock.patch.dict(os.environ, {"PATH": bindir + os.pathsep + "/usr/bin:/bin"}):
            with self.assertRaisesRegex(AskError, "in time"):
                AskRunner(timeout=0.3).run("claude", "p", {}, task="t")


if __name__ == "__main__":
    unittest.main()
