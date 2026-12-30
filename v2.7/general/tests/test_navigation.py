"""Offline navigation tests. Language checks run only on small generated fixtures."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from harness.navigation import navigate


class NavigationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.env = dict(
            os.environ,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GOTOOLCHAIN="local",
            GOPROXY="off",
            GOSUMDB="off",
        )
        self.assertEqual(self.run_tool(["git", "init", "-q"])[0], 0)
        self.write("src/worker.py", "def run(x):\n    return x\nrun('ok')\n")
        self.write("other.py", "import src.worker\nsrc.worker.run(None)\n")

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        return file

    def run_tool(self, argv, timeout=20):
        result = subprocess.run(
            argv,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return result.returncode, result.stdout, result.stderr

    def test_literal_search_handles_shell_and_git_metacharacters(self):
        text = "-e ' $(touch OWNED) ; ^.* [ab] --"
        self.write("-f $.txt", text + "\n")
        got = navigate(self.run_tool, text, "-f $.txt")
        self.assertIn(text, got)
        self.assertFalse((self.root / "OWNED").exists())
        self.assertIn("No literal matches", navigate(self.run_tool, "^.*run"))
        self.assertNotIn("other.py", navigate(self.run_tool, "run", "src"))
        self.assertIn("worker.py:1:", navigate(self.run_tool, "run", "src"))

    def test_read_paginates_without_changing_the_hash(self):
        f = self.write(
            "src/file with space", "".join(f"row-{i}\n" for i in range(1, 121))
        )
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        got = navigate(self.run_tool, "", "src/file with space", "read", 4)
        self.assertIn("sha256=" + digest, got)
        self.assertIn("4  row-4", got)
        self.assertIn("103  row-103", got)
        self.assertNotIn("row-104", got)
        self.assertNotIn("row-3\n", got)
        self.assertIn(
            "[end of file]",
            navigate(self.run_tool, "", "src/file with space", "read", 121),
        )
        self.assertIn("requires a file", navigate(self.run_tool, "", "src", "read"))

    def test_binary_empty_and_non_ascii_files(self):
        self.write("empty", "")
        self.write("binary", "not\0a text file")
        self.write("名字.txt", "支持中文\n")
        self.assertIn(
            "sha256=" + hashlib.sha256(b"").hexdigest(),
            navigate(self.run_tool, "", "empty", "read"),
        )
        self.assertIn("text file", navigate(self.run_tool, "", "binary", "read"))
        self.assertIn("支持中文", navigate(self.run_tool, "", "名字.txt", "read"))

    def test_path_validation_never_uses_the_runner(self):
        def unexpected(*args, **kwargs):
            self.fail("invalid request invoked a command")

        for value in (
            "..",
            "../repo",
            "a/b/../../../x",
            "/tmp",
            ".git/HEAD",
            "./.GIT/config",
            "a/.git/config",
            "a\nb",
            "",
            None,
        ):
            with self.subTest(value=value):
                self.assertIn("Invalid path", navigate(unexpected, "q", value))
        for value in ("a\nb", "a\0b", "a" * 1025, None):
            self.assertIn("Invalid query", navigate(unexpected, value))
        for value in (-1, 0, "1", True, 10**10):
            self.assertIn("Invalid line", navigate(unexpected, "", "x", "read", value))
        self.assertIn(
            "Invalid import path",
            navigate(unexpected, "importers:./../../etc", mode="go"),
        )
        self.assertIn(
            "Invalid import path", navigate(unexpected, "importers:/tmp", mode="go")
        )
        self.assertIn("Provide a symbol", navigate(unexpected, "run;touch", mode="go"))

    def test_symlinks_and_special_files_cannot_escape_the_repo(self):
        outside = self.root.parent / "outside.py"
        outside.write_text("def sneaky(): pass\n")
        (self.root / "alias.py").symlink_to(outside)
        (self.root / "alias-dir").symlink_to(outside.parent, target_is_directory=True)
        for path in ("alias.py", "alias-dir/outside.py"):
            for mode in ("search", "read", "python", "go"):
                result = navigate(self.run_tool, "sneaky", path, mode)
                self.assertIn("Refused symbolic link", result)
        os.mkfifo(self.root / "pipe")
        self.assertIn("Not a regular", navigate(self.run_tool, "", "pipe", "read"))
        self.assertNotIn("def sneaky", navigate(self.run_tool, "sneaky"))
        self.assertNotIn("def sneaky", navigate(self.run_tool, "sneaky", mode="python"))

    def test_python_reports_definitions_callers_and_parse_failures_without_importing(
        self,
    ):
        self.write("src/invalid.py", "if True\n")
        self.write("src/effect.py", "open('OWNED','w').close()\n")
        result = navigate(self.run_tool, "run", mode="python")
        self.assertIn("worker.py:1 definition", result)
        self.assertIn("worker.py:3 call", result)
        self.assertIn("other.py:2 call", result)
        self.assertIn("skipped=1", result)
        self.assertFalse((self.root / "OWNED").exists())

    def test_limited_results_and_text_fallback(self):
        self.write("many", "MATCH\n" * 300)
        result = navigate(self.run_tool, "MATCH")
        self.assertIn("more matches", result)
        self.assertNotIn("many:61:", result)
        # Exercise the actual missing-tool path even on machines with both languages.
        tools = self.root.parent / "tools"
        tools.mkdir()
        for exe in ("git", "awk", "bash"):
            (tools / exe).symlink_to(shutil.which(exe))
        self.env["PATH"] = str(tools)
        for language in ("go", "python"):
            result = navigate(self.run_tool, "worker.run", mode=language)
            self.assertIn("Literal search fallback", result)
            self.assertIn("other.py:2", result)

    @unittest.skipUnless(shutil.which("go"), "Go 1.18+ is optional in the task image")
    def test_offline_go_symbols_implementers_and_scoped_importers(self):
        self.write("go.mod", "module example.org/sample\n\ngo 1.18\n")
        self.write(
            "lib/value.go",
            """package lib
