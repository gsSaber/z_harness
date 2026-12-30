"""Synthetic fixtures for the SWE tools. No Docker or model calls are needed."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from harness_v27.swe_tools import SweTools


class FixtureBox:
    """Run the fixed editor in a fresh interpreter with only synthetic files."""

    def __init__(self, root):
        self.root = root

    def raw(self, argv, *, data, timeout):
        assert argv[:5] == ["/usr/bin/python3", "-I", "-S", "-B", "-c"]
        assert len(argv) == 6 and timeout == 60
        script = argv[-1]
        assert script.count('ROOT = Path("/")') == 1
        script = script.replace('ROOT = Path("/")', "ROOT = Path(sys.argv[1])")
        return subprocess.run(
            [sys.executable, *argv[1:-1], script, str(self.root)],
            input=data,
            capture_output=True,
            cwd=self.root,
            timeout=10,
            check=False,
        )


class SWEEditorTest(TestCase):
    def setUp(self):
        wd = TemporaryDirectory()
        self.addCleanup(wd.cleanup)
        self.base = Path(wd.name)
        self.repo = self.base / "testbed"
        self.repo.mkdir()
        (self.base / "tmp").mkdir()
        (self.base / ".dockerenv").touch()
        self.box = FixtureBox(self.base)
        self.tools = SweTools(self.box)
        self.src = self.repo / "source.cpp"
        self.src.write_bytes(b"int main() {\n\treturn 0;\n}\n")

    def call(self, cmd, name="source.cpp", **kw):
        return self.tools.editor({"command": cmd, "path": "/testbed/" + name, **kw})

    def test_view_numbering_and_long_output_preserves_tail(self):
        text = self.call("view", view_range=[2, -1])
        self.assertIn("     2\t        return 0;", text)
        self.assertIn("     3\t}", text)
        self.assertNotIn("int main", text)
        self.src.write_text("BEGIN\n" + "x" * 24000 + "\nEND")
        text = self.call("view")
        self.assertIn("BEGIN", text)
        self.assertIn("END", text)
        self.assertNotIn("clipped", text)
        with self.assertRaises(ValueError):
            self.call("view", view_range=[2, 10])

    def test_unique_replacement_insert_and_persistent_undo(self):
        self.src.chmod(0o755)
        original = self.src.read_bytes()
        self.call("str_replace", old_str="return 0;", new_str="return 1;")
        replaced = self.src.read_bytes()
        self.assertIn(b"return 1;", replaced)
        self.call("insert", insert_line=0, new_str="// header")
        self.assertTrue(self.src.read_text().startswith("// header\nint main"))
        self.call("undo_edit")
        self.assertEqual(self.src.read_bytes(), replaced)
        self.call("undo_edit")
        self.assertEqual(self.src.read_bytes(), original)
        self.assertEqual(self.src.stat().st_mode & 0o777, 0o755)
        self.assertEqual(list(self.repo.iterdir()), [self.src])
        with self.assertRaisesRegex(ValueError, "No edit history"):
            self.call("undo_edit")

    def test_create_is_exclusive_and_text_is_always_literal(self):
        name = "spaced $(touch marker) 'quoted'"
        body = "new file\n$(touch marker)\n\u4e2d\u6587\n"
        self.call("create", name, file_text=body)
        self.assertEqual((self.repo / name).read_text(), body)
        self.assertFalse((self.base / "marker").exists())
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.call("create", name, file_text="other")
        self.call("undo_edit", name)
        self.assertFalse((self.repo / name).exists())

    def test_failed_replacements_and_invalid_insert_leave_no_history(self):
        self.src.write_text("same\nsame\nunique")
        for kw in (
            dict(old_str="same", new_str="other"),
            dict(old_str="unique", new_str="unique"),
            dict(old_str="missing"),
        ):
            with self.assertRaisesRegex(ValueError, "No replacement"):
                self.call("str_replace", **kw)
        with self.assertRaises(ValueError):
            self.call("insert", insert_line=12, new_str="unused")
        self.assertEqual(self.src.read_text(), "same\nsame\nunique")
        with self.assertRaisesRegex(ValueError, "No edit history"):
            self.call("undo_edit")

    def test_directory_depth_hidden_files_and_special_paths(self):
        name = "src; touch marker"
        nested = self.repo / name
        (nested / "dir").mkdir(parents=True)
        (nested / "dir" / "inner.h").touch()
        (nested / ".secret").touch()
        (nested / "public.h").touch()
        listing = self.call("view", name)
        self.assertIn("inner.h", listing)
        self.assertNotIn(".secret", listing)
        self.assertFalse((self.base / "marker").exists())
        self.assertNotIn("inner.h", self.call("view", ""))
        with self.assertRaises(ValueError):
            self.call("view", name, view_range=[1, 4])

    def test_reject_links_fifos_and_aliases_to_hidden_metadata(self):
        hidden = self.repo / ".git"
        hidden.mkdir()
        (hidden / "config").write_text("do not edit")
        (self.repo / "alias").symlink_to(hidden, target_is_directory=True)
        (self.repo / "redirect").symlink_to(hidden / "config")
        os.link(hidden / "config", self.repo / "hard")
        os.mkfifo(self.repo / "pipe")
        (self.repo / "dangling").symlink_to(self.base / "outside")
        for name in (".git/config", "alias/config", "redirect", "hard", "pipe"):
            with self.assertRaises(ValueError):
                self.call("view", name)
        with self.assertRaises(ValueError):
            self.call("create", "dangling", file_text="other")
        with self.assertRaises(ValueError):
            self.call("create", "alias/hidden", file_text="other")
        self.assertFalse((self.base / "outside").exists())
        self.assertEqual((hidden / "config").read_text(), "do not edit")
        self.assertFalse((hidden / "hidden").exists())

    def test_undo_is_scoped_and_does_not_overwrite_bash_edits(self):
        self.call("insert", insert_line=1, new_str="// test")
        new = SweTools(self.box)
        with self.assertRaisesRegex(ValueError, "No edit history"):
            new.editor({"command": "undo_edit", "path": "/testbed/source.cpp"})
        self.src.write_text("bash change")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            self.call("undo_edit")
        self.assertEqual(self.src.read_text(), "bash change")

    def test_invalid_arguments_rejected_before_container(self):
        box = Mock()
        tools = SweTools(box)
        for path in (
            "foo",
            "/etc/passwd",
            "/testbed/../root",
            "/testbed/.git/a",
            "/tmp/.swe-editor-foo",
            "/testbed/test\nfoo",
            "/testbed/s\x00rc",
        ):
            with self.assertRaises(ValueError):
                tools.editor({"command": "view", "path": path})
        for kw in (
            {"command": "submit"},
            {"command": "view", "view_range": [True, -1]},
            {"command": "insert", "insert_line": False, "new_str": "hello"},
            {"command": "view", "command_line": "injected"},
            {"command": "create"},
            {"command": "str_replace", "old_str": None},
        ):
            with self.assertRaises(ValueError):
                tools.editor({"path": "/testbed/a", **kw})
        box.raw.assert_not_called()

    def test_model_data_sent_only_on_stdin(self):
        fake = Mock()
        fake.raw.return_value = subprocess.CompletedProcess([], 0, b"ok", b"")
        args = {
            "command": "create",
            "path": "/tmp/my_rare_path",
            "file_text": "literal_harness_test",
        }
        self.assertEqual(SweTools(fake).editor(args), "ok")
        call = fake.raw.call_args
        self.assertNotIn("literal_harness_test", str(call.args))
        self.assertNotIn("my_rare_path", str(call.args))
        self.assertEqual(json.loads(call.kwargs["data"])[1], args)

    def test_submit_first_reviews_then_submits_latest_diff(self):
        fake = Mock()
        tools = SweTools(fake)
        done, text = tools.submit(b"old\n<<SWE_AGENT_SUBMISSION>>")
        self.assertFalse(done)
        self.assertIn("Review the patch below before final submission.", text)
        self.assertIn("old\n<<SWE_AGENT_SUBMISSION>>", text)
        self.assertIn("Call submit again when ready.", text)
        done, text = tools.submit(b"final")
        self.assertTrue(done)
        self.assertEqual(
            text, "<<SWE_AGENT_SUBMISSION>>\nfinal\n<<SWE_AGENT_SUBMISSION>>\n"
        )
        fake.raw.assert_not_called()
