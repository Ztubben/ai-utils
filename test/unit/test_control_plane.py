"""Contract tests for the protected control plane (#60).

A target repository declares the paths that govern Ralph's own review gate --
review workflows, prompts, schemas, configuration, override policy. A change
touching them always requires a native human approval before it can merge or be
parked for the bench, whatever the Story's type. The mechanism must not be able
to approve changes to itself.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_config  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_wait  # noqa: E402

HEAD = "9f1c2d3e4b5a60718293a4b5c6d7e8f90a1b2c3d"
RALPH = os.path.join(REPO_ROOT, "bin", "ralph")


def story(number=60, type_="afk"):
    body = ("## Acceptance Criteria\n\n- [ ] protected paths need a human\n\n"
            "Parent: None\nDepends on: None\n")
    if type_ == "hil":
        body += "\n## Bench Test Procedure\n- poke it\n"
    return {"number": number, "title": "Control plane", "body": body,
            "state": "OPEN",
            "labels": [{"name": "state:in-review"}, {"name": "type:" + type_},
                       {"name": "prio:1"}]}


def pull_request(head=HEAD):
    return {"number": 70, "headRefOid": head, "baseRefOid": "b" * 40,
            "state": "OPEN", "body": ralph_review.MANAGED_PR_MARKER,
            "reviews": [], "comments": [],
            "statusCheckRollup": [
                {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "ralph/model-review", "state": "SUCCESS"}]}


def human_approval(head=HEAD):
    return [{"body": ralph_review.arbitration_record(
        {"review": "R-1", "decision": "APPROVED", "reviewer": "carl",
         "head": head, "overrode": []})}]


class ACarriedProtectedApproval(unittest.TestCase):
    """A base update keeps an approval of the protected part alone (#168)."""

    def gate(self, compared, protected, approved="0" * 40, pr=None,
             approvals=human_approval("0" * 40)):
        record = ralph_review.base_update_record(
            {"head": HEAD, "from": "0" * 40, "protected_approval": approved,
             "protected": compared})
        return ralph_review_complete.gate_for(
            pr or pull_request(), list(approvals) + [{"body": record}],
            protected=protected, required=("test",))

    def test_it_lifts_the_hold_for_the_paths_it_compared(self):
        gate = self.gate(["prompts/a.md"], ["prompts/a.md"])
        self.assertTrue(gate.ok, gate.errors)

    def test_a_record_alone_never_proves_that_a_human_approved(self):
        requested = {"body": ralph_review.arbitration_record(
            {"review": "PRR_0", "decision": "CHANGES_REQUESTED",
             "reviewer": "carl", "head": "0" * 40, "overrode": []})}
        for approvals in ([], human_approval("1" * 40), [requested]):
            with self.subTest(approvals):
                gate = self.gate(["prompts/a.md"], ["prompts/a.md"],
                                 approvals=approvals)
                self.assertFalse(gate.ok)
                self.assertTrue(gate.held_for_human)

    def test_any_other_protected_path_still_needs_a_human(self):
        gate = self.gate(["prompts/a.md"], ["prompts/a.md", "prompts/b.md"])
        self.assertTrue(gate.held_for_human)

    def test_a_record_without_an_approval_lifts_nothing(self):
        gate = self.gate(["prompts/a.md"], ["prompts/a.md"], approved=None)
        self.assertTrue(gate.held_for_human)

    def test_it_never_stands_in_for_the_review(self):
        unreviewed = pull_request()
        unreviewed["statusCheckRollup"].pop()
        gate = self.gate(["prompts/a.md"], ["prompts/a.md"], pr=unreviewed)
        self.assertFalse(gate.ok or gate.review_ok)


class AResolvedConflictInAProtectedPath(unittest.TestCase):
    """A model resolved it, so a human approves that resolution (#219)."""

    OLD, MERGE = "0" * 40, "d" * 40

    def resolution(self, head=HEAD, from_=OLD, protected=("prompts/a.md",)):
        return {"head": head, "from": from_, "base": "b" * 40, "review": None,
                "approval": None, "protected_approval": self.OLD,
                "protected": ["schema/x.json"],
                "conflict": {
                    "merge": self.MERGE, "protected": list(protected),
                    "paths": ["prompts/a.md", "src/b.py"], "summary": "s",
                    "resolutions": [
                        {"path": path, "story_intent": "story of " + path,
                         "base_intent": "base of " + path, "result": "kept"}
                        for path in ("prompts/a.md", "src/b.py")]}}

    def record(self, **fields):
        return [{"body": ralph_review.base_update_record(self.resolution(**fields))}]

    def gate(self, comments, protected=()):
        return ralph_review_complete.gate_for(
            pull_request(), comments, protected=protected, required=("test",))

    def test_it_is_held_even_when_the_head_shows_no_protected_change(self):
        # Taking the base's side leaves nothing of the path in the Story's diff.
        gate = self.gate(human_approval(self.OLD) + self.record())
        self.assertFalse(gate.ok)
        self.assertTrue(gate.held_for_human)
        self.assertEqual(gate.unapproved, [])

    def test_only_an_approval_of_the_resolved_head_settles_it(self):
        approved = human_approval(self.OLD) + self.record()
        self.assertTrue(self.gate(approved + human_approval()).ok)
        # Submitted while the agent ran, so recorded on the head it was about.
        self.assertTrue(self.gate(
            approved + human_approval(self.OLD)).held_for_human)

    def test_it_stays_owed_on_a_later_head(self):
        comments = self.record(head="e" * 40)
        self.assertTrue(self.gate(comments).held_for_human)
        self.assertTrue(self.gate(comments + human_approval("e" * 40)).ok)

    def test_a_conflict_elsewhere_keeps_the_earlier_approval(self):
        comments = human_approval(self.OLD) + self.record(protected=())
        gate = self.gate(comments, protected=["schema/x.json"])
        self.assertTrue(gate.ok, gate.errors)

    def test_the_request_shows_only_the_resolution_of_those_paths(self):
        plan = ralph_review_complete.hold_plan(
            story(), pull_request(), [], "someone", [self.resolution()],
            ["remerge CONFLICT ```"])
        self.assertTrue(plan.ok, plan.errors)
        notice = plan.commands[0][-1]
        for expected in ("story of prompts/a.md", "base of prompts/a.md",
                         self.MERGE, "\n````diff\nremerge CONFLICT"):
            self.assertIn(expected, notice)
        self.assertNotIn("src/b.py", notice)
        self.assertIn(ralph_review.NOTICE_MARKER, notice)

    def test_the_request_fits_in_one_comment(self):
        record = self.resolution()
        record["conflict"]["resolutions"][0]["result"] = "r" * 60000
        plan = ralph_review_complete.hold_plan(
            story(), pull_request(), [], "someone", [record] * 3, ["d" * 60000] * 3)
        self.assertLess(len(plan.commands[0][-1]), 65536)


class DeclaringTheControlPlane(unittest.TestCase):
    """AC: the config accepts protected patterns, validated by --check-config."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def config(self, extra=""):
        path = os.path.join(self.tmp.name, "ralph.yml")
        with open(path, "w") as fh:
            fh.write("version: 1\ngating:\n  - name: t\n    run: 'true'\n"
                     "notify:\n  github: someone\n" + extra)
        return path

    def test_a_declared_control_plane_validates(self):
        result = ralph_config.load_and_validate(self.config(
            "control_plane:\n  protected:\n    - prompts/**\n"
            "    - schema/*.json\n"))

        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.config["control_plane"]["protected"],
                         ["prompts/**", "schema/*.json"])

    def test_a_repository_that_declares_nothing_protects_nothing(self):
        result = ralph_config.load_and_validate(self.config())

        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.config["control_plane"]["protected"], [])

    def test_a_pattern_escaping_the_repository_is_refused(self):
        result = ralph_config.load_and_validate(self.config(
            "control_plane:\n  protected:\n    - ../elsewhere/**\n"))

        self.assertFalse(result.ok)
        self.assertIn("control_plane/protected/0", " ".join(result.errors))

    def test_an_absolute_pattern_is_refused(self):
        result = ralph_config.load_and_validate(self.config(
            "control_plane:\n  protected:\n    - /etc/**\n"))

        self.assertFalse(result.ok)
        self.assertIn("control_plane/protected/0", " ".join(result.errors))

    def test_an_unknown_control_plane_key_is_refused(self):
        result = ralph_config.load_and_validate(self.config(
            "control_plane:\n  categories:\n    - review\n"))

        self.assertFalse(result.ok)

    def test_the_cli_reports_it(self):
        proc = subprocess.run(
            [RALPH, "--check-config", self.config(
                "control_plane:\n  protected:\n    - prompts/**\n")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertIn("prompts/**", proc.stdout.decode())


class MatchingAProtectedPath(unittest.TestCase):
    def matched(self, changed, patterns):
        return ralph_review_complete.protected_paths(changed, patterns)

    def test_a_glob_matches_anywhere_beneath_it(self):
        self.assertEqual(
            self.matched(["prompts/review.v1.md", "lib/thing.py"],
                         ["prompts/**"]),
            ["prompts/review.v1.md"])

    def test_a_bare_directory_protects_everything_under_it(self):
        self.assertEqual(
            self.matched(["schema/review.schema.json"], ["schema"]),
            ["schema/review.schema.json"])

    def test_an_exact_file_is_its_own_pattern(self):
        self.assertEqual(self.matched([".ralph.yml"], [".ralph.yml"]),
                         [".ralph.yml"])

    def test_an_unprotected_change_matches_nothing(self):
        self.assertEqual(self.matched(["lib/thing.py"], ["prompts/**"]), [])

    def test_no_declared_patterns_protect_nothing(self):
        self.assertEqual(self.matched(["prompts/review.v1.md"], []), [])


class TheGateOverAProtectedPath(unittest.TestCase):
    def gate(self, comments=None, protected=("prompts/review.v1.md",)):
        return ralph_review_complete.gate_for(
            pull_request(), comments or [], protected=protected,
            required=("test",))

    def test_an_approving_model_review_alone_does_not_open_it(self):
        # AC: the mechanism can never approve changes to itself.
        gate = self.gate()

        self.assertFalse(gate.ok)
        self.assertTrue(gate.held_for_human)
        self.assertIn("prompts/review.v1.md", " ".join(gate.errors))

    def test_a_human_approval_opens_it(self):
        gate = self.gate(comments=human_approval())

        self.assertTrue(gate.ok, gate.errors)
        self.assertFalse(gate.held_for_human)

    def test_an_unprotected_change_needs_no_human(self):
        gate = self.gate(protected=())

        self.assertTrue(gate.ok, gate.errors)

    def test_a_hold_needs_everything_else_to_be_ready_first(self):
        # Telling the human "over to you" before CI has even finished would ask
        # them to approve something nobody has checked yet.
        red = dict(pull_request(), statusCheckRollup=[
            {"name": "test", "status": "IN_PROGRESS", "conclusion": None},
            {"context": "ralph/model-review", "state": "SUCCESS"}])

        gate = ralph_review_complete.gate_for(
            red, [], protected=("prompts/review.v1.md",),
            required=("test",))

        self.assertFalse(gate.ok)
        self.assertFalse(gate.held_for_human)


class CompletionOverAProtectedPath(unittest.TestCase):
    def plan(self, type_="afk", comments=None,
             protected=("prompts/review.v1.md",)):
        return ralph_review_complete.completion_plan(
            story(type_=type_), pull_request(), comments or [],
            protected=protected, required=("test",))

    def test_an_afk_story_is_not_merged_on_a_model_review_alone(self):
        plan = self.plan()

        self.assertFalse(plan.ok)
        self.assertEqual(plan.commands, [])
        self.assertIn("human approval", " ".join(plan.errors))

    def test_a_hil_story_is_not_parked_on_a_model_review_alone(self):
        plan = self.plan(type_="hil")

        self.assertFalse(plan.ok)
        self.assertEqual(plan.commands, [])

    def test_a_human_approval_lets_either_type_through(self):
        for type_ in ("afk", "hil"):
            plan = self.plan(type_=type_, comments=human_approval())
            self.assertTrue(plan.ok, (type_, plan.errors))


class TellingTheHumanWhy(unittest.TestCase):
    """AC: the pull request states why human approval is required."""

    def plan(self, protected=("prompts/review.v1.md", "schema/review.schema.json")):
        return ralph_review_complete.hold_plan(
            story(), pull_request(), protected, handle="someone")

    def test_it_names_the_protected_paths_and_asks_the_configured_human(self):
        plan = self.plan()

        self.assertTrue(plan.ok, plan.errors)
        flat = [" ".join(c) for c in plan.commands]
        notice = next(c for c in flat if c.startswith("gh pr comment"))
        self.assertIn("prompts/review.v1.md", notice)
        self.assertIn("schema/review.schema.json", notice)
        self.assertIn("control plane", notice.lower())
        self.assertTrue(any("--add-reviewer someone" in c for c in flat), flat)

    def test_it_records_the_hold_so_the_notice_is_posted_once_per_head(self):
        flat = [" ".join(c) for c in self.plan().commands]

        record = next(c for c in flat if "ralph-control-plane-hold:v1" in c)
        self.assertIn(HEAD, record)
        self.assertTrue(ralph_review.control_plane_held(
            [{"body": record.split("--body ", 1)[1]}], HEAD))

    def test_a_hold_recorded_for_another_head_does_not_count(self):
        flat = [" ".join(c) for c in self.plan().commands]
        record = next(c for c in flat if "ralph-control-plane-hold:v1" in c)

        self.assertFalse(ralph_review.control_plane_held(
            [{"body": record.split("--body ", 1)[1]}], "0" * 40))

    def test_it_never_blocks_or_closes_the_story(self):
        flat = " ".join(" ".join(c) for c in self.plan().commands)

        self.assertNotIn("state:blocked", flat)
        self.assertNotIn("issue close", flat)


class TheReviewWindowOverAProtectedPath(unittest.TestCase):
    """The negotiation is over, but the Story is not: it waits on a person."""

    def step(self, comments=None, protected=("prompts/review.v1.md",)):
        return ralph_review_wait.next_step(
            pull_request(), comments or [], max_rounds=2, protected=protected,
            required=("test",))

    def test_a_ready_protected_change_asks_the_human_instead_of_completing(self):
        self.assertEqual(self.step(), ralph_review_wait.HOLD)

    def test_the_notice_is_asked_for_once_and_then_the_head_is_held(self):
        held = [{"body": ralph_review.control_plane_hold_record(
            HEAD, ["prompts/review.v1.md"])}]

        self.assertEqual(self.step(comments=held), ralph_review_wait.HELD)

    def test_the_human_approval_completes_it(self):
        self.assertEqual(self.step(comments=human_approval()),
                         ralph_review_wait.COMPLETE)

    def test_an_unprotected_change_completes_without_a_human(self):
        self.assertEqual(self.step(protected=()),
                         ralph_review_wait.COMPLETE)


class TheWaitEndsOnAHold(unittest.TestCase):
    """A person answers in hours or days: no window is polled out for one (#195)."""

    OLD_HEAD = "1" * 40

    def setUp(self):
        self.clock = 0.0
        self.sleeps = []
        self.acts = []
        self.comments = []
        self.pr = pull_request()
        self.verdict = (True, [], False)

    def hold_record(self, head=HEAD):
        return {"body": ralph_review.control_plane_hold_record(
            head, ["prompts/review.v1.md"])}

    def act(self, step, pull_request_):
        self.acts.append(step)
        if step == ralph_review_wait.HOLD and self.verdict[0]:
            self.comments.append(self.hold_record(pull_request_["headRefOid"]))
        return self.verdict

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.clock += seconds

    def await_(self, sleep=None):
        return ralph_review_wait.await_review(
            ralph_review_wait.WaitPolicy(window_seconds=100, first_poll=30,
                                         max_rounds=2),
            fetch=lambda: self.pr, act=self.act, sleep=sleep or self.sleep,
            now=lambda: self.clock, read_comments=lambda: self.comments,
            read_protected=lambda pr: ("prompts/review.v1.md",),
            required=("test",))

    def test_posting_the_notice_ends_the_wait(self):
        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.HELD)
        self.assertEqual(self.acts, [ralph_review_wait.HOLD])
        self.assertEqual((result.polls, result.invocations), (1, 0))
        self.assertEqual(self.sleeps, [])

    def test_a_notice_already_on_the_head_ends_the_wait_after_one_read(self):
        self.comments = [self.hold_record()]

        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.HELD)
        self.assertEqual(self.acts, [])
        self.assertEqual((result.polls, result.invocations), (1, 0))
        self.assertEqual(self.sleeps, [])

    def test_a_notice_that_could_not_be_posted_is_a_failed_step(self):
        self.verdict = (False, ["gh refused the comment"], False)

        self.assertEqual(self.await_().kind, ralph_review_wait.FAILED)

    def test_a_new_head_owing_ci_gets_the_bounded_window_again(self):
        self.comments = [self.hold_record(self.OLD_HEAD)]
        self.pr["statusCheckRollup"][0] = {"name": "test",
                                           "status": "IN_PROGRESS"}
        self.pr["reviews"] = [{"body": ralph_review.review_marker(HEAD)}]

        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.EXPIRED)
        self.assertEqual(self.acts, [])
        self.assertEqual(sum(self.sleeps), 100)

    def test_a_new_head_is_held_with_a_fresh_notice_once_it_is_ready(self):
        self.comments = [self.hold_record(self.OLD_HEAD)]
        self.pr["statusCheckRollup"][0] = {"name": "test",
                                           "status": "IN_PROGRESS"}
        self.pr["reviews"] = [{"body": ralph_review.review_marker(HEAD)}]

        def ci_finishes(seconds):
            self.sleep(seconds)
            self.pr = pull_request()

        result = self.await_(sleep=ci_finishes)

        self.assertEqual(result.kind, ralph_review_wait.HELD)
        self.assertEqual(self.acts, [ralph_review_wait.HOLD])
        self.assertTrue(ralph_review.control_plane_held(self.comments, HEAD))


if __name__ == "__main__":
    unittest.main()
