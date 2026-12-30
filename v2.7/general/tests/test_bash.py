"""Exercise the model-facing interface without model calls or network access."""

import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from harness.agent import Solver, command_of
from harness.commands import test_argv as classify
from harness.ledger import Ledger, Stop, digest
from harness.protocol import tools
from tests.test_control import PATCH, FakeBox


def action(cmd, name="bash", **extra):
    return {
        "type": "function",
        "id": "c-" + cmd[:4],
        "function": {"name": name, "arguments": json.dumps(dict(command=cmd, **extra))},
    }


class RecordingModel:
    def __init__(self, *turns):
        self.calls = []
        self.turns = iter(turns)

    def call(self, role, messages, tools, **kw):
        self.calls.append((role, deepcopy(messages), deepcopy(tools)))
        step = next(self.turns)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, list):
            return {"role": "assistant", "tool_calls": step}, "tool_calls"
        return {"role": "assistant", "content": step}, "stop"


class SessionBox(FakeBox):
    def run(self, argv, timeout=20):
        self.runs.append(argv)
        cmd = argv[-1]
        if cmd == "write":
            self.patch = PATCH
        if cmd == "fail_and_write":
            self.patch = PATCH
            return 1, "", "failed after write"
        if cmd == "timeout_and_write":
            self.patch = PATCH
            return 124, "", "timeout"
        if cmd == "public":
            self.patch = PATCH + b"+def NewOption(): pass\n"
        if cmd == "pytest -q":
            return (
                (0, "1 passed in 1s", "") if self.patch else (1, "1 failed in 1s", "")
            )
        return 0, "OK", ""


