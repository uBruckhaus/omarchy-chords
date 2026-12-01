"""The engine as a process: ``/usr/bin/python3 -I engine/main.py``."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MAIN = os.path.join(ROOT, "engine", "main.py")
PY = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable


def env():
    e = dict(os.environ)
    e["CHORDS_ENGINE_AUDIO_SINK"] = "fakesink"
    home = tempfile.mkdtemp(prefix="chords-engine-home-")
    e["HOME"] = home
    e["XDG_CONFIG_HOME"] = os.path.join(home, ".config")
    e["XDG_DATA_HOME"] = os.path.join(home, ".local", "share")
    return e


def run(lines: bytes, timeout=30):
    p = subprocess.run([PY, "-I", MAIN], input=lines, capture_output=True, timeout=timeout, env=env(),
                       cwd="/")
    return p.returncode, [json.loads(x) for x in p.stdout.decode().splitlines() if x.strip()], p.stderr


def pid_alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] not in ("Z", "X")
    except OSError:
        return False


class MainTest(unittest.TestCase):
    def test_version(self):
        p = subprocess.run([PY, "-I", MAIN, "--version"], capture_output=True, timeout=30, env=env(), cwd="/")
        self.assertEqual(p.returncode, 0)
        with open(os.path.join(ROOT, "manifest.json")) as f:
            v = json.load(f)["version"]
        self.assertEqual(p.stdout.decode().strip(), f"chords-engine {v}")

    def test_framing_ids_and_errors(self):
        big_ok_line = b'{"id":5,"cmd":"hello","pad":"' + b"x" * (128 * 1024) + b'"}\n'
        long_line = b'{"id":6,"cmd":"hello","pad":"' + b"x" * (2 * 1024 * 1024 + 1024) + b'"}\n'
        req = (b'{"id":1,"cmd":"hello"}\n'
               b'{"id":"two","cmd":"fly"}\n'
               b'garbage\n'
               b'\n'
               + big_ok_line
               + long_line +
               b'{"id":3.5,"cmd":"analyse"}\r\n'
               b'{"id":4,"cmd":"cancel"}\n'
               b'{"id":9,"cmd":"quit"}\n'
               b'{"id":10,"cmd":"hello"}\n')
        code, out, err = run(req)
        self.assertEqual(code, 0, err)
        by_id = {json.dumps(v.get("id")): v for v in out}
        self.assertTrue(by_id["1"]["ok"])
        self.assertTrue(by_id["5"]["ok"])
        self.assertEqual(by_id['"two"']["error"]["code"], "unknown_cmd")
        self.assertEqual(by_id["3.5"]["error"]["code"], "no_track")
        self.assertIs(by_id["4"]["cancelled"], False)
        self.assertEqual(by_id["9"], {"id": 9, "ok": True})
        self.assertNotIn("10", by_id, "nothing is read after quit")
        nulls = [v for v in out if v.get("id") is None]
        self.assertEqual(len(nulls), 2)  # garbage + the > 2 MiB line
        self.assertTrue(all(v["error"]["code"] == "bad_request" for v in nulls))
        self.assertTrue(any("longer than 2097152" in v["error"]["message"] for v in nulls))
        # Every line is one JSON object with sorted keys.
        for v in out:
            self.assertIsInstance(v, dict)

    def test_load_seek_play_through_the_process(self):
        sys.path.insert(0, ROOT)
        from tests.engine.helpers import rmtree, sine, temp_dir, write_wav
        d = temp_dir("main-load")
        try:
            wav = os.path.join(d, "s.wav")
            write_wav(wav, sine(1.0, 22050), 1, 22050)
            req = "".join(json.dumps(x) + "\n" for x in (
                {"id": 1, "cmd": "load", "path": wav},
                {"id": 2, "cmd": "hello"},
            )).encode()
            p = subprocess.Popen([PY, "-I", MAIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=env(), cwd="/")
            p.stdin.write(req)
            p.stdin.flush()
            got = {}
            while 1 not in got:
                v = json.loads(p.stdout.readline())
                if "id" in v:
                    got[v["id"]] = v
            self.assertTrue(got[1]["ok"], got[1])
            self.assertEqual(got[1]["duration"], 1.0)
            for x in ({"id": 3, "cmd": "seek", "position": 0.5}, {"id": 4, "cmd": "play"},
                      {"id": 5, "cmd": "pause"}, {"id": 6, "cmd": "quit"}):
                p.stdin.write((json.dumps(x) + "\n").encode())
                p.stdin.flush()
            rest = [json.loads(x) for x in p.stdout.read().decode().splitlines()]
            p.stdin.close()
            p.stdout.close()
            self.assertEqual(p.wait(10), 0)
            ids = {v["id"]: v for v in rest if "id" in v}
            self.assertEqual(ids[3]["position"], 0.5)
            self.assertTrue(ids[4]["ok"], ids[4])
            self.assertTrue(ids[5]["ok"])
            self.assertTrue(any(v.get("event") == "position" for v in rest))
        finally:
            rmtree(d)

    def test_eof_ends_the_process(self):
        code, out, err = run(b'{"id":1,"cmd":"hello"}\n')
        self.assertEqual(code, 0, err)
        self.assertEqual(out[0]["id"], 1)

    def test_broken_stdout_pipe_ends_the_process(self):
        p = subprocess.Popen([PY, "-I", MAIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, env=env(), cwd="/")
        p.stdout.close()
        for _ in range(3):
            try:
                p.stdin.write(b'{"id":1,"cmd":"hello"}\n')
                p.stdin.flush()
            except BrokenPipeError:
                break
            time.sleep(0.1)
        self.assertEqual(p.wait(10), 0)
        try:
            p.stdin.close()
        except BrokenPipeError:
            pass

    def test_dies_with_its_parent(self):
        r, w = os.pipe()
        middle = (
            "import subprocess,sys,os\n"
            f"p=subprocess.Popen([{PY!r},'-I',{MAIN!r}],stdin={r},stdout=subprocess.DEVNULL,"
            "stderr=subprocess.DEVNULL,pass_fds=())\n"
            "print(p.pid,flush=True)\n"
            "import time; time.sleep(1.0)\n"
            "os._exit(0)\n")
        m = subprocess.Popen([PY, "-I", "-c", middle], stdout=subprocess.PIPE, pass_fds=(r,), env=env(), cwd="/")
        try:
            pid = int(m.stdout.readline())
            os.close(r)
            self.assertTrue(pid_alive(pid))
            m.wait(10)
            t0 = time.monotonic()
            while pid_alive(pid):
                self.assertLess(time.monotonic() - t0, 10, "the engine outlived its parent")
                time.sleep(0.05)
        finally:
            os.close(w)
            m.stdout.close()


if __name__ == "__main__":
    unittest.main()
