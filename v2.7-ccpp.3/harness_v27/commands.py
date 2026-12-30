"""Recognize reproducible test command lines. Never execute them here."""

import ast
import posixpath
import re
import shlex

# One reserved path outside the checkout. The controller never opens it on the host.
REPRO = "/tmp/repro.py"
_WRITE_REPRO = re.compile(
    r"(?:cd[ \t]+/testbed/?[ \t]*&&[ \t]*)?cat[ \t]*>[ \t]*/tmp/repro\.py[ \t]*<<[ \t]*'([A-Za-z_]\w*)'[ \t]*"
)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_FLAGS = ("-B", "-u", "-E", "-I", "-s", "-S")

# shlex would silently turn some expansions into literal argv. Allow only
# inert shell words; a final dollar is common in anchored Go test selectors.
_LITERAL = re.compile(
    r"""(?:[\w./:@%+,=^ \t-]|\$(?=[ \t]|$)|'[^']*'|"(?:[^"$`\\!]|\$(?="))*")+"""
)


def _temporary(arg):
    path = arg.partition("=")[-1] if arg.startswith("-") and "=" in arg else arg
    path = posixpath.normpath(posixpath.join("/testbed", path)).lstrip("/")
    return path.partition("/")[0] == "tmp"


def direct_ctest(argv):
    """Only ordinary test execution, never dashboard, script or list mode.

    Build trees can live in /tmp. CTest results are observations only; they
    cannot be replayed by transferring a binary or assuming a prior build.
    """
    if not argv or argv[0] not in ("ctest", "/usr/bin/ctest", "/usr/local/bin/ctest"):
        return False
    options = iter(argv[1:])
    for option in options:
        if option in ("--output-on-failure", "--stop-on-failure", "--no-tests=error"):
            continue
        if re.fullmatch(r"-j[1-9]\d*", option):
            continue
        if option not in (
            "--test-dir",
            "-R",
            "--tests-regex",
            "-E",
            "--exclude-regex",
            "-L",
            "--label-regex",
            "-LE",
            "--label-exclude",
            "-C",
            "--build-config",
            "-j",
            "--parallel",
            "--timeout",
        ):
            return False
        value = next(options, "")
        if not value or value.startswith("-") or value == REPRO or "\n" in value:
            return False
    return True


def test_argv(command: str) -> list[str] | None:
    """Return direct argv for a sandbox, never an authorization to run on the host."""
    if not isinstance(command, str) or "\0" in command:
        return None
    # A redundant cd to the known container working directory has no effect.
    command = re.sub(r"^cd[ \t]+/testbed/?[ \t]*&&[ \t]*", "", command, count=1)
    if not _LITERAL.fullmatch(command):
        return None
    argv = shlex.split(command)
    args = argv
    if (
        len(args) > 1
        and args[0].split("/")[-1] in ("poetry", "uv")
        and args[1] == "run"
    ):
        args = args[2:]
    if not args or any(
        a in ("-h", "--help", "--version", "--co", "--collect-only") for a in args
    ):
        return None
    name = args[0].split("/")[-1]
    if name == "ctest":
        return argv if direct_ctest(argv) else None
    # A copy on the host is never assumed. Only the reserved script can be
    # transferred to a clean replica, as a standalone Python invocation.
    if any(_temporary(a) for a in argv[:-1]):
        return None
    if _temporary(argv[-1]):
        if (
            _PYTHON.fullmatch(name)
            and args[-1] == REPRO
            and all(a in _FLAGS for a in args[1:-1])
        ):
            return argv
        return None
    if name in ("pytest", "py.test"):
        return argv
    if name == "go" and args[1:2] == ["test"]:
        if any(a.split("=")[0] in ("-c", "-list", "-exec") for a in args[2:]):
            return None
        return argv
    if not _PYTHON.fullmatch(name):
        return None
    args = args[1:]
    while args and args[0] in _FLAGS:
        args = args[1:]
    if len(args) >= 2 and args[0] == "-m" and args[1] in ("pytest", "unittest"):
        return argv
    if len(args) >= 2 and args[0] == "-c":
        try:
            statements = ast.parse(args[1]).body
        except (SyntaxError, ValueError, RecursionError):
            return None
        # Never mistake a quoted assertion, comment or uncalled function for a probe.
        if any(isinstance(s, ast.Assert) for s in statements):
            return argv
    return None


def repro_command(command: str) -> tuple[list[str], str] | None:
    """Recognize only a literal here-document followed by one direct probe.

    Replay stores only the script and the interpreter argv. Never replay a shell
    wrapper, infer a verdict from a pipeline, or look past an earlier delimiter.
    """
    head, sep, rest = command.strip().partition("\n")
    match = _WRITE_REPRO.fullmatch(head)
    if not sep or not match or "\0" in rest or "\r" in rest:
        return None
    lines = rest.split("\n")
    if len(lines) < 3 or lines[-2] != match[1] or match[1] in lines[:-2]:
        return None
    source = "\n".join(lines[:-2]) + "\n"
    if not source.strip() or len(source.encode()) > 32768:
        return None
    argv = test_argv(lines[-1].strip())
    if argv and argv[-1] == REPRO:
        return argv, source
    return None
