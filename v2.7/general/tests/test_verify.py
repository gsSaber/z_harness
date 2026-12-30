"""Verifier contract. Fixtures are local strings. No test runner or API is launched."""

import json
import unittest

from harness.verify import pair, parse

GO = ["go", "test", "-json", "-count=1", "./..."]
PYTEST = ["python3.12", "-m", "pytest", "-q"]
UNIT = ["python", "-m", "unittest", "discover"]


def event(action, test=None, package="repo/pkg", **fields):
    data = dict(Action=action, Package=package, **fields)
    if test:
        data["Test"] = test
    return json.dumps(data) + "\n"


def go_case(name, action="pass", pkg="repo/pkg"):
    return event("run", name, pkg) + event(action, name, pkg)


class GoVerification(unittest.TestCase):
    def test_packages_subtests_and_skip(self):
        log = (
            event("start")
            + event("start", package="other")
            + event("run", "TestParent")
            + go_case("TestParent/a")
            + go_case("TestParent", pkg="other")
            + event("pass", package="other")
            + go_case("TestParent/b", "skip")
            + event("pass", "TestParent")
            + event("pass")
        )
        result = parse(GO, log, "", 0)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(
            (result["passed"], result["skipped"], result["matched"]), (2, 1, 3)
        )
        self.assertEqual(result["cases"]["other::TestParent"], "pass")

    def test_failed_children_are_not_double_counted(self):
        log = (
            event("run", "TestA")
            + go_case("TestA/b", "fail")
            + event("fail", "TestA")
            + event("fail")
        )
        r = parse(GO, log, "", 0)
        self.assertEqual((r["status"], r["failed"]), ("fail", 1))
        self.assertIn("repo/pkg::TestA/b", r["failures"])

    def test_failed_parent_after_passing_children(self):
        log = (
            event("run", "TestX")
            + go_case("TestX/passed")
            + event("fail", "TestX")
            + event("fail")
        )
        self.assertEqual(parse(GO, log, "", 1)["failed"], 1)

    def test_empty_package_does_not_mask_real_results(self):
        log = event("skip", package="helper") + go_case("TestA") + event("pass")
        r = parse(GO, log, "", 0)
        self.assertEqual((r["status"], r["empty_packages"]), ("pass", ["helper"]))

    def test_no_target(self):
        for log in (
            event("skip"),
            event("pass"),
            go_case("TestX", "skip") + event("pass"),
            event("output", Output="testing: warning: no tests to run\n")
            + event("pass"),
            event("run", "TestX")
            + go_case("TestX/sub", "skip")
            + event("pass", "TestX")
            + event("pass"),
        ):
            with self.subTest(log=log):
                self.assertEqual(parse(GO, log, "", 0)["status"], "no_tests")

    def test_selector_without_matching_subtest(self):
        cmd = GO[:4] + ["-run", "^TestA$/^missing$"] + GO[4:]
        self.assertEqual(
            parse(cmd, go_case("TestA") + event("pass"), "", 0)["status"], "no_tests"
        )
        self.assertEqual(
            parse(cmd, go_case("TestA/missing") + event("pass"), "", 0)["status"],
            "pass",
        )

    def test_cannot_promote_cache(self):
        log = (
            go_case("TestX")
            + event("output", Output="ok  repo/pkg  (cached)\n")
            + event("pass")
        )
        r = parse(GO, log, "", 0)
        self.assertTrue(r["cached"])
        self.assertEqual(r["status"], "unknown")

    def test_build_failures_in_both_formats(self):
        for log, err in [
            (json.dumps({"Action": "build-fail", "ImportPath": "mod"}), ""),
            (event("fail", FailedBuild="mod"), ""),
            ("", "foo.go:12:7: undefined: xyz"),
            ("FAIL\trepo/pkg [build failed]\n", ""),
        ]:
            with self.subTest(log=log):
                self.assertEqual(parse(GO, log, err, 1)["status"], "build_error")

    def test_blocked(self):
        for err in [
            "go: go.mod file not found",
            "no required module provides package example.com/a",
            "build constraints exclude all Go files in repo",
            "go: command not found",
        ]:
            self.assertEqual(parse(GO, event("fail"), err, 1)["status"], "blocked")

    def test_incomplete_output_is_not_a_pass(self):
        for log in (
            "",
            "ok repo/pkg 0.3s",
            event("pass", "TestX") + event("pass"),
            go_case("TestX"),
            event("run", "TestX") + event("pass"),
            go_case("TestX") + event("pass") + '{"Action"',
            "[]\n",
            event("start", package="other") + go_case("TestX") + event("pass"),
        ):
            self.assertNotEqual(parse(GO, log, "", 0)["status"], "pass")

    def test_timeout_and_package_failure(self):
        passed = go_case("TestX") + event("pass")
        self.assertEqual(parse(GO, passed, "", 0, True)["status"], "timeout")
        self.assertEqual(parse(GO, passed, "", 124)["status"], "timeout")
        self.assertEqual(
            parse(
                GO,
                event("output", Output="panic: test timed out after 2s")
                + event("fail"),
                "",
                1,
            )["status"],
            "timeout",
        )
        self.assertEqual(
            parse(GO, go_case("TestX") + event("fail"), "", 0)["status"], "fail"
        )


