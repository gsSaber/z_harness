"""Derive two competing readings and one distinguishing probe on the clean checkout."""

import ast
import json
import re
from dataclasses import dataclass

from .navigation import navigate

# Only spend the existing review on ambiguous public behavior. Other changes
# remain eligible for the original post-edit review.
_RISK = re.compile(
    r"\b(?:defaults?|strateg(?:y|ies)|configurable|configuration|optional|"
    r"fallback|backwards? compatible|interface|expose|unspecified|"
    r"false positive|when omitted|unrecognized arguments?|alternative plans?|"
    r"(?:new|additional|selectable) (?:modes?|polic(?:y|ies)|formats?|options?)|either\b[^\n]{1,100}\bor)\b|(?<!\w)--[a-zA-Z]",
    re.IGNORECASE,
)
_TOKEN = re.compile(
    r"(?<![\w-])--[a-zA-Z][\w-]+|\b[a-zA-Z][\w]*(?:[_-][a-zA-Z][\w]*)+\b"
)
_NUMBER = re.compile(r"(?<![\d.])-?(?:\d+(?:\.\d+)*|\.\d+)(?:[eE][+-]?\d+)?")
_NOISE = re.compile(
    r"(?:^|/)(?:changelog|changes|whatsnew|completions?|vendor|node_modules|\.github|docker)(?:[./_-]|$)|\.ipynb$",
    re.IGNORECASE,
)


def needs_contract(issue):
    # Reproduction logs often contain unrelated flags and defaults.
    prose = _prose(issue)
    return bool(_RISK.search(prose) or _LABEL.search(prose))


def _prose(issue):
    return re.sub(r"```.*?```|https?://\S+", "", issue, flags=re.DOTALL)


def terms(issue):
    """Prefer existing CLI spellings, code identifiers and quoted phrases."""
    clean = _prose(issue)
    named = _TOKEN.findall(clean)
    flags = [s for s in named if s.startswith("--")]
    quoted = re.findall(r'"([a-zA-Z][\w -]{3,56})"', clean)
    symbols = re.findall(r"\b\w+\.([A-Z]\w+)", clean)
    camel = re.findall(r"\b[A-Z][a-z]+[A-Z]\w*\b", clean)
    code = re.findall(r"`([a-zA-Z][\w.]{3,60})`", clean)
    calls = re.findall(r"\b([a-zA-Z_]\w{3,})\(", issue)
    identifiers = re.findall(r"\b[A-Z]{2,}\d+\b", clean)
    # If only the new option is in the issue, also look for existing uses
    # of its name in configuration or code.
    names = [f[2:].replace("-", "_") for f in flags]
    phrases = [q.replace(" ", "_") for q in quoted if " " in q]
    ranked = flags + identifiers + phrases + symbols + camel
    if _LABEL.search(clean):
        ranked += re.findall(r"\b[a-zA-Z]\w*\.[a-zA-Z]\w*\b", clean)
    ranked += [s for s in named if "_" in s] + names + named + code + calls + quoted
    return list(dict.fromkeys(ranked))[:4]


_DOC = re.compile(
    r"(?:^|/)(?:docs?|manual|readme)(?:[./_-]|$)|\.(?:mdx?|rst|adoc)$", re.IGNORECASE
)
_TEMPLATE = re.compile(r"[-._=](?:<[\w.-]+>|\{[\w.-]+\}|\[[\w.-]+\])")
_REGISTER = re.compile(
    r"""(?:^\s*["']--[\w-]+["'],?\s*$|add_argument|add_option|\.option\(|\.Flags\(|\bflag\.\w+\(|\.String(?:Var)?P?\()"""
)
_TEST = re.compile(r"(?:^|/)tests?/|(?:^|/)test_[^/]+$|_test\.\w+$")


