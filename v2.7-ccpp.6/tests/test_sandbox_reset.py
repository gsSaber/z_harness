"""Run the replica reset against a disposable Git repo without Docker."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from harness_v27.sandbox import Box


class ReplicaReset(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.box = Box("fixture")
        self.box.raw = self.run_local
        self.box.must(["git", "init", "-q"])
        (self.repo / "file.cpp").write_text("original\n")
        self.box.must(["git", "add", "file.cpp"])
        self.box.must(
            [
                "git",
                "-c",
                "user.email=test@localhost",
                "-c",
                "user.name=Test",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "baseline",
            ]
        )
        self.box.head = self.box.must(["git", "rev-parse", "HEAD"]).decode().strip()
        self.mount = self.repo / "mnt_tmp"
        self.mount.mkdir()
        self.mounts = self.repo / ".git" / "mountinfo"
        self.mounts.write_text("31 8 0:5 / /testbed/mnt_tmp rw - tmpfs tmpfs rw\n")

    def run_local(self, argv, data=None, timeout=20):
        args = [arg.replace("/proc/self/mountinfo", ".git/mountinfo") for arg in argv]
        return subprocess.run(
            args,
            input=data,
            timeout=timeout,
            cwd=self.repo,
            capture_output=True,
            check=False,
        )

    def test_empty_mount_preserved_without_excluding_other_paths(self):
        src = self.repo / "file.cpp"
        src.write_text("candidate\n")
        patch = self.box.diff()
        src.write_text("unrelated edit\n")
        scratch = self.repo / "subdir" / "mnt_tmp"
        scratch.mkdir(parents=True)
        (scratch / ".hidden").touch()
        self.box.reset(patch)
        self.assertTrue(self.mount.is_dir())
        self.assertFalse(scratch.exists())
        self.assertEqual(src.read_text(), "candidate\n")
        self.assertEqual(self.box.diff(), patch)

    def test_ordinary_same_name_is_cleaned(self):
        self.mounts.write_text("31 8 0:5 / /testbed/mnt_tmp2 rw - tmpfs tmpfs rw\n")
        (self.mount / "scratch").touch()
        self.box.reset()
        self.assertFalse(self.mount.exists())

    def test_dirty_mount_refuses_before_reset_or_apply(self):
        marker = self.mount / ".hidden"
        marker.write_text("keep")
        self.box.must(["git", "add", "-N", "mnt_tmp/.hidden"])
        with self.assertRaisesRegex(ValueError, "nonempty"):
            self.box.reset(b"invalid")
        self.assertEqual(marker.read_text(), "keep")

    def test_unrelated_failures_still_propagate(self):
        with self.assertRaises(ValueError):
            self.box.reset(b"not a patch")
        self.box.head = "not-a-commit"
        with self.assertRaises(ValueError):
            self.box.reset()
