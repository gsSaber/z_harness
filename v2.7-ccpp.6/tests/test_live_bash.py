"""Opt-in checks for writer persistence and independent verification.

Set HARNESS_INTEGRATION_IMAGE to a local C/C++ image. No model or network
access is needed. Both the source fixture and scratch files live on tmpfs.
"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness_v27.agent import Solver
from harness_v27.ledger import Ledger
from harness_v27.sandbox import Box, docker

IMAGE = os.getenv("HARNESS_INTEGRATION_IMAGE")
INIT = """set -eu
test ! -e /testbed/.git
git init -q
test -d mnt_tmp
echo 'int twice(int x) { return x + 2; }' > twice.cpp
echo 'int twice(int); int main() { return twice(7) != 14; }' > main.cpp
git add twice.cpp main.cpp
export GIT_AUTHOR_DATE=2025-01-01T00:00:00Z GIT_COMMITTER_DATE=2025-01-01T00:00:00Z
git -c user.name=Fixture -c user.email=fixture@localhost commit -qm initial
git rev-parse HEAD
"""


@unittest.skipUnless(IMAGE, "set HARNESS_INTEGRATION_IMAGE to a local C/C++ image")
class LiveBashTest(unittest.TestCase):
    def start_fixture(self, box):
        docker(
            "run",
            "--rm",
            "-d",
            "--pull=never",
            "--init",
            "--network=none",
            "--security-opt=no-new-privileges",
            "--cap-drop=NET_RAW",
            "--cpus=1",
            "--memory=1g",
            "--pids-limit=128",
            "--tmpfs=/testbed:rw,exec,nosuid,nodev,size=64m",
            "--tmpfs=/testbed/mnt_tmp:rw,nosuid,nodev,size=1m",
            "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=64m",
            "--name",
            box.name,
            "-w",
            "/testbed",
            "--entrypoint",
            "sleep",
            box.image,
            "180",
        )
        box.active = True
        self.addCleanup(box.stop)
        head = box.must(["sh", "-c", INIT]).decode().strip()
        if box.head is not None:
            self.assertEqual(box.head, head)
        box.head = head
        return box

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        ledger = Ledger(Path(temp.name))
        (ledger.folder / "checkpoints").mkdir()
        self.work = self.start_fixture(Box(IMAGE))
        self.agent = Solver(
            "Fix twice", self.work, ledger, None, review="off", rerank="off"
        )

    def bash(self, command, expected=0):
        self.agent.turn += 1
        output = self.agent.bash(command)
        self.assertTrue(output.startswith(f"Exit {expected}\n"), output[:400])
        return output

    def test_writer_state_survives_but_independent_shells_stay_clean(self):
        self.bash(
            "mkdir '/tmp/build dir' && cd '/tmp/build dir' && "
            "export WRITER_BUILD=release && private_value=17 && "
            'writer_fn() { printf \'%s/%s\' "$WRITER_BUILD" "$private_value"; }'
        )
        self.assertIn("/tmp/build dir\nrelease/17", self.bash("pwd; writer_fn"))
        self.bash(
            """bash -c 'test "$WRITER_BUILD" = release && test -z "${private_value-}"'"""
        )
        clean = [
            "bash",
            "-o",
            "pipefail",
            "-c",
            'test "$PWD" = /testbed && test -z "${WRITER_BUILD-}" && '
            'test -z "${private_value-}" && ! declare -F writer_fn && '
            "export REVIEW_ONLY=yes && cd /tmp",
        ]
        self.assertEqual(self.work.run(clean)[0], 0)
        self.assertEqual(self.work.raw(clean).returncode, 0)
        self.assertEqual(self.work.must(clean), b"")
        self.bash('test -z "${REVIEW_ONLY-}" && test "$PWD" = "/tmp/build dir"')
        self.assertIn("release/17", self.bash("writer_fn"))

    def test_multiline_heredoc_streams_failures_and_stdin(self):
        self.bash("word=expanded")
        result = self.bash(
            """cat <<'END_TEXT'