# Only infer a possible new spelling from three independent facts: a
# requested label, a documented family, and a registered member in the issue.
_LABEL = re.compile(
    r"""\b(?:add|introduce|provide|support|enable|offer|expose|want|need|would like)\b"""
    r"""[^\n.!?]{0,96}?["'`]([A-Za-z][\w -]{0,48})["'`]"""
    r"""(?:\s+[\w-]+){0,2}\s+(?:mode|strategy|format|policy|option|backend|provider|choice|variant)\b""",
    re.IGNORECASE,
)
_FAMILY = re.compile(
    r"(?<![\w-])(--[a-zA-Z][\w-]*-|[a-zA-Z]\w*[._])(?:<[\w-]+>|\{[\w-]+\}|\[[\w-]+\])"
)


@dataclass(frozen=True)
class PublicChoice:
    name: str
    example: str
    template: str
    rows: tuple[str, ...]

    def question(self):
        return (
            f"Check a possible public choice: {self.template} ({self.rows[0].split(':', 2)[0]}) "
            f"and {self.example} ({self.rows[1].split(':', 2)[0]}) suggest {self.name}. "
            "This spelling is a hypothesis. Hold the data fixed and change only the selector. "
            "Check registration, dispatch and the resulting user-visible value. "
            "If unsupported, cite the conflicting evidence instead of adding an alias."
        )

    def in_patch(self, diff):
        """A literal registration is a lead, never proof of correct behavior."""
        path = ""
        for line in diff.splitlines():
            if line.startswith("diff --git "):
                path = line.partition(" b/")[2]
            elif path and line.startswith("+") and not line.startswith("+++"):
                code = line[1:].strip()
                if _registration(path, code) in {
                    self.name,
                    self.name.removeprefix("--"),
                }:
                    return True
        return False

    def in_probe(self, program):
        """Conservative hint only: distinct calls used by a top-level assertion."""
        try:
            tree = ast.parse(program)
        except (SyntaxError, ValueError, RecursionError):
            return False
        values, invoked = {}, set()
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        values[target.id] = statement.value
            if not isinstance(statement, ast.Assert):
                continue
            names = {n.id for n in ast.walk(statement.test) if isinstance(n, ast.Name)}
            expressions = [statement.test, *(values[k] for k in names if k in values)]
            for expr in expressions:
                for call in ast.walk(expr):
                    if not isinstance(call, ast.Call):
                        continue
                    args = {
                        n.value
                        for arg in call.args
                        for n in ast.walk(arg)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)
                    }
                    selectors = args & {self.name, self.example}
                    if len(selectors) == 1 and args.isdisjoint({"--help", "-h"}):
                        invoked.update(selectors)
        return {self.name, self.example} <= invoked


def _registration(path, code):
    """Read a literal public name, excluding comments and help parameters."""
    code = code.strip()
    if _DOC.search(path) or _TEST.search(path) or code.startswith(("#", "//", "*")):
        return None
    # An option declaration split over several lines.
    literal = re.fullmatch(r"""["'](--[\w-]+)["'],?""", code)
    if literal:
        return literal[1]
    match = re.search(
        r"""(?:\b(?:add_argument|add_option|register|Register|Bind)|\.option|\bflag\.\w+|\.(?:String|Bool|Int)(?:Var)?P?)\s*\(\s*"""
        r"""(?:&[\w.]+\s*,\s*)?(?:["']-\w["']\s*,\s*)?["']([\w.-]+)["']""",
        code,
    )
    return match[1] if match else None


