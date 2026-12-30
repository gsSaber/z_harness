"""A proposed spelling needs independent evidence for the named choice."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from harness.agent import Solver
from harness.contract import contrast, original_lines, public_choice
from harness.ledger import Ledger
from tests.test_bash import RecordingModel, SessionBox, action
from tests.test_control import FakeBox

ISSUE = 'Add a "dry run" mode next to --sync-full.'
GUIDE = "docs/usage.md:12: Select the sync mode with `--sync-<mode>`."
REGISTER = 'cmd/root.go:28: flag.String("sync-full", "", "Full sync target")'
CALL = 'cmd/root_test.go:35: run("--sync-full", "dest")'


class ChoiceEvidenceTests(TestCase):
    def test_go_registration_supplies_public_spelling(self):
        choice = public_choice(ISSUE, [GUIDE, REGISTER])
        self.assertIsNotNone(choice)
        self.assertEqual(choice.name, "--sync-dry-run")
        self.assertEqual(choice.example, "--sync-full")

    def test_python_strategy_with_brace_template(self):
        choice = public_choice(
            'Add a "lossless" strategy alongside --format-fast.',
            [
                "docs/formats.rst:5: Use ``--format-{strategy}`` for conversions.",
                'cli.py:19: parser.add_argument("--format-fast", action="store_true")',
            ],
        )
        self.assertIsNotNone(choice)
        self.assertEqual(choice.name, "--format-lossless")
        self.assertEqual(choice.example, "--format-fast")

    def test_invocation_cannot_replace_template_or_registration(self):
        self.assertIsNone(
            public_choice(
                ISSUE, [GUIDE, REGISTER.replace("flag.String", "// flag.String")]
            )
        )
        for missing in (GUIDE, REGISTER):
            with self.subTest(missing=missing):
                rows = [line for line in (GUIDE, REGISTER, CALL) if line != missing]
                self.assertIsNone(public_choice(ISSUE, rows))

    def test_bug_report_and_unnamed_option_do_not_imply_new_spelling(self):
        for issue in (
            'Fix --sync-full printing "dry run" after a successful write.',
            "Add another mode next to --sync-full.",
        ):
            with self.subTest(issue=issue):
                self.assertIsNone(public_choice(issue, [GUIDE, REGISTER]))

    def test_unrelated_template_is_not_a_naming_convention(self):
        other = "docs/color.md:8: Select a color mode using `--color-<mode>`."
        self.assertIsNone(public_choice(ISSUE, [other, REGISTER, CALL]))

    def test_first_four_preserve_family_evidence_despite_unrelated_flag(self):
        sibling = 'cmd/root.go:29: flag.String("sync-delta", "", "Sync changes")'
        family = [GUIDE, REGISTER, sibling, CALL]
        source = [
            'cmd/root.go:9: flag.Bool("quiet", false, "Disable progress")',
            'cmd/root_test.go:15: run("--quiet")',
            "cmd/options.go:22: if quiet { return }",
            "docs/output.md:3: Pass --quiet to hide progress.",
            *family,
        ]

        def read(argv, timeout):
            term = argv[-2]
            matches = [s for s in source if term in s.split(":", 2)[2]]
            return 0, "\n".join(matches), ""

        rows = original_lines(read, "Keep --quiet working. " + ISSUE)
        self.assertCountEqual(rows[:4], family)
        self.assertLessEqual(set(rows), set(source))


class PublicExperimentTests(TestCase):
    """The selector is a hypothesis. A test pass is still decided by Checks."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = SessionBox()
        fake = patch("harness.checks.Box", FakeBox)
        fake.start()
        self.addCleanup(fake.stop)
        self.s = Solver(ISSUE, self.box, Ledger(Path(tmp.name)), None)
        self.choice = self.s.choice = public_choice(ISSUE, [GUIDE, REGISTER, CALL])
        self.s.reviewed = True
        self.diff = b"diff --git a/src/command.go b/src/command.go\n"
        self.option = self.diff + b'+flag.Bool("sync-dry-run", false, "Preview")\n'
        self.probe = 'assert invoke("--sync-full") != invoke("--sync-dry-run")'
        self.case = {
            "input": "sync --sync-full with one pending write",
            "contrast": "sync --sync-dry-run on that fixture",
            "observable": "pending writes committed",
            "alternatives": [
                {
                    "reading": "new opt-in mode",
                    "prediction": "the contrast previews pending writes",
                    "evidence": ["Select the sync mode with `--sync-<mode>`"],
                },
                {
                    "reading": "existing mode also previews",
                    "prediction": "no difference between calls",
                    "evidence": ['Add a "dry run" mode'],
                },
            ],
        }

    def proposal(self, obj):
        return contrast(json.dumps(obj), ISSUE, [GUIDE, REGISTER, CALL])

    def test_new_control_must_be_exercised_and_cited(self):
        self.assertTrue(self.proposal(self.case))
        self.assertFalse(
            self.proposal({**self.case, "contrast": "sync --sync-full --sync-dry-run"})
        )
        self.assertFalse(
            self.proposal({**self.case, "contrast": "sync --sync-full with two writes"})
        )
        self.assertFalse(
            self.proposal({**self.case, "contrast": "sync --sync-dry-run-all"})
        )
        self.case["alternatives"][0]["evidence"] = ["next to --sync-full"]
        self.assertFalse(self.proposal(self.case))

    def test_prediction_or_source_cosmetics_are_not_diversity(self):
        a, b = self.case["alternatives"]
        b["prediction"] = a["prediction"].upper() + "!"
        self.assertFalse(self.proposal(self.case))
        b["prediction"] = "reject the call"
        b["evidence"] = a["evidence"]
        self.assertFalse(self.proposal(self.case))

    def test_only_production_additions_can_count_as_registration(self):
        self.assertTrue(self.choice.in_patch(self.option.decode()))
        for candidate in (
            self.option.replace(b"command.go", b"command_test.go"),
            self.option.replace(b"command.go", b"README.md"),
            self.option.replace(b"+flag", b"-flag"),
            self.option.replace(b"+flag", b"+// flag"),
            self.diff
            + b'+parser.add_argument("--sync-full", help="try --sync-dry-run")',
            self.option.replace(b"sync-dry-run", b"sync-dry-run-other"),
        ):
            self.assertFalse(self.choice.in_patch(candidate.decode()))

    def test_old_green_suite_does_not_hide_missing_entry(self):
        self.s.patch = self.diff + b"+return preview(items)\n"
        self.s.checks.observe(self.s.patch, ["pytest"], "55 passed in 1s", "", 0, 1)
        self.assertIn("--sync-dry-run", self.s.guide())
        note = self.s.follow_up()
        self.assertIn("No added production registration", note)
        self.assertIn("--sync-dry-run", note)
        self.assertIn("cmd/root.go", note)
        self.assertEqual(self.s.follow_up(), "")

    def test_help_comments_and_prints_cannot_discharge_check(self):
        self.assertTrue(self.choice.in_probe(self.probe))
        self.assertTrue(
            self.choice.in_probe(
                'old = run("--sync-full")\nnew = run("--sync-dry-run")\nassert old != new'
            )
        )
        self.assertFalse(
            self.choice.in_probe(
                'def unused():\n    run("--sync-full")\n    run("--sync-dry-run")\nassert get_version() == 2'
            )
        )
        self.assertFalse(
            self.choice.in_probe(
                'args.append("--sync-full")\nargs.append("--sync-dry-run")\nassert run(args[0])'
            )
        )
        for src in (
            'assert invoke("--help")  # --sync-full --sync-dry-run',
            'print("--sync-full","--sync-dry-run"); assert True',
            'assert invoke("--sync-full", "--sync-dry-run", "--help")',
            'assert invoke("--sync-full", "--sync-dry-run")',
            'assert invoke("--sync-full")',
            "assert False; bad %",
        ):
            self.assertFalse(self.choice.in_probe(src))

    def test_only_current_paired_probe_suppresses_feedback(self):
        self.s.patch = self.option
        args = ["python", "-c", self.probe]
        self.s.checks.observe(b"", args, "", "AssertionError", 1, 1)
        self.s.checks.observe(self.option, args, "", "", 0, 1)
        self.assertFalse(self.s.choice_gap())
        self.s.patch += b"+dispatch()\n"
        self.assertIn("no recorded", self.s.choice_gap())

    def test_selector_not_inferred_from_ambiguous_or_negative_request(self):
        for issue in (
            'Do not add a "dry run" mode next to --sync-full.',
            'Add a "dry run" mode. Add a "quick" mode next to --sync-full.',
            'Add a "dry run" mode next to --remote-full.',
        ):
            self.assertIsNone(public_choice(issue, [GUIDE, REGISTER]))
        self.assertIsNone(
            public_choice(
                ISSUE,
                [
                    GUIDE,
                    REGISTER,
                    'cmd/root.go:34: flag.Bool("sync-dry-run", false,"x")',
                ],
            )
        )

    def test_config_registry_can_have_a_dotted_family(self):
        choice = public_choice(
            'Support a "stream" backend alongside storage.local.',
            [
                "docs/usage.rst:4: Choose storage.<backend>.",
                'config/loader.py:8: register("storage.local", Local)',
            ],
        )
        self.assertEqual(choice.name, "storage.stream")

    def test_shared_old_selector_rejected_even_with_different_outcomes(self):
        self.case.update(
            input="--sync-full with a single record",
            contrast="--sync-full with several records",
        )
        self.assertFalse(self.proposal(self.case))

    def test_rejected_pair_still_gets_one_grounded_repair_opportunity(self):
        case = {**self.case, "contrast": "--sync-full with a different payload"}
        model = RecordingModel(
            json.dumps(case),
            [action("read")],
            [action("write")],
            "done",
            "not supported",
        )
        run = self.box.run

        def scripted(argv, timeout):
            if argv[:2] == ["bash", "--noprofile"]:
                return 0, f"{GUIDE}\n{REGISTER}\n{CALL}", ""
            return run(argv, timeout)

        self.box.run = scripted
        s = Solver(ISSUE, self.box, self.s.l, model)
        self.assertEqual(s.run(), "finished")
        self.assertFalse(s.contract)
        self.assertIn("--sync-dry-run", model.calls[2][1][-1]["content"])
        self.assertIn(
            "No added production registration", model.calls[-1][1][-1]["content"]
        )
        self.assertEqual([t[0] for t in model.calls], ["review"] + ["main"] * 4)
        self.assertEqual(
            [a[-1] for a in self.box.runs if a[1] == "-o"], ["read", "write"]
        )

    def test_changed_entry_without_effect_requires_recheck(self):
        self.s.patch = self.option
        self.s.checks.observe(self.option, ["pytest"], "8 passed in 1s", "", 0, 1)
        note = self.s.follow_up()
        self.assertIn("downstream result", note)
        self.assertIn("--sync-dry-run", note)
        self.assertIn("--sync-full", note)
        self.assertEqual(self.s.follow_up(), "")
