import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import scribe_files as files


class FileBrowserTests(unittest.TestCase):
    def setUp(self):
        scratch = files.ROOT / "_tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)
        self.remote = Mock()
        self.cancel = threading.Event()
        self.item = SimpleNamespace(filename="ink.nbk", st_mode=stat.S_IFREG, st_mtime=23, st_size=4)
        self.remote.lstat.return_value = self.item
        self.remote.getfo.side_effect = lambda p, f, **kwargs: f.write(b"TEST")

    def copy(self, name):
        files.copy_item(self.remote, name, self.dest, lambda msg: None, self.cancel)

    def test_folder_with_hidden_items_and_links(self):
        folder = SimpleNamespace(filename=".notebooks", st_mode=stat.S_IFDIR, st_size=0)
        link = SimpleNamespace(filename="link", st_mode=stat.S_IFLNK, st_size=0)
        self.remote.lstat.side_effect = [folder, self.item, self.item]
        self.remote.listdir_attr.return_value = [link, self.item]
        self.copy("/mnt/us/.notebooks")
        self.assertEqual((self.dest / ".notebooks/ink.nbk").read_bytes(), b"TEST")
        self.assertFalse((self.dest / ".notebooks/link").exists())

    def test_cancel_and_short_transfer_clean_up(self):
        self.item.st_size = 42
        with self.assertRaises(IOError):
            self.copy("/mnt/us/file")
        self.cancel.set()
        with self.assertRaises(InterruptedError):
            self.copy("/mnt/us/file")
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_no_overwrite_or_path_escape(self):
        self.copy("/mnt/us/file")
        with self.assertRaises(FileExistsError):
            self.copy("/mnt/us/file")
        with self.assertRaises(ValueError):
            files.child("/mnt/us", "../outside")
        self.assertFalse(files.allowed("/mnt/us/tailscale-kit/auth.key"))
        self.assertEqual(files.local_name("problem:1.pdf"), "problem_1.pdf")
