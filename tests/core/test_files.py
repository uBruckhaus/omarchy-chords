"""chords.files: private folders, atomic writes, bounded no-follow reads."""

import os
import stat
import tempfile
import unittest

from chords import files


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_xdg_paths(self):
        env = {"HOME": "/h", "XDG_CONFIG_HOME": "relative", "XDG_DATA_HOME": "/d"}
        self.assertEqual(files.xdg_config_home(env), "/h/.config")
        self.assertEqual(files.xdg_data_home(env), "/d")
        self.assertEqual(files.user_home({"HOME": ""}), "/")

    def test_private_folder_and_atomic_write(self):
        folder = os.path.join(self.root, "a", "b")
        files.make_private_folder(folder)
        self.assertEqual(stat.S_IMODE(os.lstat(folder).st_mode), 0o700)
        files.require_private_folder(folder)
        target = os.path.join(folder, "x.json")
        files.atomic_private_write(target, "one")
        files.atomic_private_write(target, "two", private_folder=True)
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)
        self.assertEqual(files.read_regular_no_follow(target), "two")
        self.assertEqual(os.listdir(folder), ["x.json"])

    def test_symlinks_are_refused(self):
        real = os.path.join(self.root, "real")
        os.mkdir(real)
        link = os.path.join(self.root, "link")
        os.symlink(real, link)
        with self.assertRaises(FileExistsError):
            files.make_private_folder(link)
        secret = os.path.join(self.root, "secret")
        with open(secret, "w") as handle:
            handle.write("s")
        flink = os.path.join(self.root, "flink")
        os.symlink(secret, flink)
        self.assertIsNone(files.read_regular_bytes(flink))
        self.assertEqual(files.read_regular_bytes(flink, follow=True), b"s")
        self.assertFalse(files.chmod_path(flink, 0o600))
        with self.assertRaises(FileExistsError):
            files.write_new_private(flink, b"x")

    def test_bounded_read(self):
        path = os.path.join(self.root, "big")
        with open(path, "wb") as handle:
            handle.write(b"x" * 100)
        self.assertIsNone(files.read_regular_bytes(path, max_bytes=99))
        self.assertEqual(len(files.read_regular_bytes(path, max_bytes=100)), 100)
        os.mkfifo(os.path.join(self.root, "fifo"))
        self.assertIsNone(files.read_regular_bytes(os.path.join(self.root, "fifo"), follow=True))
        self.assertEqual(files.read_regular_no_follow(os.path.join(self.root, "missing")), "")


if __name__ == "__main__":
    unittest.main()
