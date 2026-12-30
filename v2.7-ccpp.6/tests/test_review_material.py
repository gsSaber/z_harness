import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness_v27.agent import Solver
from harness_v27.ledger import Ledger, digest
from harness_v27.progress import TURN_LIMIT
from harness_v27.review_material import (
    CTEST_GUIDE,
    affected_tests,
    display_diff,
    ranked,
)
from harness_v27.swe_tools import SweTools


def edit(path, body="before", new=False):
    mode = "new file mode 100644\n" if new else ""
    return f"diff --git a/{path} b/{path}\n{mode}--- a/{path}\n+++ b/{path}\n@@ -5 +5 @@\n-old\n+{body}\n"


SOURCE = edit("source/widget.cpp", "return process(item);")
TEST = edit("tests/widget.cpp", "assert(ok);")
LARGE = (
    edit("docs/manual.md", "x" * 40000)
    + edit("vendor/library.cc", "x" * 30000)
    + SOURCE
    + edit("src/schemas.generated.cc", "x" * 25000)
)


class Material(unittest.TestCase):
    def test_small_raw_diff_and_actual_submission_unchanged(self):
        self.assertEqual(display_diff(TEST + SOURCE, 5000), TEST + SOURCE)
        tools = SweTools(Mock())
        done, review = tools.submit(LARGE.encode())
        self.assertFalse(done)
        self.assertIn(SOURCE, review)
        self.assertLess(len(review), 26000)
        self.assertIn("Partial diff", review)
        self.assertEqual(
            tools.submit(LARGE.encode()),
            (
                True,
                "<<SWE_AGENT_SUBMISSION>>\n" + LARGE + "\n<<SWE_AGENT_SUBMISSION>>\n",
            ),
        )

    def test_source_wins_over_noise_and_multiple_hunks_remain(self):
        self.assertEqual(ranked(LARGE)[0][0], "source/widget.cpp")
        h = (
            edit("code.go", "a" * 28000)
            + "@@ -23 +23 @@\n+middle_change\n@@ -500 +503 @@\n+"
            + "b" * 29000
        )
        for limit in (5000, 17000, 18000, 24000):
            s = display_diff(h + LARGE, limit)
            self.assertLessEqual(len(s), limit)
            self.assertIn("middle_change", s)
            self.assertIn("return process(item);", s)

    def test_artifacts_existing_only(self):
        self.assertEqual(list(affected_tests(TEST + SOURCE)), ["tests/widget.cpp"])
        self.assertFalse(affected_tests(edit("tests/new.cc", "more", True)))
        self.assertIn("pkg/widget_test.go", affected_tests(edit("pkg/widget_test.go")))
        self.assertFalse(affected_tests(edit("src/contest/cache.hpp")))

    def test_skewed_count_does_not_exceed_budget(self):
        many = "".join(edit(f"generated/obj{n}.hpp", "x" * 120) for n in range(500))
        self.assertIn("return process", display_diff(many + SOURCE, 5000))
        self.assertLessEqual(len(display_diff(many + SOURCE, 5000)), 5000)


class Review(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / "checkpoints").mkdir()
        self.box = Mock(image="image", head="head", writer_context={})
        self.box.diff.return_value = SOURCE.encode()
        self.agent = Solver("make a repair", self.box, Ledger(folder), Mock())
        self.agent.checks.submission_failure = Mock(return_value="")

    def test_consumer_and_reviewer_see_middle(self):
        with patch("harness_v27.agent.navigate", return_value="") as nav:
            text = self.agent.patch_prompt(Mock(), LARGE, [])
            self.assertIn(SOURCE, text)
            self.assertTrue(
                any(
                    len(c.args) > 3 and c.args[2] == "source/widget.cpp"
                    for c in nav.call_args_list
                )
            )

    def test_late_change_warns_once_preserves_intentional_edit(self):
        self.assertEqual(self.agent._submit()[0], "review")
        self.box.diff.return_value = (SOURCE + TEST).encode()
        op, msg = self.agent._submit()
        self.assertEqual(op, "review")
        self.assertIn("tests/widget.cpp", msg)
        self.assertEqual(self.agent._submit()[0], "submit")
        self.assertEqual(self.agent.patch, (SOURCE + TEST).encode())
        self.assertEqual(self.agent.checks.submission_failure.call_count, 1)
        self.agent.model.call.assert_not_called()

    def test_existing_edit_unchanged_or_removed(self):
        for diff in (TEST + SOURCE, SOURCE):
            self.agent.prodded.clear()
            self.agent.review_tests = affected_tests(TEST + SOURCE)
            self.agent.patch = diff.encode()
            self.assertFalse(self.agent.late_test_warning())

    def test_same_path_different_change(self):
        self.agent.review_tests = affected_tests(TEST + SOURCE)
        self.agent.patch = (
            TEST.replace("assert(ok)", "assert(other)") + SOURCE
        ).encode()
        self.assertTrue(self.agent.late_test_warning())

    def test_no_last_turn_intervention(self):
        self.agent.review_tests = {}
        self.agent.turn = TURN_LIMIT
        self.agent.patch = TEST.encode()
        self.assertFalse(self.agent.late_test_warning())

    def test_ctest_guidance_but_no_promotion(self):
        s = self.agent
        s.refresh()
        s.focus = "verify"
        self.box.run_writer.return_value = (
            0,
            "Test project /tmp/build\n    Start 7: api.roundtrip\n1/1 Test #7: api.roundtrip ....................   Passed    0.01 sec\n\n100% tests passed, 0 tests failed out of 1\n",
            "",
        )
        cmd = "ctest --test-dir /tmp/build -R api --output-on-failure"
        self.assertIn(CTEST_GUIDE, s.bash(cmd))
        self.assertNotIn(CTEST_GUIDE, s.bash(cmd))
        self.assertEqual(s.focus, "verify")
        self.assertFalse(s.checks.good(digest(s.patch)))
        self.assertIn(CTEST_GUIDE, s._submit()[1])
        self.assertEqual(s._submit()[0], "submit")
        s.refresh()
        self.box.diff.return_value = TEST.encode()
        s.refresh()
        self.assertNotIn(CTEST_GUIDE, s.follow_up())
