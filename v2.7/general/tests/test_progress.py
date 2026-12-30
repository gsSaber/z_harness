"""Exercise the v2.3 write/verify loop without paid model calls."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from harness.agent import Solver, edit_signal
from harness.commands import REPRO, repro_command
from harness.commands import test_argv as classify
from harness.ledger import Ledger, digest
from harness.protocol import INSTANCE
from harness.sandbox import Box
from tests.test_bash import RecordingModel, SessionBox, action
from tests.test_control import ARGV, PATCH, FakeBox

SCRIPT = "assert get_value(3) == 7\n"
CREATE = f"cat > {REPRO} <<'PY'\n{SCRIPT}PY\n"
RUN = f"python {REPRO}"


class Progress(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.ledger = Ledger(self.path)
        fake = patch("harness.checks.Box", FakeBox)
        fake.start()
        self.addCleanup(fake.stop)
        self.box = SessionBox()
        self.s = Solver("test {issue} {{task}}", self.box, self.ledger, None)

    def test_instance_is_inserted_literally_once(self):
        messages = self.s.history
        self.assertEqual(len(messages), 2)
        self.assertEqual(
            messages[1]["content"], INSTANCE.replace("{issue}", self.s.issue)
        )
        self.assertEqual(messages[1]["content"].count(self.s.issue), 1)
        self.assertIn("/tmp/repro.py", messages[1]["content"])
        self.assertEqual([t["function"]["name"] for t in self.s.tools], ["bash"])

    def test_fast_exploration_is_allowed_but_stalls_are_observable(self):
        self.assertFalse(edit_signal(27, 119, 1))
        self.assertTrue(edit_signal(28, 30, 0))
        self.assertTrue(edit_signal(4, 120, 0))
        self.assertTrue(edit_signal(3, 45, 2))
        self.s.turn = 28
        self.assertIn("production edit", self.s.guide())
        self.s.turn += 7
        self.assertEqual(self.s.guide(), "")
        self.s.turn += 1
        self.assertEqual(self.s.guide(), "")
        self.s.focus_if_stalled()
        self.assertEqual(self.s.focus, "")
        self.s.turn += 4
        self.s.focus_if_stalled()
        self.assertEqual(self.s.focus, "edit")
        self.assertIn("production edit", self.s.history[-1]["content"])

    def test_timeouts_across_different_calls_then_edit_then_recovery(self):
        limits = []
        run = self.box.run

        def delayed(argv, timeout):
            limits.append(timeout)
            if argv[-1].startswith("slow"):
                return 124, "", "timeout"
            return run(argv, timeout)

        self.box.run = delayed
        self.s.model = m = RecordingModel(
            [action("slow import"), action("slow startup"), action("inspect")],
            [action("pytest -q")],
            [action("write")],
            [action("read"), action("pytest -q")],
            "fixed",
        )
        self.assertEqual(self.s.run(), "finished")
        self.assertEqual(limits, [60, 60, 20, 120, 20, 60, 120])
        outputs = [x["content"] for x in m.calls[1][1] if x["role"] == "tool"]
        self.assertNotIn("production edit", "".join(outputs[:-1]))
        self.assertIn("production edit", outputs[-1])
        self.assertIn("pytest -q", m.calls[3][1][-1]["content"])
        self.assertEqual(self.s.next_action(), "")
        self.assertTrue(self.s.checks.discriminates(digest(PATCH)))
        events = list(
            map(json.loads, (self.path / "events.jsonl").read_bytes().splitlines())
        )
        reasons = [e["reason"] for e in events if e["kind"] == "guidance"]
        self.assertEqual(reasons, ["repeated timeouts", "first edit"])
        self.assertEqual([role for role, *_ in m.calls], ["main"] * 5)

    def test_compaction_keeps_issue_and_edit_direction(self):
        self.s.focus_turn = 8
        for n in range(8):
            self.s.history.extend(
                [
                    {"role": "assistant", "tool_calls": [action(f"read {n}")]},
                    {
                        "role": "tool",
                        "tool_call_id": "c-read",
                        "content": "Exit 0\n" + "x" * 48000,
                    },
                ]
            )
        self.s.compact()
        self.assertIn(self.s.issue, self.s.history[1]["content"])
        self.assertIn("production edit", self.s.history[2]["content"])
        self.assertEqual(len(self.s.history), 9)

    def test_only_literal_creation_followed_by_one_direct_invocation(self):
        self.assertEqual(
            repro_command(CREATE + "cd /testbed && " + RUN), (RUN.split(), SCRIPT)
        )
        self.assertEqual(
            repro_command("cd /testbed && " + CREATE + "poetry run " + RUN),
            (["poetry", "run", *RUN.split()], SCRIPT),
        )
        for cmd in (
            CREATE + RUN + "; echo EXIT:$?",
            CREATE + RUN + " | tail",
            CREATE + "echo wrong\n" + RUN,
            CREATE + "PY\n" + RUN,
            CREATE.replace("'PY'", "PY") + RUN,
            CREATE.replace(SCRIPT, "a" * 32769 + "\n") + RUN,
            CREATE + "pytest -q /tmp/repro.py",
            CREATE + "python -O /tmp/repro.py",
            CREATE + RUN + "\necho DONE",
            CREATE + "python /tmp/other.py",
        ):
            with self.subTest(command=cmd[:120]):
                self.assertIsNone(repro_command(cmd))

    def test_mismatched_script_and_masked_exit_get_no_credit(self):
        self.box.read_repro = lambda: "assert True\n"
        self.assertIn("no validation credit", self.s.bash(CREATE + RUN))
        self.assertIn("separate bash", self.s.bash(CREATE + RUN + "; echo $?"))
        self.assertFalse(self.s.checks.baselines)

    def test_unfrozen_temporary_tests_are_only_observations(self):
        for cmd in (
            ".venv/bin/python -m pytest -q /tmp/repro_test.py -x",
            "pytest /tmp/probe.py::test_feature",
            "pytest ../tmp/repro_test.py",
            "pytest /testbed/../tmp/input.py",
            "/tmp/uv run python /tmp/repro.py",
            "pytest --confcutdir=/tmp/data tests",
            "poetry run pytest /tmp/repro.py",
            "python -m unittest /tmp/repro.py",
            "go test /tmp/input_test.go",
        ):
            self.assertIsNone(classify(cmd))
            self.s.bash(cmd)
        self.assertEqual(len(self.box.runs), 9)
        self.assertFalse(self.s.checks.baselines)

    def test_late_probe_that_already_passed_requests_one_better_check(self):
        self.s.patch = PATCH
        c = self.s.checks
        c.observe(PATCH, ARGV, "", "", 0, 1)
        c.replica.run = lambda *a, **kw: (0, "", "")
        self.assertIn("already passed", self.s.follow_up())
        self.assertEqual(c.records[-1]["comparison"], "unchanged")
        self.assertFalse(c.discriminates(digest(PATCH)))
        self.assertEqual(self.s.follow_up(), "")
        self.assertEqual(c.seal(PATCH), (PATCH, "replayed"))
        self.assertFalse(self.s.reviewed)

    def test_late_discriminating_probe_is_replayed_once(self):
        self.s.patch = PATCH
        c = self.s.checks
        c.observe(PATCH, ARGV, "", "", 0, 1)
        self.assertEqual(self.s.follow_up(), "")
        self.assertEqual(c.seal(PATCH), (PATCH, "replayed"))
        self.assertEqual([x[0] for x in c.replica.runs], [b"", PATCH])
        self.assertTrue(c.discriminates(digest(PATCH)))

    def test_slow_probe_is_not_auto_run_on_submission(self):
        self.s.patch = PATCH
        self.s.checks.observe(PATCH, ARGV, "", "", 0, 26)
        self.assertEqual(self.s.follow_up(), "")
        self.assertFalse(self.s.checks.replica.runs)

    def test_seal_budgets_for_selected_check_not_the_last_one(self):
        c = self.s.checks
        c.observe(PATCH, ["pytest"], "1 passed in 1.0s", "", 0, 2)
        c.observe(PATCH, ARGV, "", "", 0, 100)
        c.observe(PATCH, ["pytest", "-q"], "1 passed in 1.0s", "", 0, 1)
        self.ledger.deadline = self.ledger.start + 150
        self.assertEqual(c.seal(PATCH), (PATCH, "applicable"))
        self.assertFalse(c.replica.runs)

    def test_non_discriminating_check_does_not_undo_a_real_fix(self):
        c = self.s.checks
        self.s.patch = PATCH
        c.observe(b"", ARGV, "", "AssertionError", 1, 1)
        c.observe(PATCH, ARGV, "", "", 0, 1)
        for p in (b"", PATCH):
            c.observe(p, ["python", "-c", "assert True"], "", "", 0, 1)
        self.assertEqual(self.s.follow_up(), "")
        self.assertTrue(c.discriminates(digest(PATCH)))
        self.assertFalse(c.replica.runs)


@skipUnless(os.getenv("HARNESS_INTEGRATION_IMAGE"), "requires local disposable image")
class PublicEntryPoint(TestCase):
    def test_shortcut_that_passes_default_is_rejected_by_original_explicit_input(self):
        # Implement a new CLI. The first attempt parses but ignores --level.
        cli = """import argparse
