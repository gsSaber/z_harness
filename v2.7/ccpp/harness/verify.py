"""Parse complete process output without executing it or consulting the grader.

The controller must pass stdout and stderr before any truncation. A script file
probe prints HARNESS_PROBE_OK on its own line *after* its assertions. The caller
is responsible for freezing probe bytes, the environment and the working dir.
"""

import ast
import hashlib
import json
import re
from collections import Counter
from pathlib import PurePath

from .commands import direct_ctest

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_BLOCKED = re.compile(
    r"(?im)(?:^|[\s:])(?:command not found|executable file not found|permission denied|"
    r"no such file or directory: ['\"]?(?:go|python\S*|pytest)\b|"
    r"no such file or directory: ['\"]?(?:ctest|cmake|ninja|make|g\+\+|gcc|clang\+\+|clang|cc|c\+\+)(?=['\"\s]|$)|"
    r"fatal error: [^\n]+(?:No such file or directory|file not found)|"
    r"ModuleNotFoundError:|No module named |ImportError: cannot import name|"
    r"go\.mod file not found|cannot find main module|cannot load module|cannot find GOROOT|"
    r"no required module provides package|missing go\.sum entry|cannot find package|"
    r"module lookup disabled|go: updates to go\.mod needed|go\.mod requires go|"
    r"build constraints exclude all Go files|no Go files in |"
    r"directory prefix .* does not contain main module|"
    r"cgo: C compiler .* not found|network is unreachable|temporary failure in name resolution|"
    r"cannot find module providing package|dial tcp: lookup|"
    r"no space left on device|resource temporarily unavailable|"
    r"pytest: error: unrecognized arguments|ERROR: file or directory not found)"
)
_BUILD = re.compile(
    r"(?im)^.+?\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx):\d+(?::\d+)?:\s+(?:fatal )?error:|"
    r"^(?:CMake Error\b|ninja: (?:error:|build stopped:)|collect2: error:|(?:/\S*/)?ld: .*undefined reference)|"
    r"\[build failed\]|\[setup failed\]|^.*?\.go:\d+(?::\d+)?:\s+\S|"
    r"^(?:SyntaxError|IndentationError|TabError):|^E\s+(?:SyntaxError|IndentationError|TabError):"
)
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?$")
_PROBE_OK = "HARNESS_PROBE_OK"


def _mode(argv):
    if direct_ctest(argv):
        return "ctest", argv[1:]
    args = list(argv)
    if args and PurePath(args[0]).name == "env":
        args.pop(0)
        while args and "=" in args[0]:
            args.pop(0)
    if (
        len(args) >= 2
        and PurePath(args[0]).name in ("poetry", "uv", "pipenv")
        and args[1] == "run"
    ):
        args = args[2:]
    if not args:
        return "unknown", []
    exe, args = PurePath(args[0]).name, args[1:]
    if exe == "go" and args[:1] == ["test"]:
        return "go", args[1:]
    if _PYTHON.fullmatch(exe):
        while args and args[0] in ("-I", "-B", "-u", "-E", "-s", "-S"):
            args = args[1:]
        if args[:1] == ["-m"] and len(args) >= 2:
            exe, args = args[1], args[2:]
        elif args and (args[0] == "-c" or args[0].endswith(".py")):
            return "probe", args
    if exe in ("pytest", "py.test", "unittest"):
        return ("unittest" if exe == "unittest" else "pytest"), args
    return "unknown", args


def _result(status, reason, passed=0, failed=0, skipped=0, failures=(), **extra):
    return dict(
        status=status,
        passed=passed,
        failed=failed,
        skipped=skipped,
        matched=passed + failed + skipped,
        summary=f"{reason} ({passed} passed, {failed} failed, {skipped} skipped)",
        failures=[s[:300] for s in failures if s][:30],
        **extra,
    )


def _problem(text, code):
    if code in (126, 127) or _BLOCKED.search(text):
        return "blocked"
    if _BUILD.search(text):
        return "build_error"
    return None


_CTEST_ROW = re.compile(
    r"^\s*(\d{1,8})/(\d{1,8}) Test\s+#(\d+): (.+?)\s+\.{2,}\s*"
    r"(?:\*{3})?(Passed|Failed|Skipped|Not Run(?: \(Disabled\))?|Timeout|"
    r"Exception: .+?)\s+[\d.]+ sec\s*$"
)
_CTEST_SUMMARY = re.compile(
    r"^(\d{1,3})% tests passed, (\d{1,8}) tests failed out of (\d{1,8})\s*$"
)


