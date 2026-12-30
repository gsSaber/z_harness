"""Entirely offline controller tests. Transport, workspace and replica are fakes."""

import gzip
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx

from harness.agent import Solver, issues
from harness.checks import Checks
from harness.ledger import (
    CN,
    MAX_COST,
    MAX_TIME,
    UNIT,
    Ledger,
    Stop,
    digest,
    peak_window,
    price,
)
from harness.model import MODEL, Flash

PATCH = b"diff --git a/job.py b/job.py\n@@ -2 +2 @@\n-return 0\n+return 42\n"
ARGV = ["python", "-c", "assert value == 42"]


def usage():
    return dict(
        prompt_cache_hit_tokens=30,
        prompt_cache_miss_tokens=70,
        prompt_tokens=100,
        completion_tokens=50,
        completion_tokens_details={"reasoning_tokens": 40},
        total_tokens=150,
    )


def response(**changes):
    body = dict(
        model=MODEL,
        usage=usage(),
        choices=[
            dict(
                message=dict(
                    role="assistant", content="ok", reasoning_content="example"
                ),
                finish_reason="stop",
            )
        ],
    )
    body.update(changes)
    return httpx.Response(200, json=body)


class Offline(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.ledger = Ledger(self.path)
        for target in ("harness.model.client", "harness.sandbox.docker"):
            guard = patch(
                target, side_effect=AssertionError("external calls forbidden")
            )
            guard.start()
            self.addCleanup(guard.stop)

    def events(self):
        return [
            json.loads(line)
            for line in (self.path / "events.jsonl").read_text().splitlines()
        ]


class BudgetTests(Offline):
    def test_rate_boundaries_and_reasoning(self):
        def cn(day, hour, minute=0):
            return datetime(2026, 12, day, hour, minute, tzinfo=CN).timestamp()

        self.assertFalse(peak_window(cn(13, 9), cn(13, 17)))  # Sunday
        self.assertTrue(peak_window(cn(14, 8, 59), cn(14, 9)))
        self.assertTrue(peak_window(cn(14, 11, 59), cn(14, 12)))
        self.assertFalse(peak_window(cn(14, 12), cn(14, 13, 59)))
        self.assertTrue(peak_window(cn(14, 13, 59), cn(14, 14)))
        self.assertFalse(peak_window(cn(14, 18), cn(14, 19)))
        offpeak = 2 * 30 + 100 * 70 + 400 * 50
        self.assertEqual(price(usage(), False), offpeak)
        self.assertEqual(price(usage()), offpeak * 2)
        self.ledger.hold(UNIT)
        self.ledger.close(UNIT, usage(), cn(14, 12), cn(14, 13))
        self.assertEqual(self.ledger.spent, 2 * offpeak)
        self.assertEqual(self.ledger.estimate, offpeak)
        self.assertEqual(self.ledger.available, MAX_COST - 2 * offpeak)
        receipt = json.loads((self.path / "ledger.json").read_text())
        self.assertEqual(
            receipt["tokens"], {"hit": 30, "miss": 70, "output": 50, "reasoning": 40}
        )
        self.assertEqual(receipt["outstanding_cny"], 0)

    def test_hard_limits(self):
        for cost, timeout in [(0, 1), (1, 0), (MAX_COST + 1, 10), (1, MAX_TIME + 1)]:
            with self.assertRaises(ValueError):
                Ledger(self.path, cost, timeout)
        with self.assertRaises(Stop):
            Ledger(self.path, timeout=119).offer(128, 2048)
        with self.assertRaises(Stop):
            self.ledger.offer(1_048_576, 2048)
        with self.assertRaises(Stop):
            self.ledger.hold(MAX_COST + 1)
        with self.assertRaises(Stop):
            self.ledger.offer(300, 2048, keep=MAX_COST)

    def test_outstanding_is_not_spendable(self):
        l = self.ledger
        l.hold(MAX_COST - 5_000_000)
        cap, reserve = l.offer(1024, 65536, keep=1_000_000)
        self.assertLess(cap, 65536)
        self.assertLessEqual(reserve, 4_000_000)
        l.hold(reserve)
        self.assertGreaterEqual(l.available, 1_000_000)
        with self.assertRaises(Stop):
            l.offer(256, 65536)

    def test_inconsistent_receipts(self):
        l = self.ledger
        l.hold(1000)
        for invalid in [
            dict(total_tokens=99),
            dict(prompt_cache_hit_tokens=-10),
            dict(completion_tokens=50.5),
        ]:
            with self.assertRaises(ValueError):
                l.close(1000, {**usage(), **invalid}, 0, 0)
        with self.assertRaises(Stop):
            l.close(1000, usage(), 0, 0)
        self.assertEqual((l.spent, l.held), (0, 1000))


class ModelTests(Offline):
    def fake(self, *outcomes):
        self.requests = []
        replies = iter(outcomes)

        def receive(request):
            self.assertEqual(request.url.path, "/chat/completions")
            self.assertGreater(self.ledger.held, 0)
            self.requests.append(request.content)
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply

        http = httpx.Client(transport=httpx.MockTransport(receive), trust_env=False)
        self.addCleanup(http.close)
        return Flash(self.ledger, http)

    def test_shared_ledger_and_raw_logs(self):
        model = self.fake(response(), response())
        for role in ["main", "review"]:
            message, reason = model.call(
                role, [{"role": "user", "content": "问题"}], []
            )
            self.assertEqual((message["content"], reason), ("ok", "stop"))
        self.assertEqual(self.ledger.calls, 2)
        self.assertEqual(self.ledger.spent, price(usage()) * 2)
        self.assertEqual(self.ledger.held, 0)
        raw = gzip.decompress(
            (self.path / "calls/001-main.request.json.gz").read_bytes()
        )
        self.assertEqual(raw, self.requests[0])
        self.assertEqual(digest(raw), self.events()[0]["sha256"])
        self.assertEqual(json.loads(raw)["model"], MODEL)
        self.assertEqual(json.loads(raw)["reasoning_effort"], "high")
        saved = gzip.decompress(
            (self.path / "calls/002-review.response.json.gz").read_bytes()
        )
        self.assertEqual(json.loads(saved)["usage"], usage())

    @patch("harness.model.time.sleep")
    def test_safe_retries_keep_same_body_and_bill_once(self, _sleep):
        model = self.fake(
            httpx.ConnectTimeout("no connection"), httpx.Response(429), response()
        )
        model.call("main", [], [])
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(len(set(self.requests)), 1)
        self.assertEqual((self.ledger.calls, self.ledger.held), (1, 0))
        self.assertEqual(self.ledger.spent, price(usage()))

    @patch("harness.model.time.sleep")
    def test_retry_exhaustion_releases_unspent_reservation(self, _sleep):
        model = self.fake(*[httpx.ConnectError("offline") for _ in range(4)])
        with self.assertRaises(Stop):
            model.call("main", [], [])
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(self.ledger.available, MAX_COST)

    def test_unknown_delivery_no_retry_no_refund(self):
        model = self.fake(httpx.ReadTimeout("response unavailable"))
        with self.assertRaises(Stop):
            model.call("main", [], [])
        self.assertEqual(len(self.requests), 1)
        self.assertGreater(self.ledger.held, 0)
        self.assertEqual(self.ledger.unknown, 1)
        self.assertEqual(self.ledger.available + self.ledger.held, MAX_COST)

    def test_rejected_request_releases_reservation(self):
        model = self.fake(httpx.Response(400))
        with self.assertRaises(Stop):
            model.call("main", [], [])
        self.assertEqual(self.ledger.available, MAX_COST)

    def test_server_error_and_bad_usage_retain_holds(self):
        model = self.fake(httpx.Response(503), response(usage={"total_tokens": 10}))
        for expected in (1, 2):
            before = self.ledger.held
            with self.assertRaises(Stop):
                model.call("main", [], [])
            self.assertGreater(self.ledger.held, before)
            self.assertEqual(self.ledger.unknown, expected)

    def test_wrong_model_is_charged_and_rejected(self):
        model = self.fake(response(model="different-model"))
        with self.assertRaises(Stop):
            model.call("main", [], [])
        self.assertEqual(self.ledger.spent, price(usage()))

    def test_missing_response_fields_cannot_be_reused(self):
        model = self.fake(response(model=None), response(choices=[{"message": {}}]))
        for expected in (1, 2):
            held = self.ledger.held
            with self.assertRaisesRegex(Stop, "invalid_receipt"):
                model.call("main", [], [])
            self.assertGreater(self.ledger.held, held)
            self.assertEqual(self.ledger.unknown, expected)

    def test_budget_prevents_transport(self):
        model = self.fake()
        self.ledger.hold(MAX_COST)
        with self.assertRaises(Stop):
            model.call("review", [], [])
        self.assertEqual(self.requests, [])


class FakeBox:
    """In-memory replica. Tests never instantiate a real container."""

    def __init__(self, image="fake-image", head="fake-head", *args, **kwargs):
        self.image, self.head = image, head
        self.active = False
        self.patch = b""
        self.probe = b""
        self.runs = []
        self.mutate = False
        self.reject = False

    def start(self):
        self.active = True
        return self

    def stop(self):
        self.active = False

    def reset(self, patch=b""):
        self.patch, self.probe = patch, b""

    def edit(self, path, old, new, expected=""):
        if path == "job.py":
            self.patch = PATCH
        else:
            self.probe = new.encode()
        return digest(new)

    def diff(self):
        return self.patch + self.probe

    def run(self, argv, timeout=20):
        self.runs.append((self.patch, self.probe, argv))
        if self.mutate:
            self.patch += b"unexpected writes"
        if argv[0] == "bash":
            return 0, "example context", ""
        if argv[0] == "pytest":
            return 0, "4 passed in 1.2s", ""
        if self.patch not in (PATCH, b"also-fixed") or self.reject:
            return 1, "", "AssertionError: mismatch"
        return 0, "HARNESS_PROBE_OK\n", ""


class ControlTests(Offline):
    def setUp(self):
        super().setUp()
        fake_box = patch("harness.checks.Box", FakeBox)
        fake_box.start()
        self.addCleanup(fake_box.stop)
        self.work = FakeBox()
        self.checks = Checks(self.work, self.ledger)

    def test_baseline_and_candidate_use_same_probe_then_replay(self):
        c = self.checks
        args = dict(
            argv=["python", "probe.py"],
            probe_path="probe.py",
            probe="assert value == 42\nprint('HARNESS_PROBE_OK')",
        )
        c.execute(PATCH, **args)
        self.assertEqual(c.records[-1]["comparison"], "fixed")
        self.assertEqual([x[0] for x in c.replica.runs], [b"", PATCH])
        self.assertEqual(c.replica.runs[0][1:], c.replica.runs[1][1:])
        self.assertEqual(c.seal(PATCH), (PATCH, "replayed"))
        self.assertEqual(self.work.diff(), b"")
        self.assertTrue(c.records[-1]["replay"])
        self.assertEqual((self.path / "verified.diff").read_bytes(), PATCH)

    def test_changed_plan_does_not_reuse_baseline(self):
        c = self.checks
        c.execute(b"", ARGV)
        c.execute(PATCH, ARGV)
        c.execute(PATCH, ["python", "-c", "assert value > 0"])
        self.assertEqual(len(c.baselines), 2)
        self.assertEqual(len(c.replica.runs), 4)

    def test_moving_test_invalidates_verification(self):
        self.checks.replica.mutate = True
        self.checks.execute(PATCH, ARGV)
        self.assertEqual(self.checks.records[-1]["status"], "unknown")
        self.assertFalse(self.checks.good(digest(PATCH)))

    def test_fallback_when_new_revision_fails(self):
        c = self.checks
        c.execute(PATCH, ARGV)
        c.execute(b"broken", ARGV)
        self.assertEqual(c.select(b"broken"), PATCH)

    def test_both_green_does_not_displace_discriminating_check(self):
        c = self.checks
        c.execute(PATCH, ARGV)
        c.execute(b"other", ["pytest", "-q"])
        self.assertEqual(c.records[-1]["comparison"], "unchanged")
        self.assertEqual(c.select(b"other"), PATCH)

    def test_replay_disagreement_is_visible(self):
        c = self.checks
        c.execute(PATCH, ARGV)
        c.replica.reject = True
        _, reason = c.seal(PATCH)
        self.assertEqual(reason, "replay_disagrees")
        self.assertFalse(c.good(digest(PATCH)))

    def test_new_regression_recovers_earlier_verified_revision(self):
        c = self.checks
        c.execute(PATCH, ARGV)
        c.execute(b"also-fixed", ARGV)
        self.assertEqual(c.select(b"also-fixed"), b"also-fixed")
        c.replica.reject = True
        c.execute(b"also-fixed", ["python", "-c", "assert value > 0"], compare=False)
        self.assertEqual(c.select(b"also-fixed"), PATCH)
        self.assertEqual((self.path / "verified.diff").read_bytes(), PATCH)

    def test_replay_falls_back_if_a_better_revision_remains(self):
        c = self.checks
        c.execute(PATCH, ARGV)
        c.execute(b"also-fixed", ARGV)
        c.replica.reject = True
        self.assertEqual(c.seal(b"also-fixed"), (PATCH, "restored_after_replay"))

    def test_probe_cannot_escape_checkout(self):
        for path in ["../x", "/tmp/x", ".git/x"]:
            with self.assertRaises(ValueError):
                self.checks.execute(PATCH, ARGV, probe_path=path, probe="pass")

    def test_signal_detection(self):
        self.assertFalse(
            issues(PATCH.decode(), [{"comparison": "fixed", "status": "pass"}])
        )
        self.assertFalse(issues("diff --git a/x.py b/x.py\n+return 2", []))
        self.assertTrue(issues('+flag.String("sample","","")', []))
        self.assertTrue(issues("+func NewWorker() {}", []))
        self.assertFalse(
            issues("+func NewWorker() {}", [{"comparison": "fixed", "status": "pass"}])
        )

    def test_single_writer_and_review_context(self):
        def command(value):
            return dict(
                id="sample",
                type="function",
                function=dict(name="bash", arguments=json.dumps({"command": value})),
            )

        replies = iter(
            [
                {"role": "assistant", "tool_calls": [command("change")]},
                {"role": "assistant", "content": "private note"},
                {"role": "assistant", "content": "NO_FINDINGS"},
            ]
        )
        calls = []

        class Scripted:
            def call(self, role, messages, tools, **limits):
                calls.append((role, deepcopy(messages), deepcopy(tools)))
                msg = next(replies)
                return msg, "tool_calls" if msg.get("tool_calls") else "stop"

        patch_data = PATCH + b"+def Public(): pass\n"

        def run(argv, timeout):
            if argv[-1] == "change":
                self.work.patch = patch_data
            return 0, "", ""

        self.work.run = run
        solver = Solver("public issue", self.work, self.ledger, Scripted())
        self.assertEqual(solver.run(), "finished")
        self.assertEqual(solver.patch, patch_data)
        self.assertTrue(solver.reviewed)
        self.assertEqual(solver.review_text, "NO_FINDINGS")
        self.assertEqual([r for r, _, _ in calls], ["main", "main", "review"])
        self.assertNotIn("private note", str(calls[-1][1]))
        self.assertIn("public issue", str(calls[-1][1]))
        self.assertEqual(calls[-1][2], [])
        self.assertEqual(
            (self.path / "checkpoints" / (digest(patch_data) + ".diff")).read_bytes(),
            patch_data,
        )

    def test_compact_preserves_issue_and_complete_recent_turns(self):
        s = Solver("the original issue", self.work, self.ledger, None)
        for n in range(8):
            s.history.extend(
                [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": str(n),
                                "function": {"name": "bash", "arguments": "{}"},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": str(n), "content": "x" * 50000},
                ]
            )
        s.compact()
        self.assertIn("the original issue", s.history[1]["content"])
        self.assertLess(len(s.history), 18)
        for i, m in enumerate(s.history):
            if m["role"] == "tool":
                self.assertEqual(
                    m["tool_call_id"], s.history[i - 1]["tool_calls"][0]["id"]
                )

    def test_truncated_edit_never_executes_and_continues_at_most_once(self):
        messages = []

        class Truncated:
            def call(self, role, history, tools, **kwargs):
                messages.append(deepcopy(history))
                return {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "truncated",
                            "function": {
                                "name": "bash",
                                "arguments": json.dumps({"command": "touch broken"}),
                            },
                        }
                    ],
                }, "length"

        solver = Solver("issue", self.work, self.ledger, Truncated())
        with self.assertRaisesRegex(Stop, "truncated"):
            solver.run()
        self.assertEqual(len(messages), 2)
        self.assertEqual(self.work.diff(), b"")
        self.assertEqual(messages[0][:2], messages[1][:2])
        self.assertNotIn("tool_calls", str(messages[1][-1]))
