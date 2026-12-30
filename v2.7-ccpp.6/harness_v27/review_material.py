"""Bound review displays by file and hunk without changing the candidate bytes."""

from __future__ import annotations

import re

_TEST = re.compile(
    r"(?:^|/)(?:tests?|testdata|fixtures|__snapshots__|specs?|__tests__)/"
    r"|(?:^|/)test_[^/]+[.]\w+$|(?:_test|_tests|[.]test|[.]spec)[.]\w+$",
    re.IGNORECASE,
)
_GENERATED = re.compile(
    r"(?:^|/)(?:vendor|generated|third_party|node_modules|dist|external)/"
    r"|(?:[.]pb(?:[.]gw)?|[.]generated|[.]min|_generated)[.]\w+$|[.](?:lock|sum)$",
    re.IGNORECASE,
)
_DOC = re.compile(r"(?:^|/)(?:docs?|examples?)/|[.](?:md|rst|adoc)$", re.IGNORECASE)


def sections(diff):
    for block in re.split(r"(?m)(?=^diff --git )", diff):
        if not block.startswith("diff --git "):
            continue
        header, _, _ = block.partition("\n")
        paths = re.fullmatch(r"diff --git a/(.*?) b/(.*)", header)
        if paths:
            path = paths[2]
        else:
            # Keep unusual quoted paths visible, but do not interpret shell escapes.
            path = header[len("diff --git ") :]
        yield path, block


def is_artifact(path, block):
    return path in ("repro.py", "reproduce.py") or (
        bool(_TEST.search(path))
        and not block.partition("\n")[2].startswith("new file mode ")
    )


def priority(section):
    path, block = section
    if _GENERATED.search(path) or re.search(
        r"(?im)^.?.{0,30}code generated[^\n]{0,100}do not edit", block[:1400]
    ):
        return 3
    if _DOC.search(path):
        return 2
    if _TEST.search(path):
        return 1
    return 0


def ranked(diff):
    return sorted(sections(diff), key=priority)


def clip(text, limit):
    if len(text) <= limit:
        return text
    marker = "\n... [omitted] ...\n"
    if limit <= len(marker) + 2:
        return text[:limit]
    n = limit - len(marker)
    return text[: (n + 1) // 2] + marker + text[-(n // 2) :]


def distribute(parts, budget):
    """Lend unused space from short parts to longer parts without exceeding the cap."""
    if not parts:
        return ""
    caps = [0] * len(parts)
    for remaining, idx in zip(
        range(len(parts), 0, -1), sorted(range(len(parts)), key=lambda j: len(parts[j]))
    ):
        caps[idx] = min(len(parts[idx]), budget // remaining)
        budget -= caps[idx]
    return "".join(clip(part, cap) for part, cap in zip(parts, caps))


def display_diff(diff, limit):
    if len(diff) <= limit:
        return diff
    files = ranked(diff)
    if not files or limit < 512:
        return clip(diff, limit)
    index = clip("\n".join(p for p, _ in files), limit // 6)
    header = (
        f"[Partial diff, {len(files)} files. Omitted context is unknown.]\n{index}\n"
    )
    budget = limit - len(header)
    selected = files[: max(1, budget // 480)]
    chunks = []
    for _, block in selected:
        # Preserve multiple change sites in a large source file when possible.
        if len(block) > budget // len(selected):
            hunks = re.split(r"(?m)(?=^@@ )", block)
            if 2 < len(hunks) <= 12:
                block = distribute(hunks, max(1, budget // len(selected)))
        chunks.append(block)
    return header + distribute(chunks, budget)


def affected_tests(diff):
    return {p: b for p, b in sections(diff) if is_artifact(p, b)}


CTEST_GUIDE = (
    "CTest does not rebuild. A successful application or library build can leave a "
    "statically linked test executable stale. Inspect the selected command with "
    "ctest -N -V in the same build directory, check its build target, rebuild or "
    "relink that target if needed, and rerun the original selector. For nearby "
    "inputs that worked before the fix, compare observable output with an existing "
    "fixture or the unmodified baseline. Never derive a test expectation solely "
    "from the new implementation."
)
