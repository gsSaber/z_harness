"""No keys, external service or real model charges."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from harness.agent import Solver
from harness.ledger import UNIT, Ledger, Stop, digest
from harness.model import Flash
from harness.rerank import MAX_OUTPUT, SearchRanker, candidates, render, selection
from harness.sandbox import thin
from tests.test_bash import RecordingModel, SessionBox, action
from tests.test_control import PATCH, response

COMMAND = "cd /testbed && git grep -n 'module\\|client' | head -80"


def sample(n=40, files=5):
    return "".join(
        f"pkg/{i % files}.go:{i + 1}:func worker{i}() {{}}\n" for i in range(n)
    )


class SelectionTest(unittest.TestCase):
    def test_recognize_only_clean_searches(self):
        for command in (
            COMMAND,
            "grep -nr timeout src",
            'rg -n "foo|bar" .',
            "grep -n name . | head -n 60",
        ):
            self.assertEqual(candidates(command, sample()), list(range(40)))
        for command in (
            "pytest -q | grep FAILED",
            "cat names",
            "rg -n ok; echo foo",
            "git grep ok && git grep next",
            "grep x | sort",
            "rg x > out",
            'grep "$(echo test)"',
            "grep a\nrg b",
            'rg "unterminated',
            "grep x | head; pwd",
        ):
            self.assertFalse(candidates(command, sample()), command)
        for data in (
            sample(23),
            sample(files=2),
            sample() + "FAIL\n",
            sample() + "other.py-3-context\n",
            sample() + "../unsafe:3:x\n",
            sample() + "\x1b[36mfile:1:code\n",
        ):
            self.assertFalse(candidates(COMMAND, data))

    def test_diverse_candidates_and_stable_remainder(self):
        raw = sample(150, 1) + "lib/a.py:7:A\nlib/b.py:9:B\n"
        pool = candidates(COMMAND, raw)
        self.assertEqual(len(set(pool)), 80)
        self.assertIn(150, pool)
        self.assertIn(151, pool)
        # No added source text, no dropped or repeated lines when output fits.
        lines = raw.splitlines()
        shown = render(raw, [150, 20]).splitlines()[1:]
        self.assertEqual(
            shown,
            [lines[150], lines[20]]
            + [s for j, s in enumerate(lines) if j not in (20, 150)],
        )

    def test_large_dump_can_recover_invisible_line(self):
        raw = sample(250, 125)
        raw = raw.replace("func worker", "_" * 30 + "func worker")
        pool = candidates(COMMAND, raw)
        self.assertGreater(len(raw), MAX_OUTPUT)
        line = next(i for i in pool if raw.splitlines()[i] not in thin(raw, MAX_OUTPUT))
        shown = render(raw, [line])
        self.assertEqual(shown.splitlines()[1], raw.splitlines()[line])
        self.assertLess(len(shown), MAX_OUTPUT + 100)

    def test_reject_untrusted_responses(self):
        for content in (
            "null",
            "[]",
            "order=1",
            '{"order":[0]}',
            '{"order":[true]}',
            '{"order":[1.5]}',
            '{"order":["1"]}',
            '{"order":[1,1]}',
            '{"order":[1,2,3,4,5,6,7]}',
            '{"order":[2],"text":"fake line"}',
            '{"order":[41]}',
        ):
            self.assertEqual(selection({"content": content}, "stop", 40), [])
        msg = {"content": '{"order":[1]}'}
        self.assertFalse(selection(msg, "length", 40))
        self.assertFalse(selection(dict(msg, tool_calls=[{}]), "stop", 40))
        self.assertEqual(selection(msg, "stop", 40), [1])


class RankerTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.ledger = Ledger(self.folder)

    def show(self, model, enabled=True):
        return SearchRanker(enabled).show(
            COMMAND, sample(), "worker", digest(b""), self.ledger, model
        )

    def test_one_call_and_no_model_generated_source(self):
        class Work(SessionBox):
            def run(self, argv, timeout):
                self.runs.append(argv)
                if argv[-1] == "write":
                    self.patch = PATCH
                return 0, sample(), "note"

        m = RecordingModel(
            [action(COMMAND), action(COMMAND)],
            '{"order":[12,4]}',
            [action("write")],
            "done",
        )
        s = Solver("Find public worker", Work(), self.ledger, m)
        self.assertEqual(s.run(), "finished")
        self.assertEqual([x[0] for x in m.calls], ["main", "rerank", "main", "main"])
        self.assertEqual(m.calls[1][2], [])
        payload = json.loads(m.calls[1][1][1]["content"])
        self.assertEqual(payload["hits"], sample().splitlines())
        self.assertEqual(payload["command"], COMMAND)
        self.assertEqual(payload["issue"], s.issue)
        observations = [m["content"] for m in m.calls[2][1] if m["role"] == "tool"]
        self.assertEqual(
            observations[0].splitlines()[2:4],
            [sample().splitlines()[11], sample().splitlines()[3]],
        )
        self.assertNotIn('{"order":', observations[0])
        self.assertTrue(observations[1].startswith("Exit 0\n" + sample()))
        self.assertTrue(all("STDERR\nnote" in x for x in observations))
        self.assertEqual(len(s.work.runs), 3)
        self.assertTrue(
            all(
                [t["function"]["name"] for t in ts] == ["bash"]
                for r, _, ts in m.calls
                if r == "main"
            )
        )

    def test_no_calls_after_edit_or_on_failures(self):
        class Work(SessionBox):
            def run(self, argv, timeout):
                if argv[-1] == "write":
                    self.patch = PATCH
                return (141 if not self.patch else 0), sample(), ""

        m = RecordingModel([action(COMMAND), action("write"), action(COMMAND)], "done")
        s = Solver("Test", Work(), self.ledger, m)
        self.assertEqual(s.run(), "finished")
        self.assertEqual([x[0] for x in m.calls], ["main", "main"])
        self.assertFalse(s.search.pending)

    def test_budget_time_and_off(self):
        m = RecordingModel()
        self.assertEqual(self.show(m, False), sample())
        self.ledger.spent = 2 * UNIT
        self.assertEqual(self.show(m), sample())
        self.ledger.spent = 0
        self.ledger.deadline = self.ledger.start + 280
        self.assertEqual(self.show(m), sample())
        self.assertEqual(m.calls, [])

    def transport(self, reply):
        self.sent = []

        def send(r):
            body = json.loads(r.content)
            self.sent.append(body)
            self.assertEqual(body["model"], "deepseek-flash")
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertEqual(body["max_tokens"], 512)
            self.assertNotIn("tools", body)
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertLessEqual(self.ledger.held, 8_000_000)
            if isinstance(reply, Exception):
                raise reply
            return reply

        http = httpx.Client(transport=httpx.MockTransport(send), trust_env=False)
        self.addCleanup(http.close)
        return Flash(self.ledger, http)

    def test_paid_response_contract_via_mock(self):
        m = self.transport(
            response(
                choices=[
                    dict(
                        finish_reason="stop",
                        message={"role": "assistant", "content": '{"order":[39]}'},
                    )
                ]
            )
        )
        self.assertEqual(self.show(m).splitlines()[1], sample().splitlines()[38])
        self.assertEqual(self.ledger.calls, 1)
        self.assertGreater(self.ledger.spent, 0)
        self.assertEqual(self.ledger.held, 0)

    def test_invalid_order_charged_but_falls_back(self):
        self.assertEqual(self.show(self.transport(response())), sample())
        self.assertGreater(self.ledger.spent, 0)
        self.assertEqual(len(self.sent), 1)

    def test_no_automatic_retry_on_optional_failure(self):
        for failure in (
            httpx.ReadTimeout("unknown"),
            httpx.ConnectError("offline"),
            httpx.Response(429),
            httpx.Response(503),
            httpx.Response(200, content=b"bad"),
        ):
            with self.subTest(failure=failure):
                with TemporaryDirectory() as d:
                    self.ledger = Ledger(Path(d))
                    self.assertEqual(self.show(self.transport(failure)), sample())
                    self.assertEqual(len(self.sent), 1)
                    self.assertEqual(
                        bool(self.ledger.held),
                        isinstance(failure, httpx.ReadTimeout)
                        or getattr(failure, "status_code", None) in (200, 503),
                    )

    def test_hard_budget_guard_cannot_be_bypassed(self):
        m = self.transport(response())
        with self.assertRaisesRegex(Stop, "budget"):
            m.call(
                "rerank",
                [{"role": "user", "content": "X" * 50000}],
                [],
                desired=512,
                keep=UNIT,
            )
        self.assertFalse(self.sent)
        self.assertEqual(self.ledger.spent + self.ledger.held, 0)
