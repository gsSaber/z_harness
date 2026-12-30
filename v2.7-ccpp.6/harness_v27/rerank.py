"""Promote relevant lines from a successful code search, never execute model text."""

from __future__ import annotations

import json
import re
import shlex
from collections import defaultdict

from .ledger import UNIT, Stop, digest, encode
from .protocol import RERANKER
from .sandbox import thin

MAX_OUTPUT = 10_000  # Ordinary Bash output and search hits, in characters.
MAX_HITS = 80
MAX_PICKS = 6
_HIT = re.compile(r"([^:\s\x00-\x1f]{1,240}):[1-9][0-9]{0,8}:.*")


def _search(command):
    """Only direct grep/rg searches. A final head is common in constrained shells."""
    if len(command) > 1024 or any(c in command for c in "\n\r\0$`"):
        return False
    cmd = re.sub(r"^cd[ \t]+/testbed/?[ \t]*&&[ \t]*", "", command.strip(), count=1)
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        args = list(lexer)
    except ValueError:
        return False
    if args[:2] == ["git", "grep"]:
        args = args[1:]
    if not args or args[0] not in {"grep", "rg"}:
        return False
    if "|" in args:
        k = args.index("|")
        if not re.fullmatch(r"head(?: (?:-n ?|-)[0-9]+)?", " ".join(args[k + 1 :])):
            return False
        args = args[:k]
    return not any(re.fullmatch(r"[();<>|&]+", a) or a.startswith("#") for a in args)


def candidates(command, stdout):
    """Return source line indices. Balance repeated hits across distinct files."""
    if len(stdout) > 1_000_000 or not _search(command):
        return []
    lines = stdout.splitlines()
    if not 24 <= len(lines) <= 4096:
        return []
    grouped = defaultdict(list)
    for i, line in enumerate(lines):
        m = _HIT.fullmatch(line)
        if not m:
            return []  # mixed output, tests, context groups, color escapes, etc.
        path = m[1].removeprefix("/testbed/").removeprefix("./")
        if path.startswith("/") or set(path.split("/")) & {"..", ".git"}:
            return []
        if len(line) <= 600:
            grouped[path].append(i)
    if len(grouped) < 3:
        return []
    # Draw one hit per file before adding a second. Keep the full original
    # lines on the host so model answers can never change their contents.
    pool = sorted((n, i) for group in grouped.values() for n, i in enumerate(group))
    if len(pool) < 24:
        return []
    if len(grouped) > MAX_HITS:
        first = [g[0] for g in grouped.values()]
        return [first[n * (len(first) - 1) // (MAX_HITS - 1)] for n in range(MAX_HITS)]
    return sorted(i for _, i in pool[:MAX_HITS])


def selection(message, finish, n):
    """Treat malformed, repeated, out-of-range and non-integral IDs as no verdict."""
    if finish != "stop" or message.get("tool_calls"):
        return []
    try:
        result = json.loads(message.get("content") or "")
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(result, dict) or set(result) != {"order"}:
        return []
    ids = result["order"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= MAX_PICKS
        or not all(type(i) is int and 1 <= i <= n for i in ids)
        or len(set(ids)) != len(ids)
    ):
        return []
    return ids


def render(stdout, indices):
    """Promote exact lines; unselected hits stay in their original relative order."""
    if not indices:
        return thin(stdout, MAX_OUTPUT)
    lines = stdout.splitlines(keepends=True)
    chosen = set(indices)
    prefix = f"[{len(indices)} prioritized search hits, followed by the remaining matches in original order]\n"
    first = "".join(lines[i].rstrip("\r\n") + "\n" for i in indices)
    rest = "".join(line for i, line in enumerate(lines) if i not in chosen)
    # Preserve every previously visible line on searches that already fit.
    if len(stdout) <= MAX_OUTPUT:
        return prefix + first + rest
    return prefix + first + thin(rest, MAX_OUTPUT - len(prefix) - len(first))


def prepare(command, stdout, issue):
    """Build the same bounded pool in live runs and offline coverage checks."""
    indices = candidates(command, stdout)
    if not indices:
        return [], {}
    lines = stdout.splitlines()
    hits = [lines[i][:260] for i in indices]
    payload = dict(issue=issue[:2000], command=command, hits=hits)
    # Thin evenly instead of dropping a long tail of files for non-ASCII hits.
    while len(encode(payload)) > 20500:
        if len(indices) <= 24:
            return [], {}
        size = max(24, len(indices) * 3 // 4)
        indices = [indices[j * (len(indices) - 1) // (size - 1)] for j in range(size)]
        payload["hits"] = [lines[i][:260] for i in indices]
    return indices, payload


class SearchRanker:
    def __init__(self, enabled):
        self.pending = enabled

    def show(
        self, command, stdout, issue, revision, ledger, model, *, limit=MAX_OUTPUT
    ):
        # Before the first rankable search, non-search reads take this path too.
        fallback = thin(stdout, limit)
        if not self.pending or ledger.left < 300 or ledger.available < 108_000_000:
            return fallback
        indices, payload = prepare(command, stdout, issue)
        if not indices:
            return fallback
        lines = stdout.splitlines()
        self.pending = False
        ledger.event(
            "rerank_start",
            revision=revision,
            command_sha256=digest(command),
            line_count=len(lines),
            source_lines=[i + 1 for i in indices],
        )
        ids = []
        reason = "unavailable"
        try:
            msg, finish = model.call(
                "rerank",
                [
                    {"role": "system", "content": RERANKER},
                    {"role": "user", "content": encode(payload).decode()},
                ],
                [],
                desired=512,
                keep=UNIT,
            )
            ids = selection(msg, finish, len(indices))
            reason = "ranked" if ids else "no_selection"
        except Stop as exc:
            if str(exc) in {"model_mismatch", "usage_bound_error", "time"}:
                raise
            reason = str(exc)
        finally:
            ledger.event("rerank_end", revision=revision, reason=reason, selected=ids)
        return render(stdout, [indices[i - 1] for i in ids]) if ids else fallback