def _ctest(stdout, stderr, code):
    """Require complete, unique test rows as well as a consistent final count."""
    cases, failures, numbers = {}, [], set()
    summary = total = None
    invalid = timed_out = missing = False
    for line in stdout.splitlines():
        if match := _CTEST_SUMMARY.fullmatch(line):
            invalid |= summary is not None
            summary = tuple(map(int, match.groups()))
        elif match := _CTEST_ROW.fullmatch(line):
            index, size, number, name, state = match.groups()
            invalid |= (
                summary is not None
                or int(index) != len(cases) + 1
                or total not in (None, int(size))
                or number in numbers
                or name in cases
            )
            total = int(size)
            numbers.add(number)
            if state == "Passed":
                cases[name] = "pass"
            elif state in ("Skipped", "Not Run (Disabled)", "Not Run"):
                missing |= state == "Not Run"
                cases[name] = "skip"
            else:
                timed_out |= state == "Timeout"
                cases[name] = "fail"
                failures.append(name + ": " + state)
        elif re.match(r"^\s*\d+/\d+ Test\s+#", line):
            invalid = True
    text = stdout + "\n" + stderr
    counts = Counter(cases.values())
    passed, failed, skipped = counts["pass"], counts["fail"], counts["skip"]
    if missing or re.search(
        r"Could not find executable|Unable to find executable", text
    ):
        status = "blocked"
    elif timed_out:
        status = "timeout"
    elif _problem(text, code):
        status = _problem(text, code)
    elif "No tests were found" in text or summary == (0, 0, 0):
        status = "no_tests"
    elif invalid or not summary or total != len(cases) or not total:
        status = "unknown"
    elif failed:
        status = "fail"
    elif skipped:
        status = "no_tests" if not passed else "unknown"
    elif code or summary != (100, 0, passed):
        status = "unknown"
    else:
        status = "pass"
    if not failures and status in ("unknown", "blocked", "build_error"):
        failures = text.strip().splitlines()[-3:]
    return _result(
        status,
        f"ctest {status}, build freshness unverified",
        passed,
        failed,
        skipped,
        failures,
        cases=cases,
    )


