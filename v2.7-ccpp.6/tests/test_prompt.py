"""Offline checks for the C/C++ prompt and v2.7's replayable probe contract."""

import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from harness_v27 import protocol
from harness_v27.agent import Solver
from harness_v27.commands import test_argv
from harness_v27.verify import pair, parse


class CCppPrompt(unittest.TestCase):
    def test_initial_request_uses_native_workflow_and_literal_issue(self):
        issue = "Unexpected {issue} in T::f(std::array<int, 2>{0, 1})"
        box = SimpleNamespace(image="dummy", head="base")
        agent = Solver(issue, box, None, None)
        system, task = agent.history
        self.assertEqual(system["content"], protocol.SYSTEM)
        self.assertIn("Stay offline", system["content"])
        prompt = task["content"]
        self.assertEqual(prompt.count(issue), 1)
        self.assertIn("C/C++", prompt)
        self.assertIn("Before editing", prompt)
        self.assertIn("Rebuild affected targets", prompt)
        self.assertIn("ctest --test-dir", prompt)
        self.assertNotIn("go test", prompt)
        self.assertEqual(
            [t["function"]["name"] for t in agent.tools],
            ["bash", "str_replace_editor", "submit"],
        )

    @unittest.skipUnless(shutil.which("c++"), "requires a local C++ compiler")
    def test_probe_rebuilds_from_the_active_checkout(self):
        argv = test_argv("python3 /tmp/repro.py")
        self.assertIn(" ".join(argv), protocol.INSTANCE)
        source = """import subprocess
from tempfile import TemporaryDirectory
with TemporaryDirectory() as tmp:
    exe = tmp + '/driver'
    subprocess.run(['c++', '-I.', '-x', 'c++', '-', '-o', exe], check=True,
                   input=b'#include "lib.hpp"\\nint main() { return value(); }')
    result = subprocess.run([exe])
assert result.returncode == 2, result.returncode
"""
        results = []
        for value in (1, 2):
            with TemporaryDirectory() as cwd:
                Path(cwd, "lib.hpp").write_text(f"int value() {{ return {value}; }}")
                run = subprocess.run(
                    [sys.executable, "-c", source],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                )
                results.append(
                    parse(
                        argv,
                        run.stdout,
                        run.stderr,
                        run.returncode,
                        probe_source=source,
                    )
                )
                if value == 1:
                    self.assertIn("AssertionError: 1", run.stderr)
        self.assertEqual(pair(*results)["status"], "fixed")


if __name__ == "__main__":
    unittest.main()
