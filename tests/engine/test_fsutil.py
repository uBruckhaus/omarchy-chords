import os
import stat
import unittest

from engine import fsutil
from engine.protocol import EngineError

from .helpers import rmtree, temp_dir


class FsutilTest(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir("fs")

    def tearDown(self):
        rmtree(self.dir)

    def test_atomic_write_is_private_and_replaces_symlinks(self):
        target = os.path.join(self.dir, "a.bin")
        victim = os.path.join(self.dir, "victim")
        with open(victim, "wb") as f:
            f.write(b"keep")
        os.symlink(victim, target)
        fsutil.write_atomic(target, b"new")
        with open(victim, "rb") as f:
            self.assertEqual(f.read(), b"keep")
        st = os.lstat(target)
        self.assertTrue(stat.S_ISREG(st.st_mode))
        self.assertEqual(st.st_mode & 0o777, 0o600)
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"new")
        self.assertEqual(len(os.listdir(self.dir)), 2, "no temp left")

    def test_symlinked_dir_and_symlinked_file_are_refused(self):
        link = os.path.join(self.dir, "link")
        os.symlink(self.dir, link)
        with self.assertRaises(EngineError) as c:
            fsutil.check_real_dir(link)
        self.assertEqual(c.exception.code, "io")
        with self.assertRaises(EngineError):
            fsutil.write_atomic(os.path.join(link, "x"), b"x")
        real = os.path.join(self.dir, "real")
        with open(real, "wb") as f:
            f.write(b"x")
        f2 = os.path.join(self.dir, "f")
        os.symlink(real, f2)
        self.assertFalse(fsutil.is_regular_nonempty(f2))
        self.assertTrue(fsutil.is_regular_nonempty(real))
        empty = os.path.join(self.dir, "empty")
        open(empty, "wb").close()
        self.assertFalse(fsutil.is_regular_nonempty(empty))

    def test_cleanup_removes_temps_in_flight(self):
        fd, tmp = fsutil.create_temp(os.path.join(self.dir, "audio.m4a"))
        os.close(fd)
        self.assertTrue(os.path.exists(tmp))
        name = os.path.basename(tmp)
        self.assertTrue(name.startswith(".audio.m4a.") and name.endswith(".part"), name)
        self.assertEqual(os.stat(tmp).st_mode & 0o777, 0o600)
        fsutil.cleanup_where(lambda p: p.startswith(self.dir))
        self.assertFalse(os.path.exists(tmp))
        self.assertNotIn(tmp, fsutil.temps_in_flight())

    def test_signal_cleanup_never_blocks_on_the_temps_lock(self):
        # agy H2 / CR L8: SIGTERM while the main thread holds _TEMPS_LOCK
        # (inside cleanup_all) must still clean up and return.
        import threading
        fd, tmp = fsutil.create_temp(os.path.join(self.dir, "rec.wav"))
        os.close(fd)
        self.assertTrue(fsutil._TEMPS_LOCK.acquire(timeout=1))
        try:
            done = threading.Event()
            t = threading.Thread(target=lambda: (fsutil.cleanup_all_now(), done.set()), daemon=True)
            t.start()
            self.assertTrue(done.wait(2.0), "cleanup_all_now blocked on the held lock")
        finally:
            fsutil._TEMPS_LOCK.release()
        self.assertFalse(os.path.exists(tmp))
        fsutil.cleanup_all_now()  # with the lock free it also empties the list
        self.assertNotIn(tmp, fsutil.temps_in_flight())

    def test_temp_is_created_exclusively_and_never_follows_a_symlink(self):
        target = os.path.join(self.dir, "audio.wav")
        fd, tmp = fsutil.create_temp(target)
        os.close(fd)
        fsutil.discard(tmp)
        # A planted symlink at the temp name is not followed (O_EXCL|O_NOFOLLOW).
        victim = os.path.join(self.dir, "victim")
        open(victim, "wb").close()
        os.symlink(victim, tmp)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with self.assertRaises(OSError):
            os.open(tmp, flags, 0o600)

    def test_trailing_slash_dot_and_dotdot_do_not_hide_a_symlink(self):
        outside = os.path.join(self.dir, "outside")
        os.makedirs(os.path.join(outside, "sub"))
        link = os.path.join(self.dir, "link")
        os.symlink(outside, link)
        for p in ("link/", "link/.", "link/./", "link/sub/.."):
            path = f"{self.dir}/{p}"
            with self.assertRaises(EngineError, msg=p) as c:
                fsutil.check_real_dir(path)
            self.assertEqual(c.exception.code, "io")
            with self.assertRaises(EngineError, msg=p):
                fsutil.ensure_real_dir(path)
        self.assertEqual(fsutil.clean_dir("/a/./b/"), "/a/b")
        self.assertEqual(fsutil.clean_dir("/"), "/")
        with self.assertRaises(EngineError):
            fsutil.clean_dir("")
        fsutil.check_real_dir(f"{self.dir}/outside/")

    def test_ensure_real_dir_creates_private_dirs(self):
        d = os.path.join(self.dir, "a", "b")
        fsutil.ensure_real_dir(d)
        self.assertTrue(os.path.isdir(d))
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(self.dir, "a")).st_mode & 0o777, 0o700)
        f = os.path.join(self.dir, "file")
        open(f, "wb").close()
        with self.assertRaises(EngineError):
            fsutil.ensure_real_dir(f)

    def test_read_bounded(self):
        p = os.path.join(self.dir, "x.json")
        with open(p, "wb") as f:
            f.write(b"x" * 100)
        self.assertEqual(fsutil.read_bounded(p, 100), b"x" * 100)
        self.assertIsNone(fsutil.read_bounded(p, 99))
        link = os.path.join(self.dir, "l.json")
        os.symlink(p, link)
        self.assertIsNone(fsutil.read_bounded(link, 1000))


if __name__ == "__main__":
    unittest.main()