def _go(args, stdout, stderr, code):
    # Terminal events at package scope are distinct from test verdicts.
    # Parallel subtests can interleave, and failed children fail parents too.
    states, packages, messages = {}, {}, [stderr]
    ran, seen, empty, cached = set(), set(), set(), set()
    build = malformed = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            event = None
        if not isinstance(event, dict) or not isinstance(event.get("Action"), str):
            malformed = True
            messages.append(line)
            continue
        action = event["Action"]
        pkg = event.get("Package") or event.get("ImportPath")
        name = event.get("Test", "")
        output = event.get("Output", "")
        if (
            not isinstance(pkg, str)
            or not isinstance(name, str)
            or not isinstance(output, str)
        ):
            malformed = True
            continue
        build |= action == "build-fail" or bool(event.get("FailedBuild"))
        if not action.startswith("build-"):
            seen.add(pkg)
        if output:
            messages.append(output.rstrip())
            if not name and "(cached)" in output:
                cached.add(pkg)
            if not name and re.search(
                r"no tests to run|no test files|no tests matched", output, re.IGNORECASE
            ):
                empty.add(pkg)
        if name:
            key = (pkg, name)
            if action == "run":
                ran.add(key)
            elif action in ("pass", "fail", "skip"):
                if key not in ran or key in states:
                    malformed = True
                states[key] = action
        elif action in ("pass", "fail", "skip"):
            packages[pkg] = action
            if action == "skip":
                empty.add(pkg)

    text = "\n".join(messages)
    # Count leaves. Retain a parent's own failure when every child passed.
    parents, failed_parents = set(), set()
    for (pkg, name), state in states.items():
        while "/" in name:
            name = name.rsplit("/", 1)[0]
            parents.add((pkg, name))
            if state == "fail":
                failed_parents.add((pkg, name))
    cases = {
        f"{pkg}::{name}": state
        for (pkg, name), state in states.items()
        if (pkg, name) not in parents
        or (state == "fail" and (pkg, name) not in failed_parents)
    }
    counts = Counter(cases.values())
    failures = [key for key, value in cases.items() if value == "fail"]
    bad_packages = sorted(pkg for pkg, state in packages.items() if state == "fail")
    diagnostics = [s.strip() for s in text.splitlines() if s.strip()]
    problem = _problem(text, code)
    if re.search(r"(?im)^panic: test timed out", text):
        status = "timeout"
    elif problem == "blocked" and (code or build or bad_packages or not states):
        status = "blocked"
    # Real assertion failures also print "file_test.go:line: message".
    # Prefer the test verdict over an unstructured compiler-like diagnostic.
    elif build or (
        problem == "build_error"
        and not failures
        and (code or bad_packages or not states)
    ):
        status = "build_error"
    elif failures or bad_packages or re.search(r"(?m)^FAIL(?:\s|$)|^--- FAIL:", text):
        status = "fail"
    elif (
        code
        or cached
        or re.search(r"\(cached\)", text)
        or "-json" not in args
        and "-json=true" not in args
    ):
        status = "unknown"
    elif not ran and (
        empty
        or re.search(
            r"no tests to run|no test files|matched no packages", text, re.IGNORECASE
        )
    ):
        status = "no_tests"
    elif malformed or not packages or seen - packages.keys() or ran - states.keys():
        status = "unknown"
    elif not counts["pass"] or all(pkg in empty for pkg, _ in ran):
        status = "no_tests"
    else:
        # A missing child of -run Parent/Child can leave a green parent.
        target = next((args[n + 1] for n, a in enumerate(args[:-1]) if a == "-run"), "")
        target = next((a[5:] for a in args if a.startswith("-run=")), target)
        names = [
            name
            for (pkg, name), s in states.items()
            if s == "pass" and pkg not in empty
        ]
        if target and re.fullmatch(r"[\w^$./-]+", target):
            parts = target.split("/")

            def matches(name):
                path = name.split("/")
                return len(path) >= len(parts) and all(
                    re.search(pattern, actual) for pattern, actual in zip(parts, path)
                )

            status = "pass" if any(map(matches, names)) else "no_tests"
        else:
            status = "pass"
    is_cached = bool(cached) or "(cached)" in text
    why = (
        "cached test output, rerun with -count=1" if is_cached else f"go test {status}"
    )
    if status in ("build_error", "blocked", "fail", "timeout", "unknown"):
        failures = failures or bad_packages
        failures += [s for s in diagnostics if re.search(r"\.go:\d+:", s)][:2]
        failures += diagnostics[-3:]
    return _result(
        status,
        why,
        counts["pass"],
        counts["fail"],
        counts["skip"],
        failures,
        cases=cases,
        packages=packages,
        cached=is_cached,
        empty_packages=sorted(empty),
    )


_FIELD = re.compile(
    r"""([,{])\s*(["']?)([A-Za-z_][\w.-]{0,79})\2\s*:\s*"""
    r"""(?:-?\d+(?:\.\d+)?|true|false|null|True|False|None|"[^"\\,]*"|'[^'\\,]*')(?=[,}])"""
)


def _added_field(old, new):
    """Removing one scalar member must recover the exact old output fragment."""
    if len(new) > 2048 or "..." in new or "\\" in new:
        return ""
    for match in _FIELD.finditer(new):
        before, after = new[: match.start()], new[match.end() :]
        if match[3] in old or any(before.count(q) % 2 for q in "\"'"):
            continue
        if match[1] == "{":
            before += "{"
            after = after.removeprefix(",").lstrip()
        if before + after == old:
            return match[3]
    return ""


def _snapshot_key(lines, count):
    """Require one complete equality diff for every reported pytest failure."""
    ids = [s.partition(" - ")[0] for s in lines if s.startswith("FAILED ")]
    if count != len(ids) or len(set(ids)) != count or any("::" not in s for s in ids):
        return ""
    blocks = []
    for line in lines:
        if line.startswith("ERROR "):
            return ""
        if not line.startswith("E "):
            continue
        detail = line[1:].lstrip()
        if not detail or re.fullmatch(
            r"Skipping \d+ identical leading characters.*|\? +\++", detail
        ):
            continue
        if re.fullmatch(r"(?:AssertionError: )?assert .+ == .+", detail):
            blocks.append([])
        elif blocks and detail.startswith(("- ", "+ ")):
            blocks[-1].append(detail)
        else:
            return ""
    if len(blocks) != count:
        return ""
    key = ""
    for block in blocks:
        if (
            len(block) != 2
            or not block[0].startswith("- ")
            or not block[1].startswith("+ ")
        ):
            return ""
        added = _added_field(block[0][2:], block[1][2:])
        if not added or (key and key != added):
            return ""
        key = added
    return key


