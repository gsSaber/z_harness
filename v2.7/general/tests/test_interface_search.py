"""Exercise original-line selection against small, isolated Git checkouts."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from harness.contract import original_lines


class InterfaceSearchTests(TestCase):
    def search(self, issue, files):
        with TemporaryDirectory() as tmp:
            env = {
                "PATH": os.environ["PATH"],
                "HOME": tmp,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
            subprocess.run(["git", "init", "-q"], cwd=tmp, env=env, check=True)
            originals = set()
            for name, source in files.items():
                path = Path(tmp) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source, encoding="utf-8")
                originals.update(
                    f"{name}:{n}:{line}"
                    for n, line in enumerate(source.splitlines(), 1)
                )
            subprocess.run(["git", "add", "."], cwd=tmp, env=env, check=True)
            calls = 0
            observed = set()

            def run(argv, timeout):
                nonlocal calls
                calls += 1
                self.assertLessEqual(calls, 4)
                proc = subprocess.run(
                    argv,
                    cwd=tmp,
                    env=env,
                    timeout=timeout,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                observed.update(proc.stdout.splitlines())
                return proc.returncode, proc.stdout, proc.stderr

            rows = original_lines(run, issue)
            self.assertLessEqual(len(rows), 24)
            self.assertLessEqual(set(rows), originals & observed)
            return rows

    def test_go_flag_registration_and_public_spelling(self):
        registration = (
            'var policy = flag.String("cache-policy", "read-only", "Cache policy")'
        )
        caller = '    run("--cache-policy", "write-back")'
        guide = "Use `--cache-policy` to override the read-only default."
        rows = self.search(
            'Expose --cache-policy while preserving the default "read only" mode.',
            {
                "cmd/root.go": f'package main\nimport "flag"\n{registration}\n',
                "cmd/root_test.go": f"package main\nfunc example() {{\n{caller}\n}}\n",
                "docs/usage.md": f"# Cache\n{guide}\n",
            },
        )
        self.assertIn(f"cmd/root.go:3:{registration}", rows)
        self.assertIn(f"cmd/root_test.go:3:{caller}", rows)
        self.assertIn(f"docs/usage.md:2:{guide}", rows)

    def test_python_exact_match_still_finds_family_template_and_sibling(self):
        fast = 'parser.add_argument("--format-fast", action="store_true")'
        balanced = 'parser.add_argument("--format-balanced", action="store_true")'
        for placeholder in ("<mode>", "{mode}"):
            with self.subTest(placeholder=placeholder):
                guide = f"Select a conversion mode with `--format-{placeholder}`."
                rows = self.search(
                    'Add a "lossless" conversion strategy alongside --format-fast.',
                    {
                        "src/cli.py": f"{fast}\n{balanced}\n",
                        "docs/usage.md": f"# Conversion\n{guide}\n",
                        **{
                            f"docs/example{n}.md": f"tool --format-fast sample{n}.txt\n"
                            for n in range(8)
                        },
                    },
                )
                self.assertIn(f"src/cli.py:1:{fast}", rows)
                self.assertIn(f"src/cli.py:2:{balanced}", rows)
                self.assertIn(f"docs/usage.md:2:{guide}", rows)

    def test_missing_name_recovers_documentation_after_noisy_source_hits(self):
        guide = "The transport mode is selected when the client opens a connection."
        caller = 'run("--transport-direct")'
        rows = self.search(
            "Expose --transport-buffered without changing current behavior.",
            {
                "app/args.py": "\n".join(
                    f'parser.add_argument("--transport-other{i}")' for i in range(20)
                ),
                "app/test_flags.py": caller,
                "docs/guide.md": guide,
            },
        )
        self.assertIn(f"docs/guide.md:1:{guide}", rows[:4])
        self.assertIn(f"app/test_flags.py:1:{caller}", rows[:4])
        self.assertFalse(any("--transport-buffered" in x for x in rows))
