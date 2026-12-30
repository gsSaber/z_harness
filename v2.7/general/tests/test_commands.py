import unittest

from harness.commands import test_argv as classify


class CommandTests(unittest.TestCase):
    def test_direct_tests_keep_original_arguments(self):
        examples = {
            "pytest": ["pytest"],
            ".venv/bin/pytest -q 'tests/test_a.py::test_x[0]'": [
                ".venv/bin/pytest",
                "-q",
                "tests/test_a.py::test_x[0]",
            ],
            "python -m pytest -k 'small and not flaky'": [
                "python",
                "-m",
                "pytest",
                "-k",
                "small and not flaky",
            ],
            "python3 -m unittest discover -s tests": [
                "python3",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
            ],
            "uv run pytest -x": ["uv", "run", "pytest", "-x"],
            "poetry run .venv/bin/python3.12 -B -m pytest": [
                "poetry",
                "run",
                ".venv/bin/python3.12",
                "-B",
                "-m",
                "pytest",
            ],
            "/opt/venv/bin/python -m unittest": [
                "/opt/venv/bin/python",
                "-m",
                "unittest",
            ],
            "go test -count=1 -run '^Test(A|B)$' ./...": [
                "go",
                "test",
                "-count=1",
                "-run",
                "^Test(A|B)$",
                "./...",
            ],
            'go test -run "^TestA$" ./pkg': ["go", "test", "-run", "^TestA$", "./pkg"],
            "go test -run ^TestA$ ./...": ["go", "test", "-run", "^TestA$", "./..."],
        }
        for cmd, argv in examples.items():
            with self.subTest(command=cmd):
                self.assertEqual(classify(cmd), argv)

    def test_inline_assertion_is_only_parsed(self):
        script = 'raise RuntimeError("never run this"); assert f() == "a|b"'
        self.assertEqual(classify(f"python -c '{script}'"), ["python", "-c", script])
        self.assertEqual(
            classify('python -c "x = 2; assert x > 1"'),
            ["python", "-c", "x = 2; assert x > 1"],
        )
        self.assertEqual(
            classify("python -c 'from pkg import x\nassert x'"),
            ["python", "-c", "from pkg import x\nassert x"],
        )

    def test_reject_non_tests(self):
        for cmd in (
            "",
            "  ",
            "uv run",
            "python",
            "poetry install",
            "pytest --collect-only",
            "python -O -c 'assert False'",
            "python -c 'print(42)'",
            "python -c 'print(\"assert False\")'",
            "python -c 'if False: assert x'",
            "python -c 'def f(): assert x'",
            "python -c '# assert x'",
            "python -c 'assert x ='",
            "python /tmp/task.py",
            "go test -c",
            "go test -list=.",
            "go build",
            "echo pytest",
        ):
            with self.subTest(command=cmd):
                self.assertIsNone(classify(cmd))

    def test_reject_shell_syntax(self):
        for cmd in (
            "pytest -q | tail",
            "pytest||true",
            "pytest&&echo ok",
            "pytest;pwd",
            "pytest &",
            "pytest 2>&1",
            "pytest >log",
            "pytest <(echo a)",
            "python -m pytest $TEST",
            'pytest "${TEST}"',
            "pytest $(echo x)",
            'pytest "`echo x`"',
            "pytest tests/*.py",
            "pytest a?.py",
            "pytest [ab]",
            "pytest {1,2}",
            "pytest ~/project",
            "pytest #comment",
            "pytest\npwd",
            "pytest '",
            'pytest "',
            "pytest \0",
            "pytest --version",
            "alias=1 pytest",
        ):
            with self.subTest(command=cmd):
                self.assertIsNone(classify(cmd))
