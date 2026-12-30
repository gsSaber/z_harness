"""Reset an independent offline replica; never accept shell status as a test result."""

import shlex
import time

from .commands import REPRO, direct_ctest
from .ledger import Stop, atomic, digest, encode
from .sandbox import Box, safe_path, thin
from .verify import pair, parse

_TEST_RUNNERS = {"go", "pytest", "unittest"}


def same_preexisting_failure(base, candidate):
    """Identical failing test IDs AND diagnostics. Never treat this as passing."""
    if base.get("status") != "fail" or candidate.get("status") != "fail":
        return False
    if base.get("runner") not in _TEST_RUNNERS:
        return False
    if not base.get("failures") or not 0 < base.get("failed", 0) < 30:
        return False
    if (
        base["runner"] == "pytest"
        and sum(line.startswith("FAILED ") for line in base["failures"])
        != base["failed"]
    ):
        return False
    for key in (
        "runner",
        "matched",
        "failed",
        "passed",
        "skipped",
        "failures",
        "cases",
        "command_digest",
        "probe_digest",
        "environment_digest",
        "cwd",
    ):
        if base.get(key) != candidate.get(key):
            return False
    return True


class Checks:
    def __init__(self, work, ledger):
        self.replica = Box(work.image, work.head)
        self.l = ledger
        self.records = []
        self.plans = {}
        self.baselines = {}
        self.candidates = {}
        self.conflicts = {}
        self.failures = {}
        self.selection = {}
        self.snapshot_hint = False

    def start(self):
        if not self.replica.active:
            self.replica.start()
            self.replica.ledger = self.l

    def check_once(self, patch, plan):
        argv, probe_path, probe, timeout, cwd = plan
        if direct_ctest(argv):
            raise ValueError("CTest requires a fresh build, observation only")
        # git reset cannot clear /tmp or ignored build products. Never reuse
        # the previous revision's generated files for a replayed C/C++ probe.
        if self.replica.active:
            self.replica.stop()
        self.start()
        rep = self.replica
        rep.reset(patch)
        if probe and probe_path != REPRO:
            rep.edit(probe_path, "", probe)
        before = digest(rep.diff())
        actual = (
            argv
            if cwd == "."
            else ["bash", "-ec", 'cd -- "$1"; shift; exec "$@"', "verify", cwd, *argv]
        )
        # Recreate only the frozen reproducer in the disposable replica.
        # noclobber prevents following a pre-existing file at this path.
        if probe_path == REPRO:
            rep.must(
                ["bash", "-ec", 'set -C; cat > "$1"', "probe", REPRO], probe.encode()
            )
        try:
            t = time.monotonic()
            rc, out, err = rep.run(
                actual, timeout=min(timeout, max(1, int(self.l.left - 85)))
            )
            elapsed = time.monotonic() - t
            result = parse(
                argv, out, err, rc, probe_source=probe if probe_path == REPRO else ""
            )
            if probe_path == REPRO and rep.read_repro() != probe:
                result.update(
                    status="unknown", summary="Reproducer changed during execution"
                )
        finally:
            if probe_path == REPRO:
                rep.raw(["rm", "-f", "--", REPRO])
        result.update(
            probe_digest=digest(probe_path + "\0" + probe),
            environment_digest=rep.image,
            revision=digest(patch),
            cwd=cwd,
            seconds=round(elapsed, 3),
        )
        if digest(rep.diff()) != before:
            result.update(
                status="unknown", summary="Test changed files. No validation credit."
            )
        event = self.l.event(
            "verification", argv=argv, probe_path=probe_path, result=result
        )
        result["verification_seq"] = event["seq"]
        msg = (
            result["summary"]
            + " [log "
            + str(event["seq"])
            + "]\n"
            + thin((out + "\n" + err).strip(), 5400)
        )
        return result, msg

    def execute(
        self,
        patch,
        argv,
        compare=True,
        probe_path="",
        probe="",
        timeout=140,
        cwd=".",
        *,
        replay=False,
    ):
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(s, str) and "\0" not in s for s in argv)
        ):
            raise ValueError("verify requires a non-empty array of direct arguments")
        if not isinstance(probe, str) or bool(probe) != bool(probe_path):
            raise ValueError("supply both probe and probe_path, or neither")
        if probe_path == REPRO:
            if argv[-1] != REPRO or len(probe.encode()) > 32768:
                raise ValueError("invalid reproducer")
        elif probe:
            probe_path = safe_path(probe_path)
        if cwd != ".":
            cwd = safe_path(cwd)
        if not replay and argv[:2] == ["go", "test"]:
            argv = ["go", "test", "-json", "-count=1"] + [
                x for x in argv[2:] if x != "-json" and not x.startswith("-count=")
            ]
        if self.l.left < 90:
            raise Stop("time")
        timeout = max(3, min(300, int(timeout)))
        plan = (argv, probe_path, probe, timeout, cwd)
        key = digest(encode(plan))
        if not patch:
            self.plans[key] = plan
            self.baselines[key] = self.check_once(b"", plan)
            return "BASE ONLY\n" + self.baselines[key][1]
        if compare and key not in self.baselines:
            self.baselines[key] = self.check_once(b"", plan)
        if self.l.left < 90:
            raise Stop("time")
        candidate, msg = self.check_once(patch, plan)
        return self.record(patch, plan, candidate, msg, replay=replay)

    def observe(
        self, patch, argv, stdout, stderr, code, elapsed, *, repro="", before_edit=False
    ):
        """Classify a direct Bash check from its existing log, without another run."""
        path = REPRO if repro else ""
        result = parse(argv, stdout, stderr, code, probe_source=repro)
        result.update(
            revision=digest(patch),
            before_edit=not patch and before_edit,
            environment_digest=self.replica.image,
            cwd=".",
            probe_digest=digest(path + "\0" + repro),
            seconds=round(elapsed, 3),
        )
        event = self.l.event(
            "verification", argv=argv, probe_path=path, result=result, source="bash"
        )
        result["verification_seq"] = event["seq"]
        plan = (argv, path, repro, 120, ".")
        if result.get("observation_only"):
            if patch:
                self.record(patch, plan, result, "")
            return result["summary"] + ". Rebuild after edits. No automatic replay."
        if not patch:
            key = digest(encode(plan))
            self.plans[key] = plan
            self.baselines[key] = (result, result["summary"])
            return "baseline: " + result["status"]
        self.record(patch, plan, result, "")
        return result["status"] + " / " + self.records[-1]["comparison"]

    def record(self, patch, plan, candidate, msg, *, replay=False):
        key = digest(encode(plan))
        rev = digest(patch)
        argv = plan[0]
        report = "CANDIDATE\n" + msg
        verdict = {"status": "candidate_only", "summary": "base not checked"}
        if candidate.get("observation_only"):
            verdict = {"status": "inconclusive", "summary": candidate["summary"]}
        if key in self.baselines:
            base, base_msg = self.baselines[key]
            verdict = pair(base, candidate)
            if verdict["status"] == "unchanged" and same_preexisting_failure(
                base, candidate
            ):
                verdict = {
                    "status": "preexisting",
                    "summary": "same failures and diagnostics on both revisions; not a pass",
                }
            report = "BASE\n" + thin(base_msg, 2500) + "\n" + report
        self.plans[key] = plan
        row = {
            "revision": rev,
            "check": key,
            "before_edit": key in self.baselines
            and self.baselines[key][0].get("before_edit", False),
            "runner": candidate["runner"],
            "seconds": candidate["seconds"],
            "status": candidate["status"],
            "comparison": verdict["status"],
            "summary": candidate["summary"],
            "replay": replay,
            "argv": thin(str(argv), 320),
        }
        self.records.append(row)
        # A late baseline can reclassify the same observation. Keep the join
        # keys out of records, which may be included in a later model request.
        self.l.event(
            "comparison",
            **row,
            candidate_seq=candidate.get("verification_seq"),
            baseline_seq=base.get("verification_seq")
            if key in self.baselines
            else None,
        )
        failed = candidate["status"] in ("fail", "build_error")
        if candidate["status"] == "pass" or verdict["status"] == "preexisting":
            self.conflicts.setdefault(rev, set()).discard(key)
            self.failures.pop((rev, key), None)
        elif failed or replay:
            self.conflicts.setdefault(rev, set()).add(key)
            if failed:
                # Keep the parsed result, not console output, for a late baseline.
                self.failures[rev, key] = candidate
        if self.good(rev):
            self.candidates.pop(rev, None)
            self.candidates[rev] = patch
        best = self.select(patch)
        if self.good(digest(best)):
            atomic(self.l.folder / "verified.diff", best)
        return verdict["status"] + ": " + verdict["summary"] + "\n" + report

    def current(self, rev):
        return [x for x in self.records if x["revision"] == rev]

    def latest(self, rev):
        return list({r["check"]: r for r in self.current(rev)}.values())

    def good(self, rev):
        return not self.conflicts.get(rev) and any(
            x["status"] == "pass"
            and x["comparison"] not in ("regression", "inconclusive")
            for x in self.latest(rev)
        )

    def rank(self, rev):
        if not self.good(rev):
            return 0
        return 2 if self.discriminates(rev) else 1

    def discriminates(self, rev):
        return any(x["comparison"] == "fixed" for x in self.latest(rev))

    def original(self):
        """Prefer a real pre-edit failure to a retrospectively created probe."""
        return max(
            (
                k
                for k, (base, _) in reversed(self.baselines.items())
                if base["status"] == "fail" and base["seconds"] <= 25
            ),
            key=lambda k: (
                self.baselines[k][0].get("before_edit", False),
                self.plans[k][1] == REPRO,
            ),
            default=None,
        )

    def original_command(self):
        key = self.original()
        if key is None:
            return ""
        command = shlex.join(self.plans[key][0])
        if len(command) > 320 or "\n" in command:
            return "the same check from the original checkout"
        return command

    def _test_failures(self, rev):
        return [
            row
            for row in reversed(self.latest(rev))
            if row["runner"] in _TEST_RUNNERS
            and row["status"] in ("fail", "build_error")
            and row["comparison"] != "preexisting"
        ]

    def _diagnostic(self, row):
        result = self.failures[row["revision"], row["check"]]
        lines = list(dict.fromkeys(result["failures"]))
        if row["runner"] == "pytest":
            # Retain one test ID alongside the assertion, even in a large suite.
            lines = [s for s in lines if s.startswith("FAILED ")][:1] + [
                s for s in lines if not s.startswith("FAILED ")
            ]
        text = "\n".join([row["argv"], row["summary"], *lines[:5]])
        return thin(text, 1200)

    def review_failure(self, rev):
        """Report a current suite failure without running or changing anything."""
        self.snapshot_hint = False
        row = max(
            self._test_failures(rev),
            key=lambda r: r["comparison"] == "regression",
            default=None,
        )
        if not row:
            return ""
        comparison = {
            "regression": "regression compared to the clean checkout",
            "candidate_only": "failed on the candidate, baseline not checked",
            "unchanged": "failed on both revisions, cause not confirmed identical",
            "inconclusive": "failed on the candidate, comparison inconclusive",
        }[row["comparison"]]
        key = row["check"]
        result = self.failures[rev, key]
        field = result.get("snapshot_key")
        baseline = self.baselines.get(key)
        if (
            field
            and row["comparison"] == "regression"
            and self.conflicts.get(rev) == {key}
            and baseline
            and baseline[0]["status"] == "pass"
            and baseline[0]["matched"] == result["matched"]
            and baseline[0]["skipped"] == result["skipped"]
        ):
            self.snapshot_hint = True
            return (
                f"Repository test: {comparison}. Possible additive snapshot: "
                f"all failing diffs show only an extra field {field} on the '+' side. "
                "The test still fails. Check which side is the actual output. "
                "Verify the field against the issue and callers, "
                "check the effective default and an explicit override, and preserve "
                "other fields and their order. Do not hide a required field just to "
                "match old output.\n" + self._diagnostic(row)
            )
        return (
            f"Repository test: {comparison}. "
            "Investigate the failing case against real callers. Do not assume a "
            "snapshot is stale. Verify the source of any default.\n"
            + self._diagnostic(row)
        )

    def submission_failure(self, patch):
        """Choose at most one automatic comparison before returning feedback."""
        self.snapshot_hint = False
        rev = digest(patch)
        current = {r["check"]: r for r in self.latest(rev)}
        key = self.original()
        failures = self._test_failures(rev)
        if key is None and not failures and not self.discriminates(rev):
            # A candidate-only probe can still be tried on the clean checkout.
            # Do this before the writer leaves, instead of waiting until seal.
            key = next(
                (
                    k
                    for k, r in reversed(current.items())
                    if r["runner"] == "probe"
                    and r["status"] == "pass"
                    and r["seconds"] <= 25
                    and r["comparison"] == "candidate_only"
                ),
                None,
            )
        checked = False
        if key is not None:
            row = current.get(key)
            if row is None or row["comparison"] == "candidate_only":
                argv, path, source, timeout, cwd = self.plans[key]
                self.execute(patch, argv, True, path, source, timeout, cwd, replay=True)
                checked = True
                row = self.records[-1]
            if row["status"] == "no_tests":
                return row["argv"] + "\n" + row["summary"]
            if (
                row["status"] in ("fail", "build_error")
                and row["comparison"] != "preexisting"
            ):
                if row["runner"] in _TEST_RUNNERS:
                    return self.review_failure(rev)
                return self._diagnostic(row)
        if any(r["comparison"] == "regression" for r in failures):
            return self.review_failure(rev)
        if not checked and self.l.left >= 120:
            for failure in failures:
                if failure["comparison"] != "candidate_only" or failure["seconds"] > 25:
                    continue
                # Compare the original observation to a short clean run. Never
                # re-execute the failing candidate or mark this as its replay.
                key = failure["check"]
                plan = self.plans[key]
                argv, path, source, timeout, cwd = plan
                limited = (argv, path, source, min(timeout, 25), cwd)
                self.baselines[key] = self.check_once(b"", limited)
                self.record(patch, plan, self.failures[rev, key], "")
                if self.records[-1]["comparison"] == "regression":
                    return self.review_failure(rev)
                break
        return ""

    def select(self, patch):
        return max(
            [patch, *reversed(self.candidates.values())],
            key=lambda x: self.rank(digest(x)),
        )

    def selection_state(self, patch):
        rev = digest(patch)
        return dict(
            sha256=rev, rank=self.rank(rev), conflicts=len(self.conflicts.get(rev, ()))
        )

    def seal(self, patch):
        chosen = self.select(patch)
        self.selection = dict(
            working=self.selection_state(patch), initial=self.selection_state(chosen)
        )
        if not chosen:
            self.selection["replay"] = "empty"
            return b"", "empty"
        if self.l.left < 30:
            self.selection["replay"] = "time"
            return chosen, "checkpoint_only"
        try:
            records = self.latest(digest(chosen))
            row = max(
                (
                    r
                    for r in records
                    if r["status"] == "pass" and r["runner"] != "ctest"
                ),
                key=lambda x: (
                    x["comparison"] == "fixed",
                    x["comparison"] == "fixed" and x["before_edit"],
                    x["comparison"] != "inconclusive",
                    self.plans[x["check"]][1] == REPRO,
                    x["runner"] == "probe",
                ),
                default=None,
            )
            if row:
                self.selection["check"] = row["check"]
            if row and chosen == patch and row["replay"]:
                self.selection["replay"] = "already_replayed"
                return chosen, "replayed"
            if not row or self.l.left <= 90 + 2 * row["seconds"]:
                self.selection["replay"] = "time" if row else "no_passing_check"
                self.start()
                self.replica.reset(chosen)
                return chosen, "applicable"
            argv, path, probe, seconds, cwd = self.plans[row["check"]]
            # A final cleanup can change the hash after the last successful test.
            # Give it the same check before discarding it for the older snapshot.
            attempt = chosen
            if patch and chosen != patch and not self.conflicts.get(digest(patch)):
                attempt = patch
            self.selection.update(replay="attempted", attempt=digest(attempt))
            self.execute(
                attempt,
                argv,
                row["comparison"] == "candidate_only" and row["seconds"] <= 25,
                path,
                probe,
                seconds,
                cwd,
                replay=True,
            )
            final = self.select(attempt)
            if final != attempt:
                self.replica.reset(final)
                return final, "restored_after_replay"
            if self.records[-1]["status"] != "pass":
                return final, "replay_disagrees"
            return final, "replayed"
        except (RuntimeError, ValueError, Stop) as exc:
            self.l.event("export_error", error=str(exc)[:350])
            return chosen, "export_check_incomplete"