def public_choice(issue, lines):
    """Resolve at most one well supported family. Never invent a list of aliases."""
    prose = _prose(issue)
    labels = {
        m[1].strip()
        for m in _LABEL.finditer(prose)
        if not re.search(
            r"\b(?:not|never|don't)\s+$", prose[: m.start()], re.IGNORECASE
        )
    }
    if len(labels) != 1:
        return None
    (label,) = labels
    choices = {}
    for doc in lines:
        path, _, code = doc.split(":", 2)
        if not _DOC.search(path):
            continue
        for pattern in _FAMILY.finditer(code):
            prefix = pattern[1]
            sep = "_" if prefix.endswith("_") else "-"
            member = sep.join(re.split(r"[\s_-]+", label.casefold()))
            name = prefix + (member.upper() if prefix.isupper() else member)
            # Go flag declarations commonly omit leading dashes.
            registered = {}
            for line in lines:
                source, _, body = line.split(":", 2)
                raw = _registration(source, body)
                if not raw:
                    continue
                key = "--" + raw.removeprefix("--") if prefix.startswith("--") else raw
                if key.startswith(prefix) and len(key) > len(prefix):
                    registered.setdefault(key, line)
            if name in registered:
                continue
            for key, registration in registered.items():
                if not _mentions(prose, key):
                    continue
                sibling = next(
                    (
                        r
                        for k, r in registered.items()
                        if k != key and r != registration
                    ),
                    None,
                )
                caller = next(
                    (
                        r
                        for r in lines
                        if _TEST.search(r.split(":", 1)[0])
                        and _mentions(r.split(":", 2)[2], key)
                    ),
                    None,
                )
                rows = tuple(
                    dict.fromkeys(r for r in (doc, registration, sibling, caller) if r)
                )
                choices.setdefault(name, PublicChoice(name, key, pattern[0], rows))
    return next(iter(choices.values())) if len(choices) == 1 else None


def _mentions(text, name):
    return bool(re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text))


def _priority(line):
    path, _, code = line.split(":", 2)
    if _DOC.search(path) and _TEMPLATE.search(code):
        return 0
    if _REGISTER.search(code):
        return 1
    if _TEST.search(path):
        return 2
    return 4 if _DOC.search(path) else 3


def _diverse(lines):
    """Show at least one of each available kind before repeated examples."""
    counts = {}

    def rank(line):
        kind = _priority(line)
        counts[kind] = counts.get(kind, 0) + 1
        return counts[kind], kind

    return sorted(lines, key=rank)


def original_lines(run, issue):
    """Spend at most four searches on exact names, their family and usage."""
    pending = [(term, ".") for term in terms(issue)]
    used, lines, seen = set(), [], set()
    while pending and len(used) < 4:
        term, scope = pending.pop(0)
        # Long options are often registered without the leading dashes.
        flag = term.startswith("--")
        query = term[2:] if flag and len(term) >= 6 else term
        if (query, scope) in used:
            continue
        used.add((query, scope))
        output = navigate(run, query, path=scope, mode="evidence")
        hits = {}
        for row in output.splitlines():
            line = row[:320]
            path, _, rest = line.partition(":")
            number, _, code = rest.partition(":")
            if not number.isdigit() or query not in code or _NOISE.search(path):
                continue
            snippet = code.strip()
            if re.search(r"://[^/\s]+:[^/\s]+@", code) or snippet in seen:
                continue
            hits.setdefault(snippet, line)
        picked = _diverse(hits.values())[:6]
        lines.extend(picked)
        seen.update(line.split(":", 2)[2].strip() for line in picked)

        # An exact flag can match callers without revealing how the family
        # is named. Look for siblings even after such a hit. A missed symbol
        # can also be documented under a common namespace.
        if scope != ".":
            continue
        prefix = re.match(r"[a-zA-Z0-9]{3,}[-_.]", query)
        if prefix and prefix[0] != query and (flag or "." in query or not hits):
            # Preserve another precise symbol before spending both remaining
            # searches on a weak inferred name.
            pending.insert(0 if flag else 1, (prefix[0], "."))
        elif query.endswith(("-", "_", ".")) and not any(
            _priority(x) == 0 for x in picked
        ):
            pending.insert(0, (query[:-1], "docs"))
        elif flag and not any(_DOC.search(x.partition(":")[0]) for x in picked):
            pending.append((query, "docs"))
    ranked = _diverse(lines)
    choice = public_choice(issue, ranked)
    if choice:
        return list(dict.fromkeys((*choice.rows, *ranked)))
    return ranked


