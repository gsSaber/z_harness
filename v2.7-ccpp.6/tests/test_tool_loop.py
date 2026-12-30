"""Exercise the v2.7 loop with model-shaped tool calls and no paid requests."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from harness_v27.agent import Solver
from harness_v27.ledger import Ledger, digest
from harness_v27.progress import TURN_LIMIT
from harness_v27.protocol import tools

A = b"diff --git a/file.cpp b/file.cpp\n-old\n+one\n"
B = b"diff --git a/file.cpp b/file.cpp\n-old\n+two\n"


def call(k, name, **args):
    return {
        "id": str(k),
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def edit(k, replacement="one"):
    return call(
        k,
        "str_replace_editor",
        command="str_replace",
        path="/testbed/file.cpp",
        old_str="old",
        new_str=replacement,
    )


class Loop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.box = Mock(image="image", head="head")
        self.box.writer_context = {}
        self.box.diff.return_value = b""
        self.box.run_writer.return_value = (0, "observed", "")
        self.model = Mock()
        self.s = Solver("repair", self.box, Ledger(self.root), self.model, rerank="off")
        self.s.checks.submission_failure = Mock(return_value="")

        def replace(args):
            self.box.diff.return_value = A if args["new_str"] == "one" else B
            return "edited"

        self.s.swe.editor = Mock(side_effect=replace)

    def run_steps(self, *steps):
        def response(step):
            if isinstance(step, str):
                return {"role": "assistant", "content": step}, "stop"
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": step,
            }, "tool_calls"

        self.model.call.side_effect = [response(step) for step in steps]
        return self.s.run()

    def events(self, kind):
        return [
            e
            for e in map(
                json.loads, (self.root / "events.jsonl").read_text().splitlines()
            )
            if e["kind"] == kind
        ]

    def test_related_code_check_only_during_submit_review(self):
        self.assertEqual(
            self.run_steps(
                [edit(1), call(2, "submit")],
                [call(3, "bash", command="grep -n example file.cpp")],
                [edit(4, "two"), call(5, "submit")],
            ),
            "finished",
        )
        reminder = "use a focused search or source view"
        tagged = [m for m in self.s.history if reminder in (m.get("content") or "")]
        self.assertEqual(len(tagged), 1)
        self.assertEqual(tagged[0]["role"], "tool")
        self.assertEqual(tagged[0]["tool_call_id"], "2")
        checklist = " ".join(tagged[0]["content"].split("<diff>")[0].split())
        for instruction in (
            "adjacent declarations",
            "sibling interfaces",
            "related implementations and call sites",
            "preserve intentional differences",
        ):
            self.assertIn(instruction, checklist)
        self.assertEqual(self.s.patch, B)
        self.assertEqual(self.model.call.call_count, 3)
        self.assertEqual(self.box.run_writer.call_count, 1)
        self.assertEqual(self.s.checks.submission_failure.call_count, 1)

    def test_related_code_review_survives_long_diff(self):
        self.box.diff.return_value = A + b"+unchanged_context\n" * 2400 + b"+tail\n"
        self.assertEqual(
            self.run_steps([call(1, "submit")], [call(2, "submit")]),
            "finished",
        )
        first, second = self.events("tool")
        self.assertIn("sibling interfaces", first["output"].split("<diff>")[0])
        self.assertIn("+tail", first["output"])
        self.assertNotIn("sibling interfaces", second["output"])
        self.assertEqual(self.s.patch, self.box.diff.return_value)
        self.assertEqual(self.model.call.call_count, 2)
        self.box.run_writer.assert_not_called()

    def test_two_stage_current_revision_and_batch_barrier(self):
        self.assertEqual(
            self.run_steps(
                [edit(1), call(2, "submit"), call(3, "submit"), edit(4, "two")],
                [edit(5, "two")],
                [call(6, "submit"), call(7, "bash", command="should-not-run")],
            ),
            "finished",
        )
        self.assertEqual(self.s.patch, B)
        self.assertEqual(
            [e["sha256"] for e in self.events("revision")], [digest(A), digest(B)]
        )
        self.assertEqual(self.s.checks.submission_failure.call_count, 1)
        self.box.run_writer.assert_not_called()
        self.assertEqual(self.s.swe.editor.call_count, 2)
        first, second = [e for e in self.events("tool") if e["name"] == "submit"]
        self.assertEqual(
            (first["operation"], second["operation"]), ("review", "submit")
        )
        self.assertIn(A.decode(), first["output"])
        self.assertIn(B.decode(), second["output"])
        self.assertEqual(
            [e["call_id"] for e in self.events("deferred_tool")], ["3", "4", "7"]
        )
        self.assertEqual(
            [m["tool_call_id"] for m in self.s.history if m["role"] == "tool"],
            list("1234567"),
        )
        self.assertEqual(self.model.call.call_count, 3)

    def test_risk_checks_and_original_review_return_together(self):
        self.s.checks.submission_failure.return_value = "bad assertion"
        self.s.contract = "check both observations"
        self.assertEqual(
            self.run_steps([edit(1)], [call(2, "submit")], [call(3, "submit")]),
            "finished",
        )
        review = self.events("tool")[1]["output"]
        self.assertIn("Review the patch", review)
        self.assertIn("bad assertion", review)
        self.assertIn("check both observations", review)
        self.assertEqual(review.count(A.decode()), 1)

    def test_baseline_barrier_defers_both_new_tools(self):
        self.s.contract = "different default"
        self.s.checks.baselines = {"check": ({"status": "pass"}, None)}
        self.s.checks.submission_failure.return_value = ""
        self.assertEqual(
            self.run_steps(
                [call(1, "bash", command="pwd"), edit(2), call(3, "submit")],
                [edit(4)],
                [call(5, "submit")],
                [call(6, "submit")],
            ),
            "finished",
        )
        self.assertEqual(
            [e["name"] for e in self.events("deferred_tool")],
            ["str_replace_editor", "submit"],
        )
        self.assertEqual([e["turn"] for e in self.events("revision")], [2])
        self.s.swe.editor.assert_called_once()

    def test_invalid_arguments_do_not_advance_submission(self):
        self.assertEqual(
            self.run_steps(
                [call(1, "submit", force=True), call(2, "unknown"), edit(3)],
                [call(4, "submit")],
                [call(5, "submit")],
            ),
            "finished",
        )
        self.assertEqual(len(self.events("rejected_tool")), 2)
        self.assertEqual(self.events("tool")[1]["operation"], "review")

    def test_budget_exhausted_after_review_retains_checkpoint(self):
        self.s.turn = TURN_LIMIT - 1
        self.assertEqual(self.run_steps([edit(1), call(2, "submit")]), "turn_limit")
        self.assertEqual(
            (self.root / "checkpoints" / (digest(A) + ".diff")).read_bytes(), A
        )
        self.assertEqual(self.s.checks.select(self.s.patch), A)
        self.assertEqual(self.model.call.call_count, 1)

    def test_editor_error_still_refreshes_diff(self):
        def interrupted(_):
            self.box.diff.return_value = A
            raise ValueError("example failure")

        self.s.swe.editor.side_effect = interrupted
        self.assertEqual(
            self.run_steps([edit(1)], [call(2, "submit")], [call(3, "submit")]),
            "finished",
        )
        self.assertEqual(self.events("tool")[0]["operation"], "error")
        self.assertEqual(self.s.patch, A)

    def test_no_implicit_extra_calls_for_plain_final(self):
        self.assertEqual(self.run_steps([edit(1)], "done"), "finished")
        self.assertEqual(self.model.call.call_count, 2)
        self.assertEqual(
            [e["name"] for e in self.events("tool")], ["str_replace_editor"]
        )

    def test_editor_view_uses_existing_source_window(self):
        self.s.swe.editor.side_effect = None
        self.s.swe.editor.return_value = "x" * 8000 + "MIDDLE" + "y" * 8000
        self.s.act(call(1, "str_replace_editor", command="view", path="/testbed/a.h"))
        text = self.s.history[-1]["content"]
        self.assertIn("x" * 8000, text)
        self.assertIn("y" * 8000, text)
        self.assertIn("6 characters omitted", text)
        self.assertFalse(self.s.patch)

    def test_schema_has_only_three_fresh_tools(self):
        a = tools()
        self.assertEqual(
            [e["function"]["name"] for e in a], ["bash", "str_replace_editor", "submit"]
        )
        a[1]["function"]["parameters"]["required"].clear()
        self.assertEqual(
            tools()[1]["function"]["parameters"]["required"], ["command", "path"]
        )
