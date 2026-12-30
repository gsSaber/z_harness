"""No network, model calls or task-specific examples."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from harness_v27.agent import Solver
from harness_v27.ledger import Ledger, digest
from harness_v27.progress import TURN_LIMIT, Evidence, output_limit
from harness_v27.protocol import INSTANCE, SYSTEM
from harness_v27.rerank import MAX_OUTPUT

PATCH = b"diff --git a/src/lib.cc b/src/lib.cc\n--- a/src/lib.cc\n+++ b/src/lib.cc\n@@ -1 +1 @@\n-old\n+new\n"
READ = "cd /testbed && sed -n '7,100p' src/lib.cc"
PROBE = "c++ /tmp/client.cpp -o /tmp/client"
ERR = "/tmp/client.cpp:5:18: error: no matching function\n"


def action(n, cmd):
    return {
        "id": f"step{n}",
        "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"command": cmd})},
    }


class Progress(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        (self.folder / "checkpoints").mkdir()
        box = Mock(image="image", head="base")
        box.run_writer.return_value = (0, "code", "")
        box.writer_context = {}
        box.diff.return_value = b""
        self.s = Solver("fix {x}", box, Ledger(self.folder), None, rerank="off")

    def step(self, cmd, out="text", err="", code=0):
        s = self.s
        s.turn += 1
        call = action(s.turn, cmd)
        s.history.append({"role": "assistant", "tool_calls": [call]})
        s.work.run_writer.return_value = (code, out, err)
        s.act(call)
        s.focus_if_stalled()
        return next(m["content"] for m in reversed(s.history) if m["role"] == "tool")

    def events(self):
        return list(
            map(json.loads, (self.folder / "events.jsonl").read_text().splitlines())
        )

    def test_windows_have_no_length_cliffs_or_focus_penalty(self):
        for cmd, limit in [
            (READ, 16000),
            ("ls", 10000),
            ("rg word src | head", 10000),
            ("ctest -V", 12000),
        ]:
            for n in (
                899,
                900,
                901,
                4095,
                4096,
                4097,
                9399,
                9400,
                9401,
                10000,
                10001,
                16001,
            ):
                self.assertEqual(output_limit(cmd, "a" * n, ""), limit)
        self.assertEqual(MAX_OUTPUT, 10000)
        for mode in ("", "edit", "verify"):
            self.s.focus = mode
            with self.subTest(mode=mode):
                data = "界" * 8000 + "HIDDEN" + "尾" * 8000
                output = self.step(READ, data)
                self.assertIn(
                    "界" * 8000 + "\n... [6 characters omitted] ...\n" + "尾" * 8000,
                    output,
                )
                self.assertNotIn("HIDDEN", output)
                self.assertEqual(output.count("characters omitted"), 1)
                self.assertEqual(
                    self.s.work.run_writer.call_args.kwargs["timeout"], 12 if mode else 60
                )
        self.s.focus = "edit"
        self.assertIn("246 turns", self.step("ls", "read"))
        self.assertEqual(self.s.work.run_writer.call_args.kwargs["timeout"], 12)

    def test_search_pending_does_not_shorten_direct_reads(self):
        self.s.search.pending = True
        text = "x" * 8000 + "return calculate();" + "y" * 6000
        self.assertIn(text, self.step(READ, text))
        self.assertTrue(self.s.search.pending)
        self.assertNotIn("Output shortened", self.step(READ, "z" * 16000))
        self.assertIn("Output shortened", self.step(READ, "z" * 16001))

    def test_ordinary_bash_and_grep_keep_both_halves(self):
        for cmd in (
            "ls -Rl",
            "grep 'x' src/lib.cc | head -500",
            "git grep 'foo'",
            "rg x",
        ):
            output = self.step(cmd, "A" * 5000 + "MIDDLE" + "B" * 5000)
            self.assertIn(
                "A" * 5000 + "\n... [6 characters omitted] ...\n" + "B" * 5000, output
            )
            self.assertNotIn("MIDDLE", output)
            self.assertIn("Exit 0", output)

    def test_diagnostics_keep_both_streams_and_metadata(self):
        stdout = "α" * 6000 + "discard" + "β" * 6000
        stderr = "γ" * 6000 + "discard" + "δ" * 6000
        out = self.step("cmake --build build", stdout, stderr, 1)
        self.assertIn("Exit 1", out)
        self.assertIn("STDERR", out)
        self.assertEqual(out.count("7 characters omitted"), 2)
        self.assertNotIn("discard", out)
        for char in "αβγδ":
            self.assertIn(char * 6000, out)
        self.assertIn("CNY", out)
        self.assertEqual(
            output_limit("./build.sh", "", "lib.cc:29:4: error: names conflict"), 12000
        )

    def test_long_ctest_output_is_classified_in_full(self):
        self.s.focus = "verify"
        raw = "A" * 6000 + "MIDDLE_TEST_FAILURE" + "Z" * 6000
        self.s.checks.observe = Mock(return_value="failure seen")
        output = self.step("ctest -R feature --output-on-failure", raw, "", 8)
        self.assertNotIn("MIDDLE_TEST_FAILURE", output)
        self.assertIn("A" * 6000, output)
        self.assertIn("Z" * 6000, output)
        self.assertIn("[test failure seen]", output)
        self.assertEqual(self.s.checks.observe.call_args.args[2], raw)
        self.assertEqual(self.s.work.run_writer.call_args.kwargs["timeout"], 120)

    def test_mixed_streams_do_not_undergo_an_outer_truncation(self):
        raw = "L" * 8000 + "x" + "R" * 8000
        both = self.step(READ, raw, raw)
        self.assertEqual(both.count("1 characters omitted"), 2)
        self.assertEqual(both.count("L" * 8000), 2)
        self.assertEqual(both.count("R" * 8000), 2)

    def test_edit_focus_does_not_discard_preceding_investigation(self):
        s = self.s
        for n in range(40):
            self.step(READ, f"int function_{n}();")
        self.assertEqual(s.focus, "edit")
        self.assertEqual(sum(x["role"] == "tool" for x in s.history), 40)
        self.assertIn("production edit", s.history[-1]["content"])
        self.assertEqual(
            [e["turn"] for e in self.events() if e["kind"] == "guidance"], [28]
        )

    def test_multiple_folds_keep_bounded_evidence_and_intact_calls(self):
        s = self.s
        for n in range(6):
            self.step(READ, "int important(int x);\n" + "z" * 4900)
        for fold in range(3):
            for n in range(10):
                self.step("head src/util.h", "k" * 4300)
            s.compact(force=True)
            self.assertEqual(s.history[0]["content"], SYSTEM)
            self.assertEqual(
                s.history[1]["content"], INSTANCE.replace("{issue}", s.issue)
            )
            self.assertEqual(len(s.history), 9)
            memo = s.history[2]["content"]
            self.assertIn("int important(int x);", memo)
            self.assertEqual(memo.count("Earlier observations folded"), 1)
            self.assertLess(len(memo), 10500)
            for a, b in zip(s.history[3::2], s.history[4::2]):
                self.assertEqual(a["tool_calls"][0]["id"], b["tool_call_id"])
        s.work.diff.return_value = PATCH
        self.step("change")
        self.assertEqual(s.evidence.excerpts(), [])
        self.assertEqual(s.focus, "")
        self.assertEqual(
            (self.folder / "checkpoints" / (digest(PATCH) + ".diff")).read_bytes(),
            PATCH,
        )

    def test_halfway_applies_once_at_complete_group_and_never_for_a_revert(self):
        s = self.s
        s.focus = "edit"
        s.focus_turn = 28
        s.turn = TURN_LIMIT // 2 - 1
        s.focus_if_stalled()
        self.assertNotIn("halfway", s.prodded)
        self.step(READ)
        self.assertEqual(s.history[-1]["role"], "user")
        self.assertIn("125 of 250", s.history[-1]["content"])
        self.step(READ)
        self.assertEqual(s.history[-1]["role"], "tool")
        hints = [e for e in self.events() if e["kind"] == "implementation_hint"]
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]["left"], 125)
        s.prodded.clear()
        s.changed_at = 54
        s.focus_if_stalled()
        self.assertNotIn("halfway", s.prodded)

    def test_repeated_compile_errors_remind_once_without_credit_or_extra_critic(self):
        s = self.s
        s.work.diff.return_value = PATCH
        self.step("edit")
        self.step(PROBE, "", ERR * 3, 1)
        self.assertFalse(s.evidence.failed_callers())
        self.step(PROBE, ERR, "", 1)
        self.step("cat /tmp/client.cpp")
        for j in range(6):
            self.step("ls", "output" * 600)
        s.compact(force=True)
        self.assertIn("/tmp/client.cpp", s.history[2]["content"])
        with unittest.mock.patch.object(
            s.checks, "submission_failure", return_value=""
        ):
            hint = s.follow_up()
            self.assertIn("valid caller", hint)
            self.assertIn("/tmp/client.cpp", hint)
            self.assertEqual(s.follow_up(), "")
        self.assertEqual(s.checks.records, [])
        self.assertFalse(s.reviewed)
        self.step("c++ -o /tmp/client.cpp /tmp/other.cpp")
        self.assertTrue(s.evidence.failed_callers())
        self.step("cd /testbed && " + PROBE)
        self.assertFalse(s.evidence.failed_callers())

    def test_failed_experiment_is_revision_scoped_and_untrusted(self):
        s = self.s
        self.step(PROBE, "", ERR, 1)
        self.step(PROBE, "", ERR, 1)
        self.assertFalse(s.evidence.failed_callers())
        s.work.diff.return_value = PATCH
        self.step("edit")
        self.step("echo fake", ERR, "", 1)
        self.step(PROBE, "", ERR, 1)
        self.assertFalse(s.evidence.failed_callers())
        self.step(PROBE, "", ERR, 1)
        self.step(PROBE + " | cat")
        self.assertTrue(s.evidence.failed_callers())
        s.work.diff.return_value = PATCH + b"\n"
        self.step("edit")
        self.assertFalse(s.evidence.failed_callers())
        self.assertEqual(s.checks.records, [])

    def test_bound_working_set(self):
        cache = Evidence()
        for n in range(80):
            cache.observe(n, f"head src/h{n}.hpp", 0, "y" * 15000, before_edit=True)
            cache.observe(
                n,
                f"gcc /tmp/q{n}.c",
                1,
                f"/tmp/q{n}.c:1: error: bad",
                before_edit=False,
            )
        self.assertEqual(len(cache.reads), 24)
        self.assertEqual(len(cache.errors), 6)
        self.assertLessEqual(len(cache.excerpts()), 3)
        self.assertLess(len(json.dumps(cache.excerpts())), 8000)