type Writer interface { Write([]byte) int; Flush() }
type Buf struct{}
func (b *Buf) Write(p []byte) int { return len(p) }
func (b *Buf) Flush() {}
type Partial struct{}
func (Partial) Flush() {}
""",
        )
        self.write(
            "cmd/demo/main.go",
            """package main
import "example.org/sample/lib"
func main() { b:=new(lib.Buf); b.Write(nil) }
""",
        )
        self.write("extra/other.go", "package extra\n")
        self.write(
            "extra/other_test.go",
            """package extra_test
import "example.org/sample/lib"
var _ lib.Writer = (*lib.Buf)(nil)
""",
        )
        self.write("unrelated/ignored.go", "package unrelated\n")
        before = self.run_tool(["git", "status", "--porcelain", "-uall"])[1]
        self.assertIn(
            "example.org/sample/lib", navigate(self.run_tool, "", "lib", "go")
        )
        result = navigate(self.run_tool, "Writer", mode="go")
        self.assertIn("type Writer", result)
        self.assertIn("possible implementation Buf", result)
        self.assertNotIn("possible implementation Partial", result)
        result = navigate(self.run_tool, "Buf.Write", mode="go")
        self.assertIn("lib/value.go:4 func Buf.Write", result)
        self.assertIn("cmd/demo/main.go:3 call Write in main", result)
        result = navigate(self.run_tool, "importers:./lib", mode="go")
        self.assertIn("example.org/sample/cmd/demo [source]", result)
        self.assertIn("example.org/sample/extra [external-test]", result)
        self.assertNotIn("unrelated", result)
        result = navigate(
            self.run_tool, "importers:example.org/sample/lib", "cmd", "go"
        )
        self.assertIn("cmd/demo", result)
        self.assertNotIn("/extra", result)
        self.assertEqual(
            before, self.run_tool(["git", "status", "--porcelain", "-uall"])[1]
        )


if __name__ == "__main__":
    unittest.main()
