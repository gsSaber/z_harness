"""Single writer, one optional read-only critic, no evaluator imports."""

import json
import re
import subprocess
import time
from collections import Counter

from .checks import Checks
from .commands import REPRO, repro_command, test_argv
from .contract import contrast, needs_contract, original_lines, public_choice
from .ledger import UNIT, Stop, atomic, digest, encode
from .navigation import navigate
from .progress import MESSAGE_LIMIT, SOURCE_OUTPUT, TURN_LIMIT, Evidence, output_limit
from .protocol import (
    CONTRACT_NOTE,
    CONTRACT_REVIEWER,
    INSTANCE,
    REVIEWER,
    SOURCE_NOTE,
    SYSTEM,
    tools,
)
from .rerank import SearchRanker
from .review_material import CTEST_GUIDE, affected_tests, display_diff, ranked
from .sandbox import thin
from .swe_tools import SweTools


def edit_signal(turn, elapsed, timeouts):
    """Soft intervention only. Never require an arbitrary edit to keep working."""
    if timeouts >= 2:
        return "repeated timeouts"
    if elapsed >= 120:
        return "elapsed time"
    if turn >= 28:
        return "long exploration"
    return ""


def should_focus(turn, first_hint, timeouts):
    """Allow one more investigation window after the initial edit hint."""
    return bool(first_hint and turn - first_hint >= (8 if timeouts >= 2 else 12))


def issues(patch, records):
    """Request an independent check only for concrete residual risks."""
    signals = []
    plus = "\n".join(
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )
    if re.search(
        r"""(?:["']--[a-zA-Z]|\b(?:json|yaml|toml):"|\b(?:flag|os|env)\.(?:String|Int|Bool|Getenv|LookupEnv)\(|^\s*[a-zA-Z]\w*\s*:\s*\w+\s*=)""",
        plus,
        re.MULTILINE,
    ):
        signals.append("external option, tag or field spelling")
    if any(
        x["status"] in ("fail", "build_error") and x["comparison"] != "preexisting"
        for x in records
    ):
        signals.append("unresolved validation failure")
    if re.search(
        r"^\s*(?:func (?:\(.+?\) )?[A-Z]|type [A-Z]|(?:class|def) [a-zA-Z])",
        plus,
        re.MULTILINE,
    ) and not any(x["comparison"] == "fixed" for x in records):
        signals.append("new public signature without a discriminating test")
    return signals


def submission_artifacts(diff):
    """SWE-style cleanup advice. Never delete files on the model's behalf."""
    return list(affected_tests(diff))


def command_of(call):
    f = call["function"]
    if f["name"] != "bash":
        raise ValueError("Only bash(command) is available")
    args = json.loads(f["arguments"])
    if not isinstance(args, dict) or set(args) != {"command"}:
        raise ValueError("Supply exactly one argument: command")
    cmd = args["command"]
    if not isinstance(cmd, str) or not cmd.strip() or "\0" in cmd:
        raise ValueError("Supply a nonempty command string")
    return cmd


def evidence(text, maxlen=9000):
    return thin(str(text), maxlen)


def consumers(run, diff, files):
    """Fetch unedited uses before asking the critic to judge a diff."""
    # Look for public spellings first. New code may call an old option by a
    # different name; declarations alone do not establish caller compatibility.
    symbols = re.findall(r"""^[+-].*?["'](--[a-zA-Z][\w-]*)["']""", diff, re.MULTILINE)
    for line in diff.splitlines():
        if line.startswith("@@ "):
            line = line.rsplit("@@", 1)[-1]
        elif line[:1] in ("+", "-") and not line.startswith(("+++", "---")):
            line = line[1:]
        else:
            continue
        for m in re.finditer(
            r"\b(?:class|def|type|func(?:\s+\([^)]*\))?)\s+([a-zA-Z_]\w{2,})", line
        ):
            symbols.append(m[1])
    for line in diff.splitlines():
        if line.startswith(("+", "-")):
            symbols.extend(
                re.findall(r"(?:^[-+]\s*|\.)([A-Za-z_]\w{4,})\s*(?::|=|\()", line)
            )
    uses = []
    for term in list(dict.fromkeys(symbols))[:3]:
        matches = navigate(run, term)
        for row in matches.splitlines():
            parts = row.split(":", 2)
            if (
                len(parts) != 3
                or not parts[1].isdigit()
                or parts[0].removeprefix("./") in files
            ):
                continue
            uses.append(row[:260])
            if len(uses) >= 10:
                return uses
    return uses


