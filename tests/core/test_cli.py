"""Port of the CLI group of engine_ai_cli_test.dart, plus the chords-core launcher."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from chords.cli import CliArgs, run_cli
from chords.paths import ChordsPaths

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="chords-cli-test-")
        self.paths = ChordsPaths(home=self.tmp, config=os.path.join(self.tmp, "config"),
                                 data=os.path.join(self.tmp, "data"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, args, stdin_text=None):
        buf = io.StringIO()
        code = run_cli(args, stdout=buf, stdin_text=stdin_text, paths=self.paths)
        return code, json.loads(buf.getvalue())

    def test_parse_simplify_shape(self):
        c1, j1 = self.run_cli(["parse", "--text", "{title: Demo}\n[Bb]One [Eb]two [F]three"])
        self.assertEqual(c1, 0)
        self.assertTrue(j1["ok"])
        self.assertEqual(j1["format"], "chordPro")
        self.assertEqual(j1["song"]["title"], "Demo")
        self.assertIn("{title: Demo}", j1["chordpro"])

        c2, j2 = self.run_cli(["simplify", "--text", "[Bb]One [Eb]two [F]three [Gm]four", "--reduce"])
        self.assertEqual(c2, 0)
        self.assertEqual((j2["capo"], j2["shift"]), (3, -3))

        c3, j3 = self.run_cli(["shape", "C"])
        self.assertEqual(c3, 0)
        self.assertEqual(j3["shape"]["frets"], [-1, 3, 2, 0, 1, 0])
        self.assertEqual(j3["pitch_classes"], [0, 4, 7])

        c4, j4 = self.run_cli(["shape", "NotAChord"])
        self.assertEqual(c4, 1)
        self.assertFalse(j4["ok"])

        c5, j5 = self.run_cli(["unknown-cmd"])
        self.assertEqual((c5, j5["error"]), (2, "usage"))

        c6, j6 = self.run_cli([])
        self.assertEqual((c6, j6["ok"]), (2, True))
        c7, _ = self.run_cli(["--help"])
        self.assertEqual(c7, 0)

    def test_parse_from_stdin_and_file(self):
        code, out = self.run_cli(["parse"], stdin_text="G   C\nHello world")
        self.assertEqual((code, out["format"]), (0, "chordsOverLyrics"))
        sheet = os.path.join(self.tmp, "s.cho")
        with open(sheet, "w") as f:
            f.write("{title: From File}\n[G]x")
        code, out = self.run_cli(["parse", sheet])
        self.assertEqual(out["song"]["title"], "From File")
        code, out = self.run_cli(["parse", os.path.join(self.tmp, "missing.cho")])
        self.assertEqual((code, out["error"]), (1, "io"))
        code, out = self.run_cli(["parse", "--text", "x", "--format", "weird"])
        self.assertEqual((code, out["error"]), (2, "usage"))

    def test_library_commands_end_to_end(self):
        c, j = self.run_cli(["library", "add", "--title", "CLI Song", "--artist", "CLI Band", "--text",
                             "[G]Hello [D]world", "--tag", "folk,easy", "--favourite"])
        self.assertEqual(c, 0)
        eid = j["entry"]["id"]
        self.assertEqual(j["entry"]["tags"], ["folk", "easy"])
        self.assertTrue(j["entry"]["favourite"])
        self.assertTrue(os.path.isdir(os.path.join(self.paths.library_dir, eid)))

        c, j = self.run_cli(["songs", "list", "--favourite", "--tag", "folk"])
        self.assertEqual((c, len(j["entries"])), (0, 1))
        c, j = self.run_cli(["library", "list", "--sort", "bogus"])
        self.assertEqual(c, 2)

        c, j = self.run_cli(["library", "show", eid])
        self.assertEqual(c, 0)
        self.assertEqual(j["entry"]["id"], eid)
        self.assertIn("song", j)
        self.assertEqual(j["practice"], {"speed": 1.0, "progress": 0.0})
        self.assertGreater(j["size_bytes"], 0)

        c, j = self.run_cli(["library", "rename", eid, "--title", "Renamed CLI Song"])
        self.assertEqual((c, j["entry"]["title"]), (0, "Renamed CLI Song"))
        c, j = self.run_cli(["library", "rename", eid])
        self.assertEqual(c, 2)

        c, j = self.run_cli(["library", "tag", eid, "--add", "rock"])
        self.assertEqual(j["entry"]["tags"], ["folk", "easy", "rock"])
        c, j = self.run_cli(["library", "tag", eid, "--remove", "EASY"])
        self.assertEqual(j["entry"]["tags"], ["folk", "rock"])
        c, j = self.run_cli(["library", "tag", eid, "--set", "a,b"])
        self.assertEqual(j["entry"]["tags"], ["a", "b"])

        c, j = self.run_cli(["library", "favourite", eid])
        self.assertFalse(j["entry"]["favourite"])
        c, j = self.run_cli(["library", "favourite", eid, "on"])
        self.assertTrue(j["entry"]["favourite"])

        c, j = self.run_cli(["library", "remove-audio", eid])
        self.assertEqual(c, 0)
        self.assertNotIn("audio_file", j["entry"])

        c, j = self.run_cli(["library", "size", eid])
        self.assertEqual((c, j["id"]), (0, eid))
        self.assertGreater(j["size_bytes"], 0)

        c, _ = self.run_cli(["library", "delete", eid])
        self.assertEqual(c, 0)
        c, j = self.run_cli(["library", "trash"])
        self.assertEqual((c, len(j["trash"])), (0, 1))
        c, j = self.run_cli(["library", "undo", eid])
        self.assertEqual((c, j["entry"]["id"]), (0, eid))
        c, j = self.run_cli(["library", "size"])
        self.assertEqual(c, 0)
        self.assertGreater(j["total_size_bytes"], 0)

        c, j = self.run_cli(["library", "show", "no-such-id"])
        self.assertEqual((c, j["error"]), (1, "not_found"))
        c, j = self.run_cli(["library", "show"])
        self.assertEqual((c, j["error"]), (2, "usage"))
        c, j = self.run_cli(["library", "add", "--title", "X", "--source", "weird"])
        self.assertEqual((c, j["error"]), (1, "invalid"))
        c, j = self.run_cli(["library", "nope"])
        self.assertEqual(c, 2)

    def test_args_parser(self):
        args = CliArgs(["library", "add", "--title=A b", "--tag", "x", "--tag", "y", "--favourite", "word", "--reduce"])
        self.assertEqual(args.words, ["library", "add", "word"])
        self.assertEqual(args.one("title"), "A b")
        self.assertEqual(args.all("tag"), ["x", "y"])
        self.assertEqual(args.one("favourite"), "on")
        self.assertTrue(args.has("reduce"))

    def test_launcher_runs_isolated_with_temp_home(self):
        launcher = os.path.join(ROOT, "chords-core")
        self.assertTrue(os.access(launcher, os.X_OK))
        env = {"PATH": "/usr/bin:/bin", "HOME": self.tmp, "XDG_DATA_HOME": os.path.join(self.tmp, "share")}
        for argv in (["shape", "G"], ["library", "list"]):
            proc = subprocess.run([launcher, *argv], capture_output=True, text=True, env=env, cwd="/", timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["ok"])
        # -I implies -P (no cwd on sys.path), so -m is checked without it
        proc = subprocess.run(["/usr/bin/python3", "-m", "chords.cli", "shape", "Am"], capture_output=True,
                              text=True, env=env, cwd=ROOT, timeout=60)
        self.assertEqual(json.loads(proc.stdout)["chord"], "Am")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".local")))


if __name__ == "__main__":
    unittest.main()
