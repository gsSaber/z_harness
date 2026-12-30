"""Independent, throw-away repository and validation containers. No host mounts."""

import re
import subprocess as sp
import time
import uuid
from pathlib import Path, PurePosixPath

from .commands import REPRO
from .ledger import Stop, digest
from .session import WriterSession

BASELINE = Path(__file__).with_name("baseline.sh").read_text()
DOCKER = ["docker"]

# Some task images declare an anonymous volume at /testbed/mnt_tmp.
# Git cannot unlink a mount point. Exempt only the empty mount itself.
_RESET = """\
exclude=()
if [[ -d mnt_tmp && ! -L mnt_tmp ]]; then
    mounted=$(awk '$5 == "/testbed/mnt_tmp" { print 1; exit }' /proc/self/mountinfo)
    if [[ -n $mounted ]]; then
        entry=$(find mnt_tmp -mindepth 1 -print -quit)
        if [[ -n $entry ]]; then
            echo 'refusing to replay with nonempty /testbed/mnt_tmp mount' >&2
            exit 1
        fi
        exclude=(-e /mnt_tmp/)
    fi
fi
git reset --hard "$1" -q
git clean -fdq "${exclude[@]}" -- .
"""


def docker(*args, timeout=120, data=None, check=True):
    r = sp.run([*DOCKER, *args], input=data, capture_output=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(
            "docker " + args[0] + ": " + r.stderr.decode(errors="replace")[-600:]
        )
    return r


def text(b):
    return b.decode(errors="replace")


def safe_path(name):
    p = PurePosixPath(name)
    if (
        not p.parts
        or p.is_absolute()
        or any(part in ("..", ".git") for part in p.parts)
        or any(c in name for c in "\n\r\0")
    ):
        raise ValueError("use a repository-relative file path")
    return str(p)


class Box:
    def __init__(self, image, head=None, name=None):
        self.name = name or "ch-" + uuid.uuid4().hex[:15]
        self.image = image
        self.head = head
        self.active = False
        self.ledger = None
        self.n = 0
        self._writer = None
        self.writer_context = {}

    def start(self):
        if self.active:
            return self
        try:
            docker(
                "run",
                "--pull=never",
                # PID 1 must reap orphaned descendants of interrupted builds.
                "--init",
                "--network=none",
                "--cap-drop=NET_RAW",
                "--security-opt=no-new-privileges",
                "--ulimit",
                "core=0:0",
                "--memory=5g",
                "--cpus=2",
                "--pids-limit=768",
                "--name",
                self.name,
                "--label",
                "project=coding-harness-v2",
                "-d",
                "--entrypoint",
                "sleep",
                self.image,
                "4300",
            )
            self.active = True
            check = docker(
                "inspect",
                "--format",
                "{{.HostConfig.NetworkMode}} {{.Image}}",
                self.name,
            )
            if text(check.stdout).strip() != "none " + self.image:
                raise RuntimeError("sandbox image/network mismatch")
            setup = (
                BASELINE
                + """
test -z "$(git status --porcelain)"
test "$(git rev-list --all --count)" -le 2
test -z "$(git remote)"
command -v timeout >/dev/null
git rev-parse HEAD
"""
            )
            got = (
                text(docker("exec", self.name, "sh", "-c", setup, timeout=300).stdout)
                .strip()
                .splitlines()[-1]
            )
            if self.head and self.head != got:
                raise RuntimeError("checkout mismatch")
            self.head = got
            return self
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self.active:
            try:
                docker("rm", "-fv", self.name, timeout=16, check=False)
            finally:
                self.active = False

    def raw(self, argv, data=None, timeout=20):
        if self.ledger:
            timeout = min(timeout, int(self.ledger.left) - 4)
        if timeout <= 0:
            raise Stop("time")
        return docker(
            "exec",
            "-i",
            "-w",
            "/testbed",
            self.name,
            "timeout",
            "-k",
            "3s",
            str(timeout),
            *argv,
            timeout=timeout + 10,
            data=data,
            check=False,
        )

    def must(self, argv, data=None, timeout=20):
        r = self.raw(argv, data, timeout)
        if (
            r.returncode in (132, 133, 134, 135, 139)
            and argv[0] == "bash"
            and "git add -AN" in str(argv)
        ):
            # Recomputing the index/diff is idempotent on the same working tree.
            r = self.raw(argv, data, timeout)
        if r.returncode:
            raise ValueError(
                text(r.stderr or r.stdout)[-1000:]
                or "process failed " + str(r.returncode)
            )
        return r.stdout

    def run(self, argv, timeout=20):
        t = time.monotonic()
        r = self.raw(argv, timeout=timeout)
        return self._record(argv, t, r.returncode, r.stdout, r.stderr)

    def run_writer(self, command, timeout=60):
        """Only Solver.bash enters this path. All other callers get fresh processes."""
        if not self.active:
            raise RuntimeError("The writer requires a running work box")
        if self.ledger:
            timeout = min(timeout, int(self.ledger.left) - 4)
        if timeout <= 0:
            raise Stop("time")
        if self._writer is None:
            self._writer = WriterSession(DOCKER, self.name)
        started = time.monotonic()
        meta, out, err = self._writer.run(command, timeout)
        code = meta.pop("code")
        self.writer_context = meta
        # Preserve the logical command for search/rerank replay. Execution
        # metadata distinguishes the persistent transport from a new bash -c.
        argv = ["bash", "-o", "pipefail", "-c", command]
        return self._record(argv, started, code, out, err, **meta)

    def _record(self, argv, t, code, stdout, stderr, **metadata):
        if self.ledger:
            self.n += 1
            key = f"{self.name[-5:]}-{self.n:04}"
            logs = self.ledger.folder / "logs"
            logs.mkdir(exist_ok=True)
            (logs / (key + ".out")).write_bytes(stdout)
            (logs / (key + ".err")).write_bytes(stderr)
            self.ledger.event(
                "process",
                argv=argv,
                log=key,
                code=code,
                seconds=round(time.monotonic() - t, 3),
                **metadata,
            )
        return code, text(stdout), text(stderr)

    def read_repro(self):
        """Read bounded UTF-8 text from the container only, never a host path."""
        r = self.raw(
            [
                "sh",
                "-ec",
                'test -f "$1" && test ! -L "$1" && head -c 32769 -- "$1"',
                "read",
                REPRO,
            ],
            timeout=5,
        )
        if r.returncode or len(r.stdout) > 32768:
            return ""
        try:
            return r.stdout.decode()
        except UnicodeDecodeError:
            return ""

    def diff(self):
        try:
            return self._diff(35)
        except ValueError as exc:
            if "process failed 124" not in str(exc) and "timed out" not in str(exc):
                raise
            if self.ledger and self.ledger.left < 180:
                raise Stop("diff_timeout") from exc
            if self.ledger:
                self.ledger.event("diff_retry", reason="timeout")
            return self._diff(90)

    def _diff(self, seconds):
        # Capture both new files and staged changes. Never rely on model-selected paths.
        return self.must(
            [
                "bash",
                "-ec",
                """git add -AN -- .
git -c core.quotePath=false diff --no-ext-diff --binary "$1" -- .
""",
                "diff",
                self.head,
            ],
            timeout=seconds,
        )

    def reset(self, patch=b""):
        self.must(["bash", "-ec", _RESET, "reset", self.head], timeout=40)
        if patch:
            self.must(["git", "apply", "--index", "--whitespace=nowarn", "-"], patch)
            if self.diff() != patch:
                raise ValueError("round-trip diff changed during replay")

    def edit(self, path, old, new, expected=""):
        path = safe_path(path)
        # Never follow links outside the repository. An empty match is create-only.
        resolved = text(self.must(["realpath", "-m", "--", path])).strip()
        if resolved != "/testbed/" + path:
            raise ValueError("symlink or non-canonical path, use the real in-repo file")
        if not old:
            self.must(
                [
                    "bash",
                    "-ec",
                    'set -C; mkdir -p -- "$(dirname -- "$1")"; cat > "$1"',
                    "create",
                    path,
                ],
                new.encode(),
            )
            return digest(new)
        raw = self.must(["cat", "--", path])
        if expected and digest(raw) != expected:
            raise ValueError("stale file hash, read it again")
        src = raw.decode()
        if src.count(old) != 1:
            raise ValueError(
                f"old string has {src.count(old)} matches, require exactly 1"
            )
        changed = src.replace(old, new, 1).encode()
        self.must(
            [
                "bash",
                "-ec",
                'test "$(sha256sum < "$1" | cut -c1-64)" = "$2"; cat > "$1"',
                "edit",
                path,
                digest(raw),
            ],
            changed,
        )
        return digest(changed)


def thin(s, limit=10000):
    if len(s) <= limit:
        return s
    n = limit // 2
    return (
        s[:n] + "\n... [" + str(len(s) - 2 * n) + " characters omitted] ...\n" + s[-n:]
    )


def project(task):
    if set(task) != {"instance_id", "problem_statement", "docker_image"}:
        raise ValueError("allow only instance_id, problem_statement, docker_image")
    if not re.fullmatch("[a-zA-Z0-9_.-]+", task["instance_id"]) or task[
        "instance_id"
    ] in (".", ".."):
        raise ValueError("bad identifier")
    if not task["problem_statement"].strip():
        raise ValueError("empty issue")
    image = task["docker_image"]
    if not re.fullmatch("[A-Za-z0-9][a-zA-Z0-9./_:@-]+", image):
        raise ValueError("invalid Docker reference")
    return text(docker("image", "inspect", "--format", "{{.Id}}", image).stdout).strip()
