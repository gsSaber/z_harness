"""Bounded evidence for a stalled search or an inconclusive scratch caller.

All inputs are untrusted. This module never runs a command, opens a path or
decides whether a test passed. Cached evidence lasts one working-tree revision.
"""

import re
import shlex
from collections import OrderedDict

from .rerank import MAX_OUTPUT
from .sandbox import thin

TURN_LIMIT = 250
SOURCE_OUTPUT = 16_000
DIAGNOSTIC_OUTPUT = 12_000
# Keep both streams plus exit status, omission markers and test feedback.
MESSAGE_LIMIT = 2 * SOURCE_OUTPUT + 2_000
_READ = re.compile(r"(?:^|[;&|])\s*(?:sed\s+-n\b|awk\b|nl\b|cat\s+[^><]|head\b|tail\b)")
_SOURCE = re.compile(
    r"""(?:^|[\s'"])(?:/testbed/|\./)?([\w.+-][\w.+/-]{0,220}\.(?:cc|cpp|cxx|c|h|hh|hpp|hxx|inl|inc|tpp|ipp|cu|m|mm|rs|py|txt|lua))(?=$|[\s'";|&])""",
    re.IGNORECASE,
)
_DIAGNOSTIC = re.compile(
    r"^(/tmp/[-\w.+/]{1,200}):\d+(?::\d+)?: (?:fatal )?error: [^\n]{1,240}",
    re.MULTILINE,
)


_SEARCH = re.compile(r"(?:^|[;&|])\s*(?:git\s+)?(?:grep|rg)\b")
_BUILD_OR_TEST = re.compile(
    r"(?:^|[;&|])\s*(?:[\w./+-]*/)?"
    r"(?:cmake|ninja|make|gmake|gcc|cc|g\+\+|c\+\+|clang(?:\+\+)?|ctest|pytest)"
    r"(?:-\d+)?(?:\s|$)"
)
_BUILD_ERROR = re.compile(
    r"(?im)^(?:.*?:\d+(?::\d+)?: (?:fatal )?error:|CMake Error\b|"
    r"(?:clang(?:\+\+)?|gcc|g\+\+|ld|ninja): (?:fatal )?error:)"
)


def output_limit(command, stdout, stderr, *, test=False):
    """Choose the per-stream preview only. Parser inputs and timeouts are unchanged."""
    if test or _BUILD_OR_TEST.search(command):
        return DIAGNOSTIC_OUTPUT
    if _SEARCH.search(command):
        return MAX_OUTPUT
    if _READ.search(command) and _SOURCE.search(command):
        return SOURCE_OUTPUT
    if _BUILD_ERROR.search(stderr) or _BUILD_ERROR.search(stdout):
        return DIAGNOSTIC_OUTPUT
    return MAX_OUTPUT


class Evidence:
    def __init__(self):
        self.reads = OrderedDict()
        self.errors = OrderedDict()

    def observe(self, turn, command, code, text, *, before_edit):
        if before_edit:
            if code or not text.strip() or not _READ.search(command):
                return
            match = _SOURCE.search(command)
            if not match:
                return
            path = match[1]
            count, _ = self.reads.pop(path, (0, None))
            self.reads[path] = (
                count + 1,
                {
                    "path": path,
                    "turn": turn,
                    "command": thin(command, 240),
                    "excerpt": thin(text, 2400),
                },
            )
            if len(self.reads) > 24:
                self.reads.popitem(last=False)
            return

        # A failed compiler experiment is a lead, never a regression verdict.
        # Count at most one diagnostic per file and tool invocation.
        seen = set()
        for match in _DIAGNOSTIC.finditer(text):
            path = match[1]
            if path not in command or path in seen:
                continue
            seen.add(path)
            previous = self.errors.pop(path, None)
            count = previous["count"] + 1 if previous else 1
            self.errors[path] = {
                "turn": turn,
                "count": count,
                "diagnostic": match[0],
                "command": thin(command, 420),
            }
            if len(self.errors) > 6:
                self.errors.popitem(last=False)
        # Only retire the hint on a direct clean rerun. Merely reading the
        # failing file or masking a compiler exit with a pipe proves nothing.
        command = re.sub(r"^\s*cd[ \t]+/testbed/?[ \t]*&&[ \t]*", "", command)
        if self.errors and not code and not re.search(r"[\n;&|`$<>]", command):
            try:
                argv = shlex.split(command)
            except ValueError:
                return
            if argv and re.fullmatch(
                r"(?:[\w.-]+-)?(?:gcc|cc|g\+\+|c\+\+|clang(?:\+\+)?|nvcc|dxc|slangc)(?:-\d+)?",
                argv[0].rsplit("/", 1)[-1],
            ):
                for n, path in enumerate(argv[1:], 1):
                    if path not in seen and argv[n - 1] not in {
                        "-o",
                        "-Fo",
                        "-MF",
                        "-include",
                    }:
                        self.errors.pop(path, None)

    def excerpts(self):
        # Two frequent files plus the most recent one, bounded across folds.
        ranked = sorted(
            self.reads,
            key=lambda k: (self.reads[k][0], self.reads[k][1]["turn"]),
            reverse=True,
        )
        paths = dict.fromkeys(ranked[:2] + list(self.reads)[-1:])
        return [self.reads[k][1] for k in paths]

    def failed_callers(self):
        return [value for value in self.errors.values() if value["count"] >= 2][-2:]