class BashFlow(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.box = SessionBox()
        self.ledger = Ledger(self.root)
        replica = patch("harness.checks.Box", FakeBox)
        replica.start()
        self.addCleanup(replica.stop)

    def events(self):
        return list(
            map(json.loads, (self.root / "events.jsonl").read_text().splitlines())
        )

    def test_only_bash_and_only_one_parameter(self):
        (t,) = tools()
        f = t["function"]
        self.assertEqual(f["name"], "bash")
        self.assertEqual(
            f["parameters"],
            dict(
                type="object",
                properties={"command": {"type": "string"}},
                required=["command"],
                additionalProperties=False,
            ),
        )
        for a in [
            action("x", "finish"),
            action("x", "shell"),
            action("x", timeout=10),
            action(""),
            action(5 * " "),
        ]:
            with self.assertRaises(ValueError):
                command_of(a)

    def test_batch_then_text_no_extra_verifier_or_review_requests(self):
        llm = RecordingModel(
            [action("pytest -q"), action("write"), action("pytest -q")], "tested"
        )
        s = Solver("issue", self.box, self.ledger, llm)
        self.assertEqual(s.run(), "finished")
        self.assertEqual([x[0] for x in llm.calls], ["main", "main"])
        self.assertEqual(
            [a[-1] for a in self.box.runs], ["pytest -q", "write", "pytest -q"]
        )
        self.assertEqual(len(s.checks.replica.runs), 0)
        self.assertEqual(s.checks.records[-1]["comparison"], "fixed")
        self.assertEqual(len([m for m in llm.calls[1][1] if m["role"] == "tool"]), 3)
        self.assertEqual(s.checks.seal(s.patch), (PATCH, "replayed"))
        self.assertEqual(len(s.checks.replica.runs), 1)

    def test_old_tools_are_not_executed(self):
        llm = RecordingModel(
            [action("write", "edit"), action("write", timeout=2)], "done", "stop"
        )
        s = Solver("issue", self.box, self.ledger, llm)
        s.run()
        self.assertEqual(self.box.runs, [])
        self.assertEqual([x["kind"] for x in self.events()].count("rejected_tool"), 2)
        self.assertEqual(s.patch, b"")

    def test_timeout_and_nonzero_still_capture(self):
        for cmd in ["timeout_and_write", "fail_and_write"]:
            self.box.patch = b""
            s = Solver("issue", self.box, self.ledger, None)
            (self.root / "checkpoints").mkdir(exist_ok=True)
            s.act(action(cmd))
            self.assertEqual(s.patch, PATCH)
            self.assertEqual(self.events()[-1]["revision"], digest(PATCH))

    def test_no_credit_for_pipes_or_mixed_commands(self):
        for cmd in (
            "pytest -q | tail",
            "cd elsewhere && pytest -q",
            "cd /testbed && pytest >log",
            "cd /testbed && edit && pytest",
            "pytest ; true",
            'python -c "print(123)"',
        ):
            self.assertIsNone(classify(cmd))
        self.assertEqual(classify("cd /testbed && pytest -q"), ["pytest", "-q"])

    def test_critic_only_responds_with_actionable_counterexample(self):
        finding = dict(
            location="job.py:3",
            input="zero",
            actual="1",
            expected="0",
            evidence="existing consumer",
        )
        llm = RecordingModel(
            [action("public")], "first", json.dumps(finding), [action("read")], "done"
        )
        s = Solver("issue", self.box, self.ledger, llm)
        s.run()
        self.assertEqual(
            [x[0] for x in llm.calls], ["main", "main", "review", "main", "main"]
        )
        self.assertEqual(llm.calls[2][2], [])
        self.assertIn("existing consumer", llm.calls[3][1][-1]["content"])
        self.assertNotIn("first", str(llm.calls[2][1]))

    def test_critic_off_and_no_markup_followup(self):
        llm = RecordingModel([action("public")], "done")
        s = Solver("issue", self.box, self.ledger, llm, review="off")
        self.assertEqual(s.run(), "finished")
        self.assertFalse(s.reviewed)
        self.assertEqual(len(self.box.runs), 1)
        self.assertTrue(all(x[2] == tools() for x in llm.calls))

    def test_critic_invalid_is_inconclusive(self):
        llm = RecordingModel([action("public")], "done", "<｜｜DSML｜｜ calls>")
        s = Solver("issue", self.box, self.ledger, llm)
        self.assertEqual(s.run(), "finished")
        self.assertEqual(len(llm.calls), 3)
        self.assertFalse(s.review_text)
        self.assertFalse(self.events()[-1]["conclusive"])

    def test_preserve_patch_on_api_failure(self):
        llm = RecordingModel([action("public")], "done", Stop("api_402"))
        s = Solver("issue", self.box, self.ledger, llm)
        with self.assertRaisesRegex(Stop, "api_402"):
            s.run()
        self.assertEqual(s.checks.select(s.patch), s.patch)
        self.assertEqual(self.events()[-1]["kind"], "review_end")

    def test_cleanup_is_checked_before_falling_back(self):
        s = Solver("issue", self.box, self.ledger, None)
        c = s.checks
        c.execute(PATCH, ["python", "-c", "assert value==42"])
        self.assertEqual(c.seal(b"also-fixed"), (b"also-fixed", "replayed"))
        self.assertEqual(c.seal(b"broken"), (b"also-fixed", "restored_after_replay"))
        self.assertEqual(c.selection["initial"]["sha256"], digest(b"also-fixed"))
        self.assertEqual(c.selection["working"]["rank"], 0)
        self.assertEqual(c.selection["attempt"], digest(b"broken"))
        self.assertEqual(c.selection["check"], c.records[-1]["check"])

    def test_comparisons_reference_real_executions_without_changing_records(self):
        c = Solver("issue", self.box, self.ledger, None).checks
        c.observe(PATCH, ["pytest"], "1 failed in 1s", "", 1, 1)
        c.submission_failure(PATCH)
        events = {e["seq"]: e for e in self.events()}
        first, late = [e for e in events.values() if e["kind"] == "comparison"]
        self.assertIsNone(first["baseline_seq"])
        self.assertEqual(first["candidate_seq"], late["candidate_seq"])
        self.assertGreater(late["baseline_seq"], first["candidate_seq"])
        self.assertEqual(
            events[late["baseline_seq"]]["result"]["revision"], digest(b"")
        )
        self.assertEqual(
            events[late["candidate_seq"]]["result"]["revision"], digest(PATCH)
        )
        self.assertNotIn("candidate_seq", c.records[-1])
        self.assertNotIn("baseline_seq", c.records[-1])

    def test_mutating_command_does_not_get_validation_credit(self):
        s = Solver("issue", self.box, self.ledger, None)
        (self.root / "checkpoints").mkdir()

        def mutation(argv, timeout):
            self.box.patch = PATCH
            return 0, "3 passed in 1s", ""

        self.box.run = mutation
        s.bash("pytest")
        self.assertEqual(s.patch, PATCH)
        self.assertFalse(s.checks.records)