def _numbers_grounded(choice, issue):
    """Allow one incidental prediction value in the same cited diagnostic."""
    quotes = choice["evidence"]
    cited = set(_NUMBER.findall(" ".join(quotes)))
    if set(_NUMBER.findall(choice["reading"])) - cited:
        return False
    prediction = choice["prediction"]
    missing = set(_NUMBER.findall(prediction)) - cited
    if not missing:
        return True
    if len(missing) != 1:
        return False
    # Only an already cited, fenced log can supply extra context. Never
    # supplement defaults from prose or unrelated numbers elsewhere.
    logs = [
        block
        for block in re.findall(
            r"(?ms)^ *[`]{3}(?:log|text|console)?[ \t]*\r?\n(.*?)^ *[`]{3}", issue
        )
        if any(q in block for q in quotes)
    ]
    if not logs or re.search(r"\bdefault\b", prediction, re.IGNORECASE):
        return False
    for match in _NUMBER.finditer(prediction):
        if match[0] in missing:
            left = re.search(r"\b[A-Za-z]+ [A-Za-z]+ $", prediction[: match.start()])
            right = re.match(r" [A-Za-z]+", prediction[match.end() :])
            if not left or not right:
                return False
            phrase = left[0] + match[0] + right[0]
            if not any(
                re.search(r"\b" + re.escape(phrase) + r"\b", block) for block in logs
            ):
                return False
    return True


def contrast(answer, issue, lines, *, diagnostics=None):
    """A proposal must predict different results for one shared experiment."""

    def reject(reason, branch=None):
        # Do not copy untrusted rejected text into the event stream.
        if diagnostics is not None:
            diagnostics["reason"] = reason
            if branch is not None:
                diagnostics["branch"] = branch
        return ""

    if answer == "NO_FINDINGS":
        return answer
    try:
        data = json.loads(answer)
    except (ValueError, TypeError, RecursionError):
        return reject("invalid_json" if answer else "empty_or_markup")

    def text(value):
        return isinstance(value, str) and 0 < len(value.strip()) <= 480

    def same(a, b):
        return normalize(a) == normalize(b)

    def normalize(value):
        return " ".join(value.casefold().split()).rstrip(" .!?。？！")

    if not isinstance(data, dict) or set(data) != {
        "input",
        "contrast",
        "observable",
        "alternatives",
    }:
        return reject("schema")
    if not all(text(data[k]) for k in ("input", "contrast", "observable")):
        return reject("schema")
    if same(data["input"], data["contrast"]):
        return reject("same_input")
    choices = data["alternatives"]
    if not isinstance(choices, list) or len(choices) != 2:
        return reject("alternative_count")
    sources = [issue, *(s.split(":", 2)[-1] for s in lines)]
    for branch, choice in enumerate(choices, 1):
        if not isinstance(choice, dict) or set(choice) != {
            "reading",
            "prediction",
            "evidence",
        }:
            return reject("schema", branch)
        if not text(choice["reading"]) or not text(choice["prediction"]):
            return reject("schema", branch)
        quotes = choice["evidence"]
        if not isinstance(quotes, list) or not 1 <= len(quotes) <= 2:
            return reject("evidence_count", branch)
        refs = []
        for q in quotes:
            if not text(q) or len(q.strip()) < 8:
                return reject("invalid_quote", branch)
            source = next((i for i, s in enumerate(sources) if q in s), None)
            if source is None:
                return reject("unmatched_quote", branch)
            refs.append(source)
        if diagnostics is not None:
            # First verbatim match. Zero denotes the issue, 1..N source rows.
            diagnostics.setdefault("sources", []).append(refs)
        if not _numbers_grounded(choice, issue):
            return reject("unsupported_number", branch)
    for key in ("reading", "prediction"):
        if same(choices[0][key], choices[1][key]):
            return reject("same_" + key)
    citations = [{normalize(q) for q in c["evidence"]} for c in choices]
    if citations[0] == citations[1]:
        return reject("same_evidence")
    binding = public_choice(issue, lines)
    if binding and not (
        _mentions(data["input"], binding.example)
        and not _mentions(data["input"], binding.name)
        and _mentions(data["contrast"], binding.name)
        and not _mentions(data["contrast"], binding.example)
        and any(binding.template in q for c in choices for q in c["evidence"])
    ):
        return reject("selector_mismatch")
    return json.dumps(data, ensure_ascii=False)
