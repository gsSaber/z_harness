"""Offline regression tests for the C/C++ build of the v2.7 verifier."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from harness_v27.checks import Checks
from harness_v27.commands import test_argv as classify
from harness_v27.ledger import Ledger, digest
from harness_v27.sandbox import Box
from harness_v27.verify import pair, parse

ARGS = ["ctest", "--test-dir", "/tmp/build", "-R", "api", "--output-on-failure"]
GREEN = """Test project /tmp/build
    Start 7: api.roundtrip
1/1 Test #7: api.roundtrip ....................   Passed    0.01 sec

100% tests passed, 0 tests failed out of 1

Total Test time (real) =   0.01 sec
"""
RED = (
    GREEN.replace("   Passed", "***Failed")
    .replace("100%", "0%")
    .replace("0 tests failed", "1 tests failed")
)


class TestCTest(unittest.TestCase):
    def test_only_direct_commands(self):
        self.assertEqual(classify(" ".join(ARGS)), ARGS)
        self.assertEqual(
            classify("cd /testbed && ctest -R '^api(A|B)$' -j2"),
            ["ctest", "-R", "^api(A|B)$", "-j2"],
        )
        for line in (
            "ctest -N",
            "ctest --show-only=json-v1",
            "ctest -S script.cmake",
            "ctest --build-and-test . build",
            "ctest --help",
            "ctest -R",
            "ctest | tail",
            "ctest && true",
            "ctest || true",
            "ctest 2>&1",
            "ctest --test-dir $BUILD",
            "cmake --build /tmp/build",
            "make",
            "ninja",
        ):
            with self.subTest(line=line):
                self.assertIsNone(classify(line))

    def test_concrete_cases(self):
        good = parse(ARGS, GREEN, "", 0)
        bad = parse(ARGS, RED, "Errors while running CTest", 8)
        self.assertEqual((good["status"], good["passed"]), ("pass", 1))
        self.assertEqual((bad["status"], bad["failed"]), ("fail", 1))
        self.assertEqual(bad["cases"], {"api.roundtrip": "fail"})
        self.assertTrue(good["observation_only"])
        self.assertEqual(pair(bad, good)["status"], "inconclusive")
        self.assertEqual(
            parse(ARGS, RED.replace("Failed", "Timeout"), "", 8)["status"], "timeout"
        )
        self.assertEqual(parse(ARGS, GREEN, "", 124)["status"], "timeout")

    def test_reject_empty_skipped_missing_and_inconsistent_results(self):
        for out, err, code in (
            ("", "No tests were found!!!", 0),
            ("[100%] Built target test", "", 0),
            ("100% tests passed, 0 tests failed out of 1", "", 0),
            (GREEN.replace("Passed", "***Skipped"), "", 0),
            (GREEN.replace("Passed", "***Not Run (Disabled)"), "", 0),
            (GREEN.replace("out of 1", "out of 2"), "", 0),
            (GREEN.replace("1/1", "1/2"), "", 0),
            (GREEN + GREEN, "", 0),
            (GREEN, "Unable to find executable: binary", 0),
            (GREEN, "", 8),
            (
                GREEN.replace("1/1", "1/2")
                .replace(
                    "100%", "2/2 Test #8: api.other ....***Skipped  0.00 sec\n100%"
                )
                .replace("out of 1", "out of 2"),
                "",
                0,
            ),
        ):
            with self.subTest(out=out, err=err):
                self.assertNotEqual(parse(ARGS, out, err, code)["status"], "pass")

    def test_no_stale_binary_replay_or_ranking(self):
        with tempfile.TemporaryDirectory() as tmp:
            checks = Checks(Box("img"), Ledger(Path(tmp)))
            checks.replica = Mock(active=False, image="img")
            checks.observe(b"", ARGS, RED, "", 8, 1, before_edit=True)
            checks.observe(b"change", ARGS, GREEN, "", 0, 1)
            self.assertIsNone(checks.original())
            self.assertEqual(checks.rank(digest(b"change")), 0)
            self.assertEqual(checks.submission_failure(b"change"), "")
            self.assertEqual(checks.seal(b"change"), (b"change", "applicable"))
            checks.replica.run.assert_not_called()
            with self.assertRaises(ValueError):
                checks.execute(b"change", ARGS)

    def test_regenerated_replica_for_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            checks = Checks(Box("img"), Ledger(Path(tmp)))
            checks.replica = Mock(active=True, image="img")
            checks.replica.diff.return_value = b""
            checks.replica.run.return_value = 0, "", ""
            checks.replica.stop.side_effect = lambda: setattr(
                checks.replica, "active", False
            )
            checks.execute(b"change", ["python", "-c", "assert True"], compare=False)
            checks.replica.stop.assert_called_once()
            checks.replica.start.assert_called_once()
            self.assertEqual(checks.rank(digest(b"change")), 1)

    def test_compiler_failure_is_not_a_behavioral_reproduction(self):
        for message, expected in (
            ("example.cpp:2:5: error: expected expression", "build_error"),
            ("src/test.c:3: fatal error: zlib.h: No such file or directory", "blocked"),
            (
                "FileNotFoundError: [Errno 2] No such file or directory: 'g++'",
                "blocked",
            ),
            ("AssertionError: wrong length", "fail"),
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    parse(["python", "/tmp/repro.py"], "", message, 1)["status"],
                    expected,
                )


if __name__ == "__main__":
    unittest.main()