class PythonVerification(unittest.TestCase):
    def test_pytest_wrappers(self):
        log = "\x1b[32m===== 7 passed, 1 skipped, 3 warnings in 0.30s =====\x1b[0m\n"
        for cmd in (
            PYTEST,
            ["poetry", "run", "pytest"],
            ["poetry", "run", "python", "-m", "pytest"],
            ["/usr/bin/env", "PATH=test", "/tmp/venv/bin/pytest"],
        ):
            r = parse(cmd, log, "", 0)
            self.assertEqual((r["status"], r["passed"], r["skipped"]), ("pass", 7, 1))

    def test_pytest_false_positive_guards(self):
        for log, code in [
            ("no tests ran in 0.03s", 5),
            ("2 skipped in 1s", 0),
            ("1 xfailed in 0.01s", 0),
            ("4 deselected in 0.1s", 0),
        ]:
            self.assertEqual(parse(PYTEST, log, "", code)["status"], "no_tests")
        self.assertEqual(
            parse(PYTEST, "collected 1 item\n", "", 0)["status"], "unknown"
        )
        self.assertNotEqual(parse(PYTEST, "1 passed in 0.1s", "", 2)["status"], "pass")

    def test_pytest_fail_even_if_exit_zero(self):
        log = "FAILED tests/test_config.py::test_default - AssertionError\n1 failed, 4 passed in 0.04s"
        r = parse(PYTEST, log, "", 0)
        self.assertEqual((r["status"], r["passed"], r["failed"]), ("fail", 4, 1))
        self.assertIn("test_default", r["failures"][0])

    def test_pytest_environment_and_syntax_errors(self):
        self.assertEqual(
            parse(PYTEST, "E   ModuleNotFoundError: pkg\n1 error in 0.10s", "", 2)[
                "status"
            ],
            "blocked",
        )
        self.assertEqual(
            parse(PYTEST, "E   SyntaxError: invalid syntax\n1 error in 0.1s", "", 2)[
                "status"
            ],
            "build_error",
        )

    def test_unittest(self):
        for log, status, passed, failed, skipped in [
            ("Ran 3 tests in 0.15s\n\nOK (skipped=1)", "pass", 2, 0, 1),
            ("Ran 1 test in 0.20s\nOK", "pass", 1, 0, 0),
            ("Ran 0 tests in 0.000s\n\nOK", "no_tests", 0, 0, 0),
            ("Ran 1 test in 0.000s\nOK (skipped=1)", "no_tests", 0, 0, 1),
            (
                "Ran 4 tests in 1.20s\n\nFAILED (failures=1, errors=1, skipped=1)",
                "fail",
                1,
                2,
                1,
            ),
            ("", "unknown", 0, 0, 0),
        ]:
            r = parse(UNIT, "", log, 0)
            self.assertEqual(
                (r["status"], r["passed"], r["failed"], r["skipped"]),
                (status, passed, failed, skipped),
            )

    def test_probe(self):
        cmd = ["python", "-c", "a = 1; assert a == 1"]
        self.assertEqual(parse(cmd, "", "", 0)["status"], "pass")
        self.assertEqual(parse(cmd, "", "AssertionError: bad\n", 1)["status"], "fail")
        for cmd in (
            ["python", "-c", 'print("hello")'],
            ["python", "/tmp/p.py"],
            ["python", "-O", "-c", "assert False"],
            ["python", "-c", "if False: assert False"],
        ):
            self.assertEqual(parse(cmd, "", "", 0)["status"], "unknown")
        self.assertEqual(
            parse(["python", "/tmp/p.py"], "HARNESS_PROBE_OK\n", "", 0)["status"],
            "pass",
        )
        self.assertEqual(
            parse(["sh", "-c", "pytest | tail"], "1 passed in 1s", "", 0)["status"],
            "unknown",
        )

    def test_inline_assert_and_report(self):
        cmd = ["python", "-c", "assert result == target; print(result)"]
        self.assertEqual(parse(cmd, "5\n", "", 0)["status"], "pass")
        self.assertEqual(
            parse(cmd, "", "Traceback (most recent call last):\nAssertionError", 0)[
                "status"
            ],
            "fail",
        )


class Comparisons(unittest.TestCase):
    def test_more_skips_cannot_prove_a_fix(self):
        a = parse(PYTEST, "1 failed in 1s", "", 1)
        b = parse(PYTEST, "2 passed, 1 skipped in 1s", "", 0)
        self.assertEqual(pair(a, b)["status"], "inconclusive")

    def test_matrix(self):
        passed = parse(PYTEST, "3 passed in 1s", "", 0)
        failed = parse(PYTEST, "2 passed, 1 failed in 1s", "", 1)
        syntax = parse(PYTEST, "SyntaxError: bad", "", 1)
        blocked = parse(PYTEST, "ModuleNotFoundError: pkg", "", 1)
        for a, b, expected in [
            (failed, passed, "fixed"),
            (passed, failed, "regression"),
            (passed, syntax, "regression"),
            (failed, failed, "unchanged"),
            (blocked, passed, "inconclusive"),
            (passed, passed, "unchanged"),
            (failed, parse(PYTEST, "2 passed in 1s", "", 0), "inconclusive"),
            (failed, dict(passed, probe_digest="changed"), "inconclusive"),
        ]:
            self.assertEqual(pair(a, b)["status"], expected)

    def test_different_command(self):
        a = parse(["python", "-c", "assert False"], "", "AssertionError", 1)
        b = parse(["python", "-c", "assert True"], "", "", 0)
        self.assertEqual(pair(a, b)["status"], "inconclusive")

    def test_go_names_not_just_counts(self):
        base = parse(
            GO, go_case("TestA", "fail") + go_case("TestB") + event("fail"), "", 1
        )
        lost = parse(GO, go_case("TestC") + go_case("TestB") + event("pass"), "", 0)
        fixed = parse(GO, go_case("TestA") + go_case("TestB") + event("pass"), "", 0)
        regression = parse(
            GO, go_case("TestA") + go_case("TestB", "fail") + event("fail"), "", 1
        )
        self.assertEqual(pair(base, lost)["status"], "inconclusive")
        self.assertEqual(pair(base, fixed)["status"], "fixed")
        self.assertEqual(pair(base, regression)["status"], "regression")