def verdict_text(content):
    """Do not interpret serialized tool requests or partial answers as reviews."""
    if (
        not isinstance(content, str)
        or not content.strip()
        or re.search(
            r"DSML|<[/]?(?:tool_call|function_call|invoke)\b", content, re.IGNORECASE
        )
    ):
        return ""
    return evidence(content.strip(), 4800)


def review_verdict(msg, finish):
    if finish != "stop" or msg.get("tool_calls"):
        return ""
    answer = verdict_text(msg.get("content"))
    if answer == "NO_FINDINGS":
        return answer
    try:
        data = json.loads(answer)
    except (ValueError, RecursionError):
        return ""
    keys = ("location", "input", "expected", "actual", "evidence")
    if not isinstance(data, dict) or not all(
        isinstance(data.get(k), str) and data[k].strip() for k in keys
    ):
        return ""
    return json.dumps({k: data[k] for k in keys}, ensure_ascii=False)


def tool_msg(call, result):
    return {"role": "tool", "tool_call_id": call["id"], "content": result}


class Solver:
    def __init__(self, issue, box, ledger, model, *, review="risk", rerank="auto"):
        if review not in ("risk", "off"):
            raise ValueError("review must be risk or off")
        if rerank not in ("auto", "off"):
            raise ValueError("rerank must be auto or off")
        self.search = SearchRanker(rerank == "auto")
        self.review_policy = review
        self.l = ledger
        self.model = model
        self.work = box
        self.work.ledger = ledger
        self.issue = issue
        self.checks = Checks(box, ledger)
        self.tools = tools()
        self.swe = SweTools(box)
        self.review_tests = None
        self.history = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": INSTANCE.replace("{issue}", issue)},
        ]
        self.patch = b""
        self.turn = 0
        self.reviewed = False
        self.review_text = ""
        self.contract = ""
        self.choice = None
        self.choice_check = None
        self.prodded = set()
        self.failures = Counter()
        self.last_note = ""
        self.timeouts = 0
        self.focus_turn = 0
        self.focus = ""
        self.changed_at = 0
        self.revision_timeouts = 0
        self.evidence = Evidence()

    def refresh(self):
        p = self.work.diff()
        if p == self.patch:
            return
        p.decode()  # submissions are text diffs
        self.patch = p
        self.evidence = Evidence()
        self.choice_check = None
        self.changed_at = self.turn
        self.revision_timeouts = 0
        self.focus = ""
        self.focus_turn = 0
        self.search.pending = False
        key = digest(p)
        atomic(self.l.folder / "checkpoints" / (key + ".diff"), p)
        self.l.event("revision", turn=self.turn, sha256=key, bytes=len(p))

    def compact(self, *, force=False):
        # Cut only at a complete model boundary. Keep the issue verbatim and
        # retain unresolved evidence outside the conversation.
        h = self.history
        used = len(encode(h))
        if not force and used < 285000 and used < self.l.available // 460:
            return
        if len(h) < 9:
            return
        group_starts = [j for j, x in enumerate(h) if x["role"] == "assistant"]
        if len(group_starts) < 4:
            return
        cut = group_starts[-3]
        earlier = []
        for entry in h[2:cut]:
            for call in entry.get("tool_calls") or []:
                f = call["function"]
                earlier.append(f["name"] + ": " + thin(f["arguments"], 145))
            if entry["role"] == "tool" and (
                "[test " in entry["content"]
                or not entry["content"].startswith("Exit 0")
            ):
                earlier.append(thin(entry["content"], 450))
        summary = {
            "recent_activity": earlier[-32:],
            "patch": display_diff(self.patch.decode(), 17000),
            "checks": self.checks.records[-8:],
            "next_action": self.next_action(),
            "review": "" if self.contract else self.review_text,
            "risks": self.last_note,
        }
        if not self.changed_at:
            summary["source_reads_untrusted"] = self.evidence.excerpts()
        if callers := self.evidence.failed_callers():
            summary["inconclusive_scratch_callers_untrusted"] = callers
        prev_size = len(encode(h))
        condensed = (
            h[:2]
            + [
                {
                    "role": "user",
                    "content": "Earlier observations folded. Continue the same task. "
                    "Keep the original acceptance case.\n"
                    + json.dumps(summary, ensure_ascii=False),
                }
            ]
            + h[cut:]
        )
        if len(encode(condensed)) < prev_size:
            self.history = condensed
            self.l.event("compaction", before=prev_size, after=len(encode(condensed)))

    def choice_gap(self):
        """Compare original interface evidence with this exact revision."""
        choice = self.choice
        if not choice or not self.patch:
            return ""
        if not choice.in_patch(self.patch.decode()):
            self.choice_check = "registration_not_seen"
            return (
                f"No added production registration for {choice.name} is visible. "
                "A change behind the existing entry may leave the new behavior unreachable. "
                "If dispatch is dynamic, verify that path. " + choice.question()
            )
        for row in self.checks.latest(digest(self.patch)):
            if row["runner"] != "probe" or row["comparison"] != "fixed":
                continue
            argv, _, source, *_ = self.checks.plans[row["check"]]
            if not source and "-c" in argv:
                source = argv[argv.index("-c") + 1]
            if choice.in_probe(source):
                self.choice_check = "paired_probe_fixed"
                return ""
        self.choice_check = "paired_probe_not_seen"
        return (
            f"The diff mentions {choice.name}, but no recorded before/after probe "
            f"compares it with {choice.example} on this revision. "
            "Assert the downstream result, not only parsing or help. "
            "Use the real entry point or show equivalent test evidence."
        )

    def next_action(self):
        if self.focus == "edit" and "halfway" in self.prodded:
            return (
                f"No change after {self.turn} of {TURN_LIMIT} turns. "
                "Use the source evidence to make one small, reversible production edit now. "
                "For example, check that the original block occurs exactly once before "
                "replacing it. Then rebuild the affected target and test the actual symptom. "
                "If a specific fact blocks a safe edit, check just that fact first. "
                "Do not make placeholder changes or repeat broad searches."
            )
        if self.focus == "edit":
            return (
                "Exploration has stalled. Use the next tool call for a minimal production edit. "
                "Use str_replace_editor or check the match and write in one Bash script. If unsafe, "
                "identify the one missing fact with a narrow lookup. Read the relevant "
                "function in one bounded range. Direct tests retain their normal limits."
            )
        if self.focus == "verify":
            return (
                "Setup is repeatedly timing out. Keep the current changes. Run one narrow "
                "check of the real code without heavy setup, or inspect the final diff and "
                "report what is unverified. Ordinary output is now limited."
            )
        if not self.patch:
            if self.focus_turn:
                return (
                    "No source change yet. Stop broad searches and environment retries. "
                    "Make the smallest supported production edit next. If a fact is "
                    "still missing, inspect that one call site, then edit. Validate narrowly afterwards."
                )
            return ""
        if self.choice:
            return self.choice_gap()
        if self.checks.discriminates(digest(self.patch)):
            return ""
        original = self.checks.original_command()
        action = (
            f"Rerun the original failing check unchanged in a separate call: {original}\n"
            if original
            else "Run a focused check in its own bash call. Test the caller's output, not a new symbol. "
        )
        if self.contract:
            return (
                action
                + "Run the control and contrast. For settings, compare omitted and explicit values in the actual output, including field order."
            )
        return action + "Check the actual public result and a boundary case."

    def guide(self):
        """Steer once per complete batch, never between independent shell calls."""
        if self.patch:
            if "edited" in self.prodded:
                return ""
            self.prodded.add("edited")
            reason = "first edit"
        elif self.choice and not self.contract and "choice" not in self.prodded:
            # A malformed or one-sided model response must not bury a
            # corroborated public entry point. This is a hint, never a command.
            self.prodded.add("choice")
            return "\n[Check against the original checkout] " + self.choice.question()
        else:
            reason = edit_signal(
                self.turn, time.monotonic() - self.l.start, self.timeouts
            )
            # Use an existing observation before the first edit. No extra
            # model request, synthetic test or hard gate when setup is blocked.
            if (
                self.reviewed
                and not self.changed_at
                and not reason
                and "baseline_hint" not in self.prodded
                and (self.turn >= 4 or self.checks.baselines)
                and not any(
                    r["status"] == "fail" for r, _ in self.checks.baselines.values()
                )
            ):
                self.prodded.add("baseline_hint")
                self.l.event("baseline_hint", turn=self.turn)
                return (
                    "\n[Before editing] Get one failing assertion through the real caller now. "
                    "A green suite or printed value alone cannot show the missing behavior. "
                    "Hold the input fixed. For settings check the existing default and an explicit override. "
                    "If blocked, isolate a smaller check or proceed from source."
                )
            if not reason or self.focus_turn:
                return ""
            self.focus_turn = self.turn
        message = self.next_action()
        if not message:
            return ""
        self.l.event(
            "guidance", turn=self.turn, reason=reason, revision=digest(self.patch)
        )
        return "\n[Next action] " + message

    def focus_if_stalled(self):
        """Change the actual observation limits at a complete assistant boundary."""
        if (
            self.focus == "edit"
            and not self.patch
            and not self.changed_at
            and self.turn >= TURN_LIMIT // 2
            and "halfway" not in self.prodded
        ):
            self.prodded.add("halfway")
            self.l.event(
                "implementation_hint", turn=self.turn, left=TURN_LIMIT - self.turn
            )
            self.history.append({"role": "user", "content": self.next_action()})
            return
        if self.focus:
            return
        if not self.patch and should_focus(self.turn, self.focus_turn, self.timeouts):
            self.focus = "edit"
        elif (
            self.patch
            and self.revision_timeouts >= 2
            and self.turn - self.changed_at >= 16
        ):
            self.focus = "verify"
        else:
            return
        self.l.event(
            "focus", mode=self.focus, turn=self.turn, revision=digest(self.patch)
        )
        # Switching to implementation must not erase the investigation.
        # Normal size/budget compaction still runs before every model call.
        if self.focus == "verify":
            self.compact(force=True)
        self.history.append({"role": "user", "content": self.next_action()})

    def patch_prompt(self, read, diff, records):
        parts = ranked(diff)
        files = [name for name, _ in parts]
        view = display_diff(diff, 18000)
        context = consumers(read, view, files)
        for f, block in parts[:3]:
            match = re.search(r"^@@ -[^ ]+ [+](\d+)", block, re.MULTILINE)
            line = max(1, int(match[1]) - 35) if match else 1
            context.append(thin(navigate(read, "", f, "read", line), 3600))
        prompt = (
            self.issue + "\nSource context:\n" + "\n".join(context) + "\nDiff:\n" + view
        )
        prompt += "\nObserved checks:\n" + json.dumps(records[-4:])
        for row in reversed(records):
            _, path, source, _, _ = self.checks.plans[row["check"]]
            if path == REPRO:
                prompt += "\nWriter's reproducer (untrusted):\n" + thin(source, 2400)
                break
        failure = self.checks.review_failure(digest(self.patch))
        if failure:
            prompt += "\nUnresolved repository check:\n" + failure
        return prompt

    def review(self, records, signals, *, early=False):
        if self.reviewed or (early and (self.turn or self.patch)):
            raise ValueError("invalid review boundary")
        self.reviewed = True
        rev = digest(self.patch)
        diff = self.patch.decode()
        self.l.event(
            "review_start",
            revision=rev,
            signals=signals,
            phase="contract" if early else "patch",
        )
        reads = 0
        diagnostics = {"outcome": "unavailable"}

        def read(*args, **kwargs):
            nonlocal reads
            reads += 1
            return self.work.run(*args, **kwargs)

        try:
            if early:
                lines = original_lines(read, self.issue)
                self.choice = public_choice(self.issue, lines)
                diagnostics.update(
                    source_count=len(lines), choice_detected=bool(self.choice)
                )
                prompt = (
                    self.issue
                    + "\nSource context:\n"
                    + json.dumps(lines, ensure_ascii=False)
                )
            else:
                prompt = self.patch_prompt(read, diff, records)
            msg, finish = self.model.call(
                "review",
                [
                    {
                        "role": "system",
                        "content": CONTRACT_REVIEWER if early else REVIEWER,
                    },
                    {"role": "user", "content": prompt},
                ],
                [],
                desired=32768,
                keep=UNIT if early else 25_000_000,
            )
            diagnostics["outcome"] = "rejected"
            if finish != "stop":
                diagnostics["reason"] = "incomplete"
            elif msg.get("tool_calls"):
                diagnostics["reason"] = "tool_calls"
            if early:
                # Preserve real naming evidence even if the proposed readings
                # fail validation. Never recover source text from a model answer.
                if lines:
                    self.history[1]["content"] += SOURCE_NOTE + json.dumps(
                        lines[:4], ensure_ascii=False
                    )
                if finish == "stop" and not msg.get("tool_calls"):
                    self.review_text = contrast(
                        verdict_text(msg.get("content")),
                        self.issue,
                        lines,
                        diagnostics=diagnostics,
                    )
            else:
                self.review_text = review_verdict(msg, finish)
                if not self.review_text:
                    diagnostics.setdefault("reason", "invalid_finding")
            if self.review_text:
                diagnostics["outcome"] = (
                    "no_findings" if self.review_text == "NO_FINDINGS" else "accepted"
                )
        except Stop as exc:
            diagnostics["reason"] = (
                str(exc) if str(exc) in {"budget", "time"} else "request_stopped"
            )
            optional_failure = early and (
                str(exc) in {"connection_failed", "unconfirmed_request", "api_429"}
                or re.fullmatch(r"api_5\d\d", str(exc))
            )
            if optional_failure:
                # The ledger keeps any uncertain reservation. Never retry the
                # independent request or spend its reserved amount on the writer.
                self.l.event("review_error", error=str(exc))
            elif str(exc) != "budget":
                raise
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            diagnostics["reason"] = type(exc).__name__
            self.l.event("review_error", error=type(exc).__name__)
        finally:
            self.l.event(
                "review_end",
                revision=rev,
                reads=reads,
                conclusive=bool(self.review_text),
                feedback=self.review_text,
                diagnostics=diagnostics,
            )
        return self.review_text

    def prepare_contract(self):
        # No writer messages or workspace edits have occurred. Reuse the one
        # read-only review slot. A proposal never executes code or earns credit.
        if (
            self.review_policy != "risk"
            or not needs_contract(self.issue)
            or self.l.left < 600
            or self.l.available < 2 * UNIT
        ):
            return
        suggestion = self.review([], ["ambiguous public behavior"], early=True)
        if suggestion and suggestion != "NO_FINDINGS":
            self.contract = suggestion
            self.history[1]["content"] += CONTRACT_NOTE + suggestion

    def follow_up(self):
        """Apply the same risk checks to a submit review or a plain final reply."""
        if not self.patch and "empty" not in self.prodded:
            self.prodded.add("empty")
            return "There are no changes. Check the working tree and implement the requested fix if possible."
        if not self.patch or self.review_policy == "off":
            return ""
        if self.l.left < 240 or self.l.available < 80_000_000:
            return ""
        warning = self.late_test_warning()
        if warning:
            return warning
        final_pass = "submit" in self.prodded
        self.prodded.add("submit")
        # SWE-agent's submit review, restricted to actionable evidence.
        # A concrete failure goes straight to the writer, without a critic call.
        try:
            failure = self.checks.submission_failure(self.patch)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.l.event("submission_check_error", error=str(exc)[:300])
            failure = ""
        if final_pass or self.l.left < 180:
            return ""
        diff = self.patch.decode()
        if self.reviewed and not failure:
            failure = self.checks.review_failure(digest(self.patch))
        artifacts = submission_artifacts(diff)
        gap = self.choice_gap()
        callers = self.evidence.failed_callers()
        if failure or artifacts or gap or callers:
            notes = []
            if callers:
                notes.append(
                    "A scratch caller failed to compile more than once on this revision. "
                    "Check whether it was corrected or irrelevant. If it represents a related "
                    "public path, use a valid caller and compare its constraints with the "
                    "one you changed. Extend the fix only if the same defect is demonstrated. "
                    "A broken example alone is not evidence of a production bug. "
                    "Earlier observations (untrusted): "
                    + json.dumps(callers, ensure_ascii=False)
                )
            if gap:
                notes.append(gap)
            if failure:
                notes.append(
                    "Check this failure against the issue and callers. Rerun the original "
                    "assertions unchanged after any correction. Explain any conflict with the requested behavior.\n"
                    + failure
                )
            if artifacts:
                notes.append(
                    "Inspect these changes: "
                    + ", ".join(artifacts[:6])
                    + ". Remove temporary reproducers and revert test or fixture edits unless explicitly required. "
                    "Do not change expected results to mask failures."
                )
            self.last_note = "; ".join(
                x
                for x in (
                    "reproduction failure" if failure else "",
                    "test or temporary file change" if artifacts else "",
                    "public entry not verified" if gap else "",
                    "inconclusive scratch caller" if callers else "",
                )
                if x
            )
            self.l.event(
                "submission_followup",
                revision=digest(self.patch),
                reason=self.last_note,
                choice_check=self.choice_check,
                snapshot_hint=bool(failure) and self.checks.snapshot_hint,
            )
            return "\n".join(notes) + "\nCurrent diff:\n" + display_diff(diff, 5000)
        checks = self.checks.latest(digest(self.patch))
        signals = issues(diff, checks)
        same_probe = next(
            (
                r
                for r in checks
                if r["runner"] == "probe"
                and r["comparison"] == "unchanged"
                and r["status"] == "pass"
            ),
            None,
        )
        if same_probe and not self.checks.discriminates(digest(self.patch)):
            self.last_note = "probe passed before and after"
            self.l.event(
                "submission_followup",
                revision=digest(self.patch),
                reason=self.last_note,
            )
            return (
                "This check already passed on the original checkout. It only guards against regressions. "
                "Test one input that demonstrates the requested change through the public entry point. "
                "Derive the expected result from the issue or a caller. Keep the previous assertion. "
                "If blocked, state the limitation.\n" + same_probe["argv"]
            )
        # A passing test does not establish which reading was exercised.
        if self.contract and not self.choice:
            self.last_note = "independent contrast"
            self.l.event(
                "submission_followup",
                revision=digest(self.patch),
                reason=self.last_note,
            )
            return (
                "Compare the public result of the same experiment with both predictions. "
                "If the checks so far fit either reading, vary just the disputed factor. "
                "Verify the public effect. For settings check omitted and explicit values, including the exact output order. "
                "If already distinguished, report the observations without repeating tests."
            )
        if signals and not self.reviewed:
            self.last_note = ", ".join(signals)
            concern = self.review(checks, signals)
            if concern and concern != "NO_FINDINGS":
                return (
                    "Check this possible counterexample against the issue and real callers. "
                    "An old snapshot alone does not override a requested change. "
                    "Rerun the original example after any edit. Ignore unsupported claims. "
                    + concern
                )
        return ""

    def bash(self, command):
        before = digest(self.patch)
        argv, repro = repro_command(command) or (test_argv(command.strip()), "")
        if argv and argv[-1] == REPRO and not repro:
            repro = self.work.read_repro()
            if not repro:
                argv = None
        timeout = 120 if argv else 60
        if self.focus and not argv:
            timeout = 12
        elif self.timeouts >= 2 and not self.patch and not argv:
            timeout = 20
        started = time.monotonic()
        try:
            code, out, err = self.work.run_writer(
                command,
                timeout=max(1, min(timeout, int(self.l.left - 90))),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, out, err = 124, "", "Command interrupted: " + type(exc).__name__
        # A nonzero exit can still follow a successful edit.
        self.refresh()
        # Never discard a failed edit diagnostic or truncate an actual test
        # before classification. Full command logs are retained by Box.run.
        limited = (
            self.focus
            and not argv
            and not code
            and before == digest(self.patch)
            and not re.search(r"\bgit\s+(?:status|diff)\b", command)
        )
        limit = output_limit(command, out, err, test=bool(argv))
        preview = (
            self.search.show(
                command, out, self.issue, before, self.l, self.model, limit=limit
            )
            if not limited and not code and not argv and self.search.pending
            else thin(out, limit)
        )
        error_preview = thin(err, limit)
        result = (
            f"Exit {code}\n" + preview + ("\nSTDERR\n" + error_preview if err else "")
        )
        if before == digest(self.patch) and (self.patch or not self.changed_at):
            self.evidence.observe(
                self.turn,
                command,
                code,
                preview + "\n" + error_preview,
                before_edit=not self.changed_at,
            )
        if len(out) > limit or len(err) > limit:
            result += (
                "\n[Output shortened. Narrow the search or select a smaller range.]"
            )
        context = self.work.writer_context
        root_call = context.get("cwd_before") == "/testbed" or re.match(
            r"^cd[ \t]+/testbed/?[ \t]*&&[ \t]*", command.strip()
        )
        if context.get("restart_reason"):
            result += (
                "\n[Writer Bash ended: "
                + context["restart_reason"]
                + ". The next call starts a new shell in /testbed. Files persist. "
                "This command will not be replayed.]"
            )
        elif (
            argv
            and context
            and not (
                root_call
                and context["cwd_after"] == "/testbed"
                and context["base_environment"]
            )
        ):
            # Checks.observe assigns every recognized check to the original
            # image and checkout root. Never label a session-specific test as
            # an equivalent root invocation or replay its shell state.
            result += (
                "\n[Session-specific check. The working directory or shell settings differ "
                "from the original checkout. Output only, no clean replay credit.]"
            )
        elif repro and self.work.read_repro() != repro:
            result += "\n[reproducer changed during execution; no validation credit]"
        elif argv and digest(self.patch) == before:
            summary = self.checks.observe(
                self.patch,
                argv,
                out,
                err,
                code,
                time.monotonic() - started,
                repro=repro,
                before_edit=not self.changed_at,
            )
            result += "\n[test " + summary + "]"
            if self.patch:
                status = self.checks.records[-1]["status"]
                row = self.checks.records[-1]
                if (
                    row["runner"] == "ctest"
                    and status == "pass"
                    and row["comparison"] == "inconclusive"
                ):
                    if "ctest_hint" not in self.prodded:
                        self.prodded.add("ctest_hint")
                        self.l.event(
                            "ctest_freshness_hint", revision=before, turn=self.turn
                        )
                        result += "\n[Verification] " + CTEST_GUIDE
                elif status in {"pass", "fail", "build_error"}:
                    self.focus = ""
                    self.revision_timeouts = 0
                    self.changed_at = self.turn
            if repro and code == 0 and "unknown" in summary:
                result += "\n[No confirmed assertion. End with a real assert, or after checking the result print HARNESS_PROBE_OK on its own line.]"
        elif (
            not argv
            and REPRO in command
            and re.search(r"python[\d.]*\s+.*?/tmp/repro\.py", command)
        ):
            result += "\n[Not a replayable check. Run the interpreter and /tmp/repro.py alone in a separate bash call.]"
        if code == 124 and before == digest(self.patch):
            if self.patch:
                self.revision_timeouts += 1
            else:
                self.timeouts += 1
        if code:
            key = (command, before)
            self.failures[key] += 1
            if code in (124, 132, 137, 139) or self.failures[key] >= 2:
                result += "\nTry a smaller reproducer or inspect the caller directly. Avoid repeating this command."
        return result

    def _editor(self, args):
        try:
            try:
                text = self.swe.editor(args)
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                return "error", "Editor error: " + evidence(str(exc), 1200)
            if len(text) > SOURCE_OUTPUT:
                text = (
                    thin(text, SOURCE_OUTPUT)
                    + "\n[Output shortened. Use a smaller view_range.]"
                )
            return args["command"], text
        finally:
            # A command may have changed a file even if its response was lost.
            self.refresh()

    def late_test_warning(self):
        """Give the writer one last look at newly edited existing tests."""
        if self.review_policy == "off":
            return ""
        current = affected_tests(self.patch.decode())
        if self.review_tests is None:
            self.review_tests = current
            return ""
        if (
            "late_tests" in self.prodded
            or self.turn >= TURN_LIMIT
            or self.l.left < 180
            or self.l.available < 80_000_000
        ):
            return ""
        drift = [p for p, b in current.items() if self.review_tests.get(p) != b]
        if not drift:
            return ""
        self.prodded.add("late_tests")
        self.l.event(
            "post_review_test_edit",
            turn=self.turn,
            revision=digest(self.patch),
            files=drift,
        )
        return (
            "An existing test, fixture or scratch file changed after review. "
            "Compare the intended behavior with the original assertions. Keep only changes "
            "required by the issue, restoring unrelated test edits without losing production "
            "changes. If a test update is required, keep it. Submit again to confirm.\n"
            + display_diff("".join(current[p] for p in drift), 3600)
        )

    def _submit(self):
        self.refresh()
        self.l.event("finish_attempt", revision=digest(self.patch), summary="submit")
        done, response = self.swe.submit(self.patch)
        if done:
            warning = self.late_test_warning()
            if warning:
                return "review", warning
            return "submit", response
        # Run the original writer's checks within the one SWE submit review.
        feedback = self.follow_up()
        if any(
            r["runner"] == "ctest"
            and r["status"] == "pass"
            and r["comparison"] == "inconclusive"
            for r in self.checks.latest(digest(self.patch))
        ):
            response += "\n[Check the test executable] " + CTEST_GUIDE
        if feedback:
            feedback = feedback.removesuffix(
                "\nCurrent diff:\n" + display_diff(self.patch.decode(), 5000)
            )
            if self.contract and self.patch:
                feedback += (
                    "\nReconcile this with the two predictions:\n" + self.contract
                )
            response += "\n" + feedback
        return "review", response

    @staticmethod
    def _parse_tool(call):
        f = call["function"]
        name = f["name"]
        if name == "bash":
            return name, command_of(call)
        if name not in ("str_replace_editor", "submit"):
            raise ValueError("Expected bash, str_replace_editor, or submit")
        args = json.loads(f["arguments"])
        if not isinstance(args, dict) or (name == "submit" and args):
            raise ValueError("submit takes no arguments; editor expects an object")
        return name, args

    def act(self, call, *, last=True, deferred=False):
        details = {}
        boundary = None
        try:
            name, args = self._parse_tool(call)
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            kind, name = "rejected_tool", "invalid"
            result = "Tool error: " + str(exc)[:200]
        else:
            if deferred:
                kind = "deferred_tool"
                if deferred == "submit":
                    details["reason"] = "submit"
                    result = "Not executed. Submit ends this batch. Inspect the submission response first."
                else:
                    result = (
                        "Not executed. Inspect the baseline result first. Reissue only the actions "
                        "still needed to distinguish the two readings."
                    )
            else:
                kind = "tool"
                if name == "bash":
                    result = self.bash(args)
                elif name == "str_replace_editor":
                    details["operation"], result = self._editor(args)
                else:
                    boundary, result = self._submit()
                    details["operation"] = boundary
        state = digest(self.patch)
        remaining = f"{TURN_LIMIT - self.turn} turns | " if self.focus == "edit" else ""
        trailer = f"\n[rev {state[:10]} | {remaining}{int(self.l.left)}s | CNY {self.l.available / UNIT:.3f} left]"
        choice_shown = "choice" in self.prodded
        guide = (
            last
            and not boundary
            and deferred != "submit"
            and kind in ("tool", "deferred_tool")
        )
        guidance = self.guide() if guide else ""
        observed = tool_msg(call, evidence(result, MESSAGE_LIMIT) + guidance + trailer)
        self.history.append(observed)
        self.l.event(
            kind,
            turn=self.turn,
            name=name,
            call_id=call["id"],
            revision=state,
            output=observed["content"],
            choice_hint=not choice_shown and "choice" in self.prodded,
            **details,
        )
        return boundary

    def run(self):
        (self.l.folder / "checkpoints").mkdir(exist_ok=True)
        self.prepare_contract()
        while self.turn < TURN_LIMIT:
            if self.l.left < 120:
                raise Stop("time")
            self.turn += 1
            self.compact()
            msg, finish = self.model.call("main", self.history, self.tools)
            if finish == "length":
                if "length" in self.prodded:
                    raise Stop("truncated")
                self.prodded.add("length")
                self.history.append(
                    {
                        "role": "user",
                        "content": "Output truncated. No action applied. Continue with a short tool call.",
                    }
                )
                continue
            self.history.append(msg)
            calls = msg.get("tool_calls") or []
            if calls:
                deferred = False
                submission = None
                for index, call in enumerate(calls):
                    if self.l.left < 95:
                        raise Stop("time")
                    boundary = self.act(
                        call, last=index == len(calls) - 1, deferred=deferred
                    )
                    if boundary:
                        submission = boundary
                        deferred = "submit"
                    if submission:
                        continue
                    # Only the first usable baseline on an ambiguous task
                    # creates a boundary. Never replay stale queued commands.
                    if (
                        self.contract
                        and not self.patch
                        and "baseline" not in self.prodded
                        and any(
                            base["status"] in ("pass", "fail")
                            for base, _ in self.checks.baselines.values()
                        )
                    ):
                        self.prodded.add("baseline")
                        deferred = True
                if submission == "submit":
                    return "finished"
                self.focus_if_stalled()
                continue
            if finish != "stop" or not verdict_text(msg.get("content")):
                if "invalid" in self.prodded:
                    raise Stop("no_action")
                self.prodded.add("invalid")
                prompt = "Use bash or str_replace_editor to continue, or call submit when ready."
            else:
                self.l.event(
                    "finish_attempt",
                    revision=digest(self.patch),
                    summary=msg["content"],
                )
                prompt = self.follow_up()
                if not prompt:
                    return "finished"
                if self.contract and self.patch:
                    prompt += (
                        "\nReconcile this with the two predictions:\n" + self.contract
                    )
            self.history.append({"role": "user", "content": prompt})
        return "turn_limit"