def _pytest(args, text, code):
    # Match summaries, not numbers in assertion messages or progress bars.
    lines = text.splitlines()
    summary = next(
        (
            s
            for s in reversed(lines)
            if re.match(
                r"^[= ]*(?:\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|rerun)\b|no tests ran\b)",
                s,
            )
        ),
        "",
    )
    counts = Counter()
    for n, kind in re.findall(
        r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)\b", summary
    ):
        counts[kind] += int(n)
    passed = counts["passed"]
    skipped = counts["skipped"] + counts["xfailed"] + counts["xpassed"]
    errors = counts["error"] + counts["errors"]
    failures = [
        s.strip()
        for s in lines
        if re.match(r"^(?:FAILED |ERROR (?!at )|E\s+\w+Error:)", s)
    ]
    failed = counts["failed"] + errors
    problem = _problem(text, code)
    if problem and (code or not passed or errors or failures):
        status = problem
    elif (
        failed
        or failures
        or code == 1
        or re.search(r"(?m)^\S+::.*\s(?:FAILED|ERROR)(?:\s|$)", text)
    ):
        status = "fail"
        failed = max(failed, 1)
    elif (
        code == 5
        or "no tests ran" in text
        or any(x in args for x in ("--collect-only", "--co"))
    ):
        status = "no_tests"
    elif code:
        status = "blocked" if code == 4 else "unknown"
    elif passed:
        status = "pass"
    elif skipped or "deselected" in summary:
        status = "no_tests"
    else:
        status = "unknown"
    if not failures and status in ("blocked", "build_error", "fail"):
        failures = lines[-3:]
    if status == "fail":
        # Preserve the test IDs and the assertion delta, not only the summary
        # ("AssertionError: configuration changed" can hide the actual value).
        failures.sort(key=lambda s: not s.startswith("FAILED "))
        failures.extend(
            s.strip() for s in lines if re.match(r"^E\s+(?:assert |[+-]\s)", s)
        )
    result = _result(
        status,
        summary.strip("= ") or f"pytest {status}",
        passed,
        failed,
        skipped,
        failures,
    )
    # Diagnostic evidence only. Never alter test status or comparison semantics.
    if (
        status == "fail"
        and code == 1
        and not errors
        and failed == counts["failed"]
        and (key := _snapshot_key(lines, failed))
    ):
        result["snapshot_key"] = key
    return result


def _unittest(text, code):
    total = re.search(r"(?m)^Ran (\d+) tests? in [\d.]+s\s*$", text)
    end = re.search(r"(?m)^(OK|FAILED)(?: \(([^)]*)\))?\s*$", text)
    counts = dict(re.findall(r"([a-z ]+)=(\d+)", end[2] or "")) if end else {}
    counts = {k.strip(): int(v) for k, v in counts.items()}
    skipped = counts.get("skipped", 0) + counts.get("expected failures", 0)
    failed = sum(
        counts.get(k, 0) for k in ("failures", "errors", "unexpected successes")
    )
    failures = re.findall(r"(?m)^(?:ERROR|FAIL|UNEXPECTED SUCCESS): (.+)$", text)
    failed = max(failed, len(failures), int(bool(end and end[1] == "FAILED")))
    passed = max(0, int(total[1]) - failed - skipped) if total else 0
    if (code or failed or not total) and (problem := _problem(text, code)):
        status = problem
    elif failed:
        status = "fail"
    elif code or not total or not end:
        status = "unknown"
    else:
        status = "pass" if passed else "no_tests"
    if status in ("blocked", "build_error", "fail") and not failures:
        failures = text.splitlines()[-3:]
    if status == "fail":
        failures.extend(re.findall(r"(?m)^\w+Error: .*", text))
    return _result(status, f"unittest {status}", passed, failed, skipped, failures)