parser = argparse.ArgumentParser()
parser.add_argument('--level', type=int, default=0)
args = parser.parse_args()
print(0)
"""
        probe = """import subprocess, sys
from pathlib import Path
assert Path("sample_cli.py").is_file()
def level(*args):
    return subprocess.check_output([sys.executable, 'sample_cli.py', *args], text=True).strip()
assert level() == '0'
assert level('--level', '7') == '7'
"""
        model = RecordingModel(
            "NO_FINDINGS",
            [action("cat > /tmp/repro.py <<'PY'\n" + probe + "PY\n" + RUN)],
            [action("cat > sample_cli.py <<'PY'\n" + cli + "PY")],
            "done",
            [action("sed -i 's/print(0)/print(args.level)/' sample_cli.py")],
            "verified",
        )
        work = Box(os.environ["HARNESS_INTEGRATION_IMAGE"]).start()
        self.addCleanup(work.stop)
        with TemporaryDirectory() as folder:
            solver = Solver(
                "Add sample_cli.py with --level and default 0",
                work,
                Ledger(Path(folder)),
                model,
            )
            self.addCleanup(solver.checks.replica.stop)
            self.assertEqual(solver.run(), "finished")
            self.assertEqual(model.calls[0][0], "review")
            self.assertIn("AssertionError", model.calls[4][1][-1]["content"])
            self.assertEqual(
                solver.checks.seal(solver.patch), (solver.patch, "replayed")
            )
            self.assertTrue(solver.checks.discriminates(digest(solver.patch)))
            self.assertNotIn(b"/tmp/repro.py", solver.patch)
            self.assertEqual(solver.checks.replica.read_repro(), "")