$word
second line
END_TEXT
printf '%s' "$word" >&2
(exit 17)""",
            17,
        )
        self.assertIn("$word\nsecond line\n", result)
        self.assertIn("STDERR\nexpanded", result)
        self.bash("false | true", 1)
        self.assertEqual(
            self.work.run_writer("printf left; printf right >&2; (exit 7)", timeout=5),
            (7, "left", "right"),
        )
        self.assertEqual(
            self.work.run_writer("cat; printf ready", timeout=5), (0, "ready", "")
        )
        self.bash('test "$word" = expanded')

    def test_timeout_restarts_shell_preserving_files_without_replay(self):
        self.bash("cd /tmp && export WRITER_BUILD=debug")
        code, _, _ = self.work.run_writer(
            "printf begin >> ./started; sleep 20", timeout=2
        )
        self.assertEqual(code, 124)
        self.bash('test "$PWD" = /testbed && test -z "${WRITER_BUILD-}"')
        self.bash('test "$(cat /tmp/started)" = begin')
        self.bash("trial=after_timeout")
        self.bash('test "$trial" = after_timeout')

    def test_editor_and_clean_cpp_replay(self):
        self.bash("mkdir /tmp/build && cd /tmp/build && export WRITER_BUILD=debug")
        build = "c++ /testbed/twice.cpp /testbed/main.cpp -o check && ./check"
        self.bash(build, 1)
        op, result = self.agent._editor(
            {
                "command": "str_replace",
                "path": "/testbed/twice.cpp",
                "old_str": "x + 2",
                "new_str": "x * 2",
            }
        )
        self.assertEqual(op, "str_replace", result)
        self.assertIn(b"+int twice(int x) { return x * 2; }", self.agent.patch)
        self.bash(build)

        # Replace only container provisioning. check_once still runs its own
        # reset, git apply, clean verification command and result parser.
        checks = self.agent.checks
        probe = (
            "import os, subprocess\n"
            "assert os.getcwd() == '/testbed'\n"
            "assert 'WRITER_BUILD' not in os.environ\n"
            "assert not os.path.exists('/tmp/build/check')\n"
            "subprocess.run(['c++','twice.cpp','main.cpp','-o','/tmp/verify'],check=True)\n"
            "assert subprocess.run(['/tmp/verify']).returncode == 0"
        )
        plan = (["python3", "-c", probe], "", "", 30, ".")
        with patch.object(
            checks.replica, "start", lambda: self.start_fixture(checks.replica)
        ):
            verdict, log = checks.check_once(self.agent.patch, plan)
        self.assertEqual(verdict["status"], "pass", log)
        self.assertNotEqual(self.work.name, checks.replica.name)
        self.bash('test "$WRITER_BUILD" = debug && test ! -e /tmp/verify && ./check')
        op, result = self.agent._editor(
            {"command": "undo_edit", "path": "/testbed/twice.cpp"}
        )
        self.assertEqual(op, "undo_edit", result)
        self.assertEqual(self.agent.patch, b"")
        self.bash(build, 1)
        self.assertEqual(self.agent.l.calls, 0)

    def test_seal_preserves_only_an_empty_scratch_mount(self):
        self.bash("echo '// candidate' >> twice.cpp")
        checks = self.agent.checks
        candidate = self.agent.patch
        self.assertTrue(candidate)
        self.start_fixture(checks.replica)
        checks.replica.must(["touch", "unrelated"])
        self.assertEqual(checks.seal(candidate), (candidate, "applicable"))
        checks.replica.must(["sh", "-ec", "test -d mnt_tmp && test ! -e unrelated"])
        self.assertEqual(checks.replica.diff(), candidate)
        checks.replica.must(["touch", "mnt_tmp/.leftover"])
        with self.assertRaisesRegex(ValueError, "nonempty"):
            checks.replica.reset(candidate)
        checks.replica.must(["test", "-f", "mnt_tmp/.leftover"])

    def test_context_sensitive_checks_are_not_credited_as_clean(self):
        cmd = """python3 -c 'assert 7 * 6 == 42'"""
        initial = self.bash(cmd)
        self.assertIn("[test ", initial)
        self.assertTrue(self.work.writer_context["base_environment"])
        self.bash("cd /tmp")
        self.assertIn("Session-specific", self.bash(cmd))
        self.assertIn("[test ", self.bash("cd /testbed && " + cmd))
        self.bash("export WRITER_BUILD=on")
        self.assertIn("Session-specific", self.bash(cmd))
        self.bash("unset WRITER_BUILD")
        self.assertIn("[test ", self.bash(cmd))
        self.bash("python3() { return 0; }")
        self.assertIn("Session-specific", self.bash("python3 -c 'assert False'"))
        self.bash("unset -f python3")
        self.assertIn("[test ", self.bash(cmd))

    def test_exit_noclobber_status_and_raw_data(self):
        run = self.work.run_writer
        self.assertEqual(run("set -C; local_value=ok; printf one"), (0, "one", ""))
        self.assertEqual(
            run('printf "%s" "$local_value"; printf error >&2; (exit 42)'),
            (42, "ok", "error"),
        )
        self.assertEqual(run('printf "%s" "$?"'), (0, "42", ""))
        self.assertEqual(run("printf before; exit 17"), (17, "before", ""))
        self.assertEqual(self.work.writer_context["restart_reason"], "shell_exit")
        self.assertEqual(run('printf "%s" "${local_value-unset}"'), (0, "unset", ""))
        self.assertEqual(self.work.writer_context["generation"], 2)
        self.assertEqual(run(r"printf 'a\0b'; printf z >&2"), (0, "a\0b", "z"))

    def test_background_output_and_large_heredoc_are_isolated(self):
        run = self.work.run_writer
        self.assertEqual(
            run("(sleep 0.5; printf late; printf late >&2) & printf initial"),
            (0, "initial", ""),
        )
        self.assertEqual(run("sleep 1; printf next"), (0, "next", ""))
        text = "item '" * 26000
        self.assertEqual(run("cat <<'EOF'\n" + text + "\nEOF"), (0, text + "\n", ""))
        self.assertEqual(self.work.writer_context["generation"], 1)