def _probe(args, stdout, stderr, code, source=""):
    text = stdout + "\n" + stderr
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if (
        code
        or "Traceback (most recent call last):" in stderr
        or re.search(r"(?m)^AssertionError(?:$|:)", text)
    ):
        status = _problem(text, code) or "fail"
        return _result(
            status, f"probe {status}", failed=int(status == "fail"), failures=lines[-3:]
        )
    # Do not read paths from the host. The controller may use the explicit
    # success marker for file probes whose contents are only in a sandbox.
    confirmed = _PROBE_OK in stdout.splitlines()
    if len(args) >= 2 and args[0] == "-c":
        source = args[1]
    if not confirmed and source:
        try:
            body = ast.parse(source).body
        except (ValueError, SyntaxError, RecursionError):
            body = []
        # A plain print after the assertion is common for short inline probes.
        while (
            body
            and isinstance(body[-1], ast.Expr)
            and isinstance(body[-1].value, ast.Call)
        ):
            fn = body[-1].value.func
            if not isinstance(fn, ast.Name) or fn.id != "print":
                break
            body.pop()
        confirmed = bool(body and isinstance(body[-1], ast.Assert))
    if confirmed:
        return _result("pass", "probe completed", passed=1)
    return _result("unknown", "no terminal assertion or HARNESS_PROBE_OK evidence")


def parse(
    argv: list[str],
    stdout: str,
    stderr: str,
    code: int,
    timed_out: bool = False,
    *,
    probe_source: str = "",
) -> dict:
    """Classify direct commands only. Unknown commands never earn a pass."""
    mode, args = _mode(argv)
    stdout, stderr = _ANSI.sub("", stdout), _ANSI.sub("", stderr)
    text = stdout + "\n" + stderr
    if timed_out or code == 124:
        result = _result(
            "timeout", "process timed out", failures=text.strip().splitlines()[-2:]
        )
    elif mode == "go":
        result = _go(args, stdout, stderr, code)
    elif mode == "ctest":
        result = _ctest(stdout, stderr, code)
    elif mode == "pytest":
        result = _pytest(args, text, code)
    elif mode == "unittest":
        result = _unittest(text, code)
    elif mode == "probe":
        result = _probe(args, stdout, stderr, code, probe_source)
    else:
        result = _result(_problem(text, code) or "unknown", "unrecognized test command")
    if mode == "ctest":
        result["observation_only"] = True
    result.update(
        runner=mode,
        exit=code,
        command_digest=hashlib.sha256(json.dumps(argv).encode()).hexdigest(),
    )
    result.setdefault("cached", False)
    return result


def pair(base: dict, candidate: dict) -> dict:
    """Compare a single unchanged command on two revisions, never score a task."""

    def verdict(status, reason):
        return {"status": status, "summary": reason}

    before, after = base.get("status"), candidate.get("status")
    if base.get("observation_only") or candidate.get("observation_only"):
        return verdict("inconclusive", "test binary freshness not established")
    for key in ("command_digest", "probe_digest", "environment_digest", "cwd"):
        if base.get(key) != candidate.get(key):
            return verdict("inconclusive", f"{key} differs between revisions")
    if base.get("cached") or candidate.get("cached"):
        return verdict("inconclusive", "cached result")
    if before not in ("pass", "fail") or after not in ("pass", "fail", "build_error"):
        return verdict("inconclusive", f"{before} -> {after}")
    if after == "build_error":
        return verdict("regression", "new build error")
    old = base.get("cases", {})
    new = candidate.get("cases", {})
    if before == "pass" and after == "fail":
        return verdict("regression", "previously passing command now fails")
    if any(new.get(k) == "fail" and v != "fail" for k, v in old.items()):
        return verdict("regression", "newly failing test")
    if any(v != "skip" and new.get(k) not in ("pass", "fail") for k, v in old.items()):
        return verdict("inconclusive", "a previously active test is missing or skipped")
    if before == "fail" and after == "fail":
        if candidate.get("failed", 0) > base.get("failed", 0):
            return verdict("regression", "more failed tests")
        return verdict("unchanged", "command still fails")
    if candidate.get("skipped", 0) > base.get("skipped", 0):
        return verdict("inconclusive", "more tests skipped than before")
    if candidate.get("passed", 0) < base.get("passed", 0) + base.get("failed", 0):
        return verdict("inconclusive", "fewer active tests than before")
    if before == "fail":
        if not base.get("failed", 0):
            return verdict("inconclusive", "no baseline test failure identified")
        return verdict("fixed", "previously failing check now passes")
    return verdict("unchanged", "passed on both revisions, regression evidence only")
