"""Contract tests for bounded in-tick review waiting (#54).

Waiting is the orchestration process's job, not a model's: the tick holds its
lock, polls durable GitHub state with backoff, launches an agent only when
there is work, and gives up on a bounded window with a Handoff. These tests
drive the clock and the fetches, so nothing here actually sleeps.
"""
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_claim  # noqa: E402
import ralph_config  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_wait  # noqa: E402

HEAD = "9f1c2d3e4b5a60718293a4b5c6d7e8f90a1b2c3d"
# The fakes forge a takeover with `git commit-tree`, which needs an identity. A
# CI runner has none, so the harness brings its own and ignores the developer's
# global config -- otherwise the takeover silently never happens there (#170).
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def pull_request(head=HEAD, reviews=None, state="OPEN"):
    return {"number": 70, "headRefOid": head, "baseRefOid": "b" * 40,
            "state": state, "body": ralph_review.MANAGED_PR_MARKER,
            "reviews": reviews or [], "comments": []}


class NextStep(unittest.TestCase):
    """What the tick may do right now, read off durable GitHub state alone."""

    def test_an_unreviewed_head_is_work_to_do(self):
        self.assertEqual(ralph_review_wait.next_step(pull_request()),
                         ralph_review_wait.REVIEW)

    def test_a_head_that_carries_its_review_is_waited_on_not_reviewed_again(self):
        reviewed = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}])
        self.assertEqual(ralph_review_wait.next_step(reviewed),
                         ralph_review_wait.WAIT)

    def test_there_is_nothing_to_wait_for_without_a_marked_pull_request(self):
        self.assertEqual(ralph_review_wait.next_step(None),
                         ralph_review_wait.GONE)
        human = dict(pull_request(), body="a human pull request")
        self.assertEqual(ralph_review_wait.next_step(human),
                         ralph_review_wait.GONE)

    def test_a_review_requesting_changes_is_answered_not_waited_on(self):
        reviewed = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}])
        record = ralph_review.result_record(
            {"head": HEAD, "round": 1, "verdict": "request_changes",
             "findings": [{"id": "F-1", "blocking": True}]})

        self.assertEqual(
            ralph_review_wait.next_step(reviewed, comments=[{"body": record}]),
            ralph_review_wait.RESPOND)

    def changes_requested(self, round_no=1):
        return {"body": ralph_review.result_record(
            {"head": HEAD, "round": round_no, "verdict": "request_changes",
             "findings": [{"id": "F-1", "blocking": True}]})}

    def answer(self, round_no=1):
        return {"body": ralph_review.response_record(
            {"head": HEAD, "round": round_no, "dispositions": []})}

    def test_an_answered_head_is_judged_again_rather_than_answered_twice(self):
        # A dispute answers the round without moving the head, so the same
        # commit goes back to a fresh reviewer to withdraw or uphold.
        reviewed = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}])

        self.assertEqual(
            ralph_review_wait.next_step(
                reviewed, comments=[self.changes_requested(), self.answer()]),
            ralph_review_wait.REVIEW)

    def test_the_upheld_finding_is_answered_again_not_re_reviewed(self):
        # Round two judged the same head and still requests changes: the ball
        # is back with the Implementation Agent, not the reviewer.
        twice = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)},
            {"body": ralph_review.review_marker(HEAD)}])

        self.assertEqual(
            ralph_review_wait.next_step(
                twice, comments=[self.changes_requested(), self.answer(),
                                 self.changes_requested(round_no=2)]),
            ralph_review_wait.RESPOND)

    def stamps(self, count):
        return pull_request(reviews=[{"body": ralph_review.review_marker(HEAD)}
                                     for _ in range(count)])

    def test_the_last_round_still_requesting_changes_goes_to_a_human(self):
        # Two rounds spent and the reviewer is still asking: the models have
        # had their say, and the disagreement is now the human's to settle.
        self.assertEqual(
            ralph_review_wait.next_step(
                self.stamps(2),
                comments=[self.changes_requested(), self.answer(),
                          self.changes_requested(round_no=2)],
                max_rounds=2),
            ralph_review_wait.ESCALATE)

    def test_a_resolved_conflict_gets_its_round_though_the_rounds_are_spent(self):
        # Code nobody reviewed (#219), not one more turn of the old dispute.
        earlier = [{"body": ralph_review.result_record(
            {"head": "0" * 40, "round": n, "verdict": "request_changes",
             "findings": []})} for n in (1, 2)]
        for conflict, step in (({"merge": "d" * 40}, ralph_review_wait.REVIEW),
                               (None, ralph_review_wait.ESCALATE)):
            with self.subTest(conflict):
                record = {"head": HEAD, "from": "0" * 40, "review": None}
                if conflict:
                    record["conflict"] = conflict
                comments = earlier + [
                    {"body": ralph_review.base_update_record(record)}]
                self.assertEqual(ralph_review_wait.next_step(
                    pull_request(), comments=comments, max_rounds=2), step)

    def test_a_dispute_in_the_last_round_goes_to_a_human_not_a_third_review(self):
        self.assertEqual(
            ralph_review_wait.next_step(
                self.stamps(2),
                comments=[self.changes_requested(), self.answer(),
                          self.changes_requested(round_no=2),
                          self.answer(round_no=2)],
                max_rounds=2),
            ralph_review_wait.ESCALATE)

    def test_the_budget_is_the_storys_own_not_its_pull_requests(self):
        """PRD #69: a Story spends only the rounds recorded against it.

        Reviews the Story did not itself spend can no longer exhaust its
        budget -- which is exactly how a Feature's third Story once escalated
        at the limit having never been reviewed once.
        """
        self.assertEqual(
            ralph_review_wait.next_step(
                self.stamps(3), comments=[self.changes_requested()],
                max_rounds=2),
            ralph_review_wait.RESPOND)

    def test_a_story_with_no_recorded_round_is_never_escalated(self):
        elsewhere = pull_request(reviews=[
            {"body": ralph_review.review_marker("0" * 40)} for _ in range(5)])

        self.assertEqual(
            ralph_review_wait.next_step(elsewhere, comments=[], max_rounds=1),
            ralph_review_wait.REVIEW)

    def test_an_agreed_review_never_escalates_however_many_rounds_it_took(self):
        approved = {"body": ralph_review.result_record(
            {"head": HEAD, "round": 2, "verdict": "approve", "findings": []})}

        self.assertEqual(
            ralph_review_wait.next_step(
                self.stamps(2),
                comments=[self.changes_requested(), self.answer(), approved],
                max_rounds=2),
            ralph_review_wait.WAIT)

    def approving(self, ident="R-1"):
        return {"id": ident, "state": "APPROVED", "body": "Ship it.",
                "author": {"login": "carl"}}

    def acted_on(self, ident="R-1", decision="APPROVED", head=HEAD):
        return {"body": ralph_review.arbitration_record(
            {"review": ident, "decision": decision, "reviewer": "carl",
             "head": head, "overrode": ["F-1"]})}

    def test_a_human_decision_outranks_anything_the_models_are_owed(self):
        # AC (#58): a human review is acted on before another round or answer.
        reviewed = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}, self.approving()])

        self.assertEqual(
            ralph_review_wait.next_step(
                reviewed, comments=[self.changes_requested()], max_rounds=2),
            ralph_review_wait.ARBITRATE)

    def test_an_approval_already_acted_on_completes_the_story(self):
        # AC (#58/#59): the gate is satisfied, so the Story is finished even
        # though a blocking model finding is still on the record.
        reviewed = dict(pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}, self.approving()]),
            statusCheckRollup=[
                {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}])

        self.assertEqual(
            ralph_review_wait.next_step(
                reviewed,
                comments=[self.changes_requested(), self.acted_on()],
                max_rounds=2, required=("test",)),
            ralph_review_wait.COMPLETE)

    def test_an_approval_of_an_older_head_does_not_carry_to_the_new_one(self):
        moved = pull_request(head="c" * 40, reviews=[self.approving()])

        self.assertEqual(
            ralph_review_wait.next_step(
                moved, comments=[self.acted_on()], max_rounds=2),
            ralph_review_wait.REVIEW)

    def test_a_satisfied_review_check_with_green_ci_completes_the_story(self):
        # AC (#59): an approving model review satisfies the gate on its own.
        approved = dict(pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}]),
            statusCheckRollup=[
                {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "ralph/model-review", "state": "SUCCESS"}])

        self.assertEqual(
            ralph_review_wait.next_step(approved, comments=[], max_rounds=2,
                                        required=("test",)),
            ralph_review_wait.COMPLETE)

    def test_a_satisfied_review_but_pending_ci_keeps_waiting(self):
        # AC (#59): it merges only when *both* halves hold for this head.
        pending = dict(pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}]),
            statusCheckRollup=[
                {"name": "test", "status": "IN_PROGRESS", "conclusion": None},
                {"context": "ralph/model-review", "state": "SUCCESS"}])

        self.assertEqual(
            ralph_review_wait.next_step(pending, comments=[], max_rounds=2,
                                        required=("test",)),
            ralph_review_wait.WAIT)

    def test_a_satisfied_review_but_no_ci_at_all_keeps_waiting(self):
        # #173: a head no workflow ran on is not a green one.
        unchecked = dict(pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}]),
            statusCheckRollup=[
                {"context": "ralph/model-review", "state": "SUCCESS"}])

        self.assertEqual(
            ralph_review_wait.next_step(unchecked, comments=[], max_rounds=2,
                                        required=("test",)),
            ralph_review_wait.WAIT)

    def checked(self, *entries, head=HEAD):
        return dict(pull_request(head=head), statusCheckRollup=list(entries))

    def run_of(self, conclusion, status="COMPLETED", name="test"):
        return {"name": name, "status": status, "conclusion": conclusion}

    def test_a_deferred_check_that_is_not_green_holds_the_review_back(self):
        # #216: the reviewer must not spend a round on a head CI may refuse.
        # What waiting cannot turn green is repaired instead (#228).
        wait, repair = ralph_review_wait.WAIT, ralph_review_wait.REPAIR
        for why, entries, step in (
                ("missing", [], wait),
                ("another check", [self.run_of("SUCCESS", name="lint")], wait),
                ("pending", [self.run_of(None, "IN_PROGRESS")], wait),
                ("failing", [self.run_of("FAILURE")], repair),
                ("skipped", [self.run_of("SKIPPED")], repair),
                ("one of two runs", [self.run_of("SUCCESS"), self.run_of("FAILURE")],
                 repair)):
            with self.subTest(why):
                self.assertEqual(ralph_review_wait.next_step(
                    self.checked(*entries), required=("test",),
                    deferred=("test",)), step)

    def test_every_deferred_check_green_starts_the_review(self):
        green = [self.run_of("SUCCESS"), self.run_of("SUCCESS", name="sim")]
        both = ("test", "sim")
        self.assertEqual(ralph_review_wait.next_step(
            self.checked(*green), required=both, deferred=both),
            ralph_review_wait.REVIEW)
        self.assertEqual(ralph_review_wait.next_step(
            self.checked(green[0]), required=both, deferred=both),
            ralph_review_wait.WAIT)

    def test_local_steps_alone_never_hold_the_review_back(self):
        for entries in ([], [self.run_of(None, "IN_PROGRESS")]):
            self.assertEqual(ralph_review_wait.next_step(
                self.checked(*entries), required=("test",)),
                ralph_review_wait.REVIEW)

    def test_a_dispute_and_a_resolved_conflict_wait_for_the_deferred_check_too(self):
        disputed = dict(self.stamps(1), statusCheckRollup=[self.run_of(None, "IN_PROGRESS")])
        self.assertEqual(ralph_review_wait.next_step(
            disputed, comments=[self.changes_requested(), self.answer()],
            max_rounds=3, deferred=("test",)), ralph_review_wait.WAIT)
        resolved = {"body": ralph_review.base_update_record(
            {"head": HEAD, "from": "0" * 40, "review": None,
             "conflict": {"merge": "d" * 40}})}
        for check, step in (
                (self.run_of(None, "IN_PROGRESS"), ralph_review_wait.WAIT),
                (self.run_of("SUCCESS"), ralph_review_wait.REVIEW)):
            self.assertEqual(ralph_review_wait.next_step(
                self.checked(check), comments=[resolved],
                deferred=("test",)), step)

    def test_a_requested_change_is_answered_without_waiting_for_ci(self):
        reviewed = dict(self.stamps(1), statusCheckRollup=[self.run_of("FAILURE")])
        self.assertEqual(ralph_review_wait.next_step(
            reviewed, comments=[self.changes_requested()], max_rounds=3,
            deferred=("test",)), ralph_review_wait.RESPOND)

    def test_an_ordinary_human_comment_changes_nothing(self):
        # AC (#58): a comment is a comment; the negotiation carries on.
        reviewed = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)},
            {"id": "R-1", "state": "COMMENTED", "body": "Nice.",
             "author": {"login": "carl"}}])

        self.assertEqual(
            ralph_review_wait.next_step(
                reviewed, comments=[self.changes_requested()], max_rounds=2),
            ralph_review_wait.RESPOND)

    def test_a_closed_pull_request_ends_the_negotiation(self):
        self.assertEqual(ralph_review_wait.next_step(pull_request(state="CLOSED")),
                         ralph_review_wait.GONE)

    def test_a_merged_pull_request_finishes_the_story_without_merging_again(self):
        # A completion cut short after its merge (the #61 stall) left the Story
        # In Review with nothing open; reporting it gone would resume it forever.
        self.assertEqual(ralph_review_wait.next_step(pull_request(state="MERGED")),
                         ralph_review_wait.FINISH)

    def ready(self, **changes):
        """A Story whose two gate halves both hold."""
        return dict(pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}]), statusCheckRollup=[
                {"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "ralph/model-review", "state": "SUCCESS"}], **changes)

    def step(self, pr, behind=True, **options):
        return ralph_review_wait.next_step(
            pr, required=("test",), behind=lambda: behind, **options)

    def test_a_ready_story_is_updated_before_it_completes(self):
        # AC (#168): what merges was tested against the base it lands on.
        self.assertEqual(self.step(self.ready()), ralph_review_wait.UPDATE)
        self.assertEqual(self.step(self.ready(), behind=False),
                         ralph_review_wait.COMPLETE)

    def test_a_conflicting_story_is_updated_without_waiting_for_ci(self):
        # GitHub starts no CI on it, so it could never become ready (#168).
        conflicting = pull_request()
        conflicting["mergeable"] = "CONFLICTING"
        self.assertEqual(self.step(conflicting), ralph_review_wait.UPDATE)
        # A stale report about a head that contains its base decides nothing.
        self.assertEqual(self.step(conflicting, behind=False),
                         ralph_review_wait.REVIEW)

    def test_a_human_decision_is_acted_on_before_an_update(self):
        conflicting = self.ready(mergeable="CONFLICTING")
        conflicting["reviews"].append(self.approving())
        self.assertEqual(self.step(conflicting), ralph_review_wait.ARBITRATE)

    def test_only_a_story_about_to_complete_asks_origin_for_its_base(self):
        def asked():
            raise AssertionError("asked origin on an ordinary poll")

        self.assertEqual(
            ralph_review_wait.next_step(pull_request(), behind=asked),
            ralph_review_wait.REVIEW)

    def test_rounds_before_an_approval_are_not_charged_to_an_updated_head(self):
        # Approved in its last round, then changed by a base update (#168).
        new = "c" * 40
        approved = {"body": ralph_review.result_record(
            {"head": HEAD, "round": 2, "verdict": "approve", "findings": []})}
        for settled in (approved, self.acted_on()):
            with self.subTest(settled):
                self.assertEqual(
                    ralph_review_wait.next_step(
                        pull_request(head=new),
                        comments=[self.changes_requested(),
                                  self.changes_requested(round_no=2), settled],
                        max_rounds=2),
                    ralph_review_wait.REVIEW)

    def arbitration(self, decision="CHANGES_REQUESTED", ident="r-1"):
        return {"body": ralph_review.arbitration_record(
            {"review": ident, "decision": decision, "head": HEAD})}

    def test_a_human_decision_starts_a_fresh_budget(self):
        # #227: the fix a human asked for is judged by the Review Agent.
        deadlock = [self.changes_requested(), self.answer(),
                    self.changes_requested(round_no=2)]
        for decision in ("CHANGES_REQUESTED", "APPROVED"):
            with self.subTest(decision):
                self.assertEqual(
                    ralph_review_wait.next_step(
                        pull_request(head="c" * 40),
                        comments=deadlock + [self.arbitration(decision)],
                        max_rounds=2),
                    ralph_review_wait.REVIEW)

    def test_only_reviews_after_the_latest_decision_are_counted(self):
        comments = []
        for ident in ("r-1", "r-2"):
            comments += [self.changes_requested(), self.changes_requested()]
            self.assertEqual(ralph_review.rounds_disputed(comments), 2)
            comments.append(self.arbitration(ident=ident))
            self.assertEqual(ralph_review.rounds_disputed(comments), 0)
        # Only the count restarts: the record is what the next round reads.
        self.assertEqual(ralph_review.rounds_spent(comments), 4)
        self.assertEqual([f["id"] for f in ralph_review.previous_findings(comments)],
                         ["F-1"])

    def test_a_record_without_a_decision_restarts_nothing(self):
        broken = {"body": "<!-- ralph-human-arbitration:v1 review=r-1 -->\n\n"
                          "```json\n{not json\n```"}
        self.assertEqual(ralph_review.rounds_disputed(
            [self.changes_requested(), broken]), 1)

    def test_a_carried_review_is_not_repeated(self):
        for review, step in ((HEAD, ralph_review_wait.WAIT),
                             (None, ralph_review_wait.REVIEW)):
            with self.subTest(review=review):
                record = ralph_review.base_update_record(
                    {"head": "c" * 40, "from": HEAD, "review": review})
                self.assertEqual(
                    ralph_review_wait.next_step(
                        pull_request(head="c" * 40),
                        comments=[{"body": record}], max_rounds=2),
                    step)


class RedCheck(unittest.TestCase):
    """A check that finished red is work to do, not something to wait on (#228)."""

    LINK = "https://github.com/a/b/actions/runs/1/job/2"

    def red(self, reviewed=True, **entry):
        check = dict({"name": "test", "status": "COMPLETED",
                      "conclusion": "FAILURE", "detailsUrl": self.LINK}, **entry)
        pr = pull_request(reviews=[{"body": ralph_review.review_marker(HEAD)}]
                          if reviewed else [])
        return dict(pr, statusCheckRollup=[check])

    def verdict(self, verdict, round_no=1):
        return {"body": ralph_review.result_record(
            {"head": HEAD, "round": round_no, "verdict": verdict,
             "findings": [{"id": "F-1", "blocking": True}]
             if verdict == "request_changes" else []})}

    def step(self, pr, *comments, **kwargs):
        return ralph_review_wait.next_step(pr, comments=list(comments),
                                           required=("test",), **kwargs)

    def test_a_red_check_on_an_approved_head_is_repaired(self):
        self.assertEqual(self.step(self.red(), self.verdict("approve")),
                         ralph_review_wait.REPAIR)

    def test_a_pending_or_missing_check_still_waits(self):
        pending = self.red(status="IN_PROGRESS", conclusion="")
        self.assertEqual(self.step(pending, self.verdict("approve")),
                         ralph_review_wait.WAIT)
        missing = dict(pending, statusCheckRollup=[])
        self.assertEqual(self.step(missing, self.verdict("approve")),
                         ralph_review_wait.WAIT)

    def test_a_red_check_is_repaired_before_a_review_starts(self):
        self.assertEqual(self.step(self.red(reviewed=False)),
                         ralph_review_wait.REPAIR)

    def test_a_requested_change_is_answered_before_the_repair(self):
        self.assertEqual(self.step(self.red(), self.verdict("request_changes")),
                         ralph_review_wait.RESPOND)

    def test_a_disputed_red_head_is_repaired_before_it_is_judged_again(self):
        answer = {"body": ralph_review.response_record(
            {"head": HEAD, "round": 1, "dispositions": []})}
        self.assertEqual(
            self.step(self.red(), self.verdict("request_changes"), answer),
            ralph_review_wait.REPAIR)

    def test_a_spent_negotiation_goes_to_a_human_before_a_repair(self):
        self.assertEqual(
            self.step(self.red(), self.verdict("request_changes"), max_rounds=1),
            ralph_review_wait.ESCALATE)

    def test_a_red_resolution_is_reviewed_first_only_when_the_rounds_are_spent(self):
        # #219 owes the resolution a review whatever the budget. A repair moves
        # the head off it, and a spent budget would then escalate it unreviewed.
        comments = [self.verdict("request_changes")]
        with mock.patch.object(ralph_review, "owed_resolution_review",
                               return_value=True):
            self.assertEqual(
                self.step(self.red(reviewed=False), *comments, max_rounds=1),
                ralph_review_wait.REVIEW)
            self.assertEqual(
                self.step(self.red(reviewed=False), *comments, max_rounds=2),
                ralph_review_wait.REPAIR)
            # That review never starts while a deferred check is red (#216).
            self.assertEqual(
                self.step(self.red(reviewed=False), *comments, max_rounds=1,
                          deferred=("test",)),
                ralph_review_wait.REPAIR)

    def test_a_red_deferred_check_is_repaired_and_a_pending_one_waited_for(self):
        self.assertEqual(
            self.step(self.red(reviewed=False), deferred=("test",)),
            ralph_review_wait.REPAIR)
        self.assertEqual(
            self.step(self.red(reviewed=False, status="IN_PROGRESS",
                               conclusion=""), deferred=("test",)),
            ralph_review_wait.WAIT)

    def test_a_repair_is_acted_on_and_counted_as_an_invocation(self):
        clock, steps = Clock(), []
        prs = [self.red(), None]

        def act(step, _pr):
            steps.append(step)
            return True, [], False

        result = ralph_review_wait.await_review(
            ralph_review_wait.WaitPolicy(window_seconds=60, first_poll=1),
            fetch=lambda: prs.pop(0), act=act, sleep=clock.sleep, now=clock.now,
            read_comments=lambda: [self.verdict("approve")], required=("test",))

        self.assertEqual(steps, [ralph_review_wait.REPAIR])
        self.assertEqual(result.invocations, 1)


class Backoff(unittest.TestCase):
    def test_polls_back_off_from_the_configured_interval(self):
        policy = ralph_review_wait.WaitPolicy(window_seconds=600, first_poll=30)
        self.assertEqual([policy.sleep_for(i, elapsed=0) for i in range(4)],
                         [30, 60, 120, 240])

    def test_backoff_is_capped_so_a_long_window_keeps_polling(self):
        policy = ralph_review_wait.WaitPolicy(window_seconds=3600, first_poll=30)
        self.assertEqual(policy.sleep_for(20, elapsed=0),
                         ralph_review_wait.MAX_POLL_SECONDS)

    def test_the_last_sleep_stops_at_the_window_rather_than_overrunning_it(self):
        policy = ralph_review_wait.WaitPolicy(window_seconds=100, first_poll=30)
        self.assertEqual(policy.sleep_for(3, elapsed=90), 10)

    def test_an_exhausted_window_asks_for_no_further_sleep(self):
        policy = ralph_review_wait.WaitPolicy(window_seconds=100, first_poll=30)
        self.assertEqual(policy.sleep_for(0, elapsed=100), 0)
        self.assertTrue(policy.expired(elapsed=100))
        self.assertFalse(policy.expired(elapsed=99))


class WindowFromConfig(unittest.TestCase):
    def policy(self, review=""):
        path = os.path.join(self.tmp.name, "ralph.yml")
        with open(path, "w") as fh:
            fh.write("version: 1\ngating:\n  - name: t\n    run: 'true'\n"
                     "notify:\n  github: someone\n" + review)
        validated = ralph_config.load_and_validate(path)
        self.assertTrue(validated.ok, validated.errors)
        return ralph_review_wait.WaitPolicy.from_config(validated.config)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_the_window_defaults_to_sixty_minutes(self):
        policy = self.policy()
        self.assertEqual(policy.window_seconds, 60 * 60)
        self.assertEqual(policy.first_poll, 30)

    def test_a_target_repository_can_shorten_the_window(self):
        policy = self.policy("review:\n  wait_minutes: 5\n  poll_seconds: 10\n")
        self.assertEqual(policy.window_seconds, 300)
        self.assertEqual(policy.first_poll, 10)

    def test_the_negotiation_gets_three_rounds_unless_configured_otherwise(self):
        self.assertEqual(self.policy().max_rounds, 3)
        for explicit in (2, 4):
            with self.subTest(max_rounds=explicit):
                self.assertEqual(
                    self.policy("review:\n  max_rounds: %d\n" % explicit).max_rounds,
                    explicit)

    def negotiate(self, heads):
        """Each step the default budget allows while every review requests changes.

        `heads` is the commit each round judges: a fix moves it, a dispute
        leaves it where it was.
        """
        limit = self.policy().max_rounds
        reviews, comments, steps = [], [], []

        def step(head):
            steps.append(ralph_review_wait.next_step(
                pull_request(head=head, reviews=reviews), comments=comments,
                max_rounds=limit))

        for round_no, head in enumerate(heads, 1):
            step(head)
            reviews.append({"body": ralph_review.review_marker(head)})
            comments.append({"body": ralph_review.result_record(
                {"head": head, "round": round_no, "verdict": "request_changes",
                 "findings": [{"id": "F-1", "blocking": True}]})})
            step(head)
            comments.append({"body": ralph_review.response_record(
                {"head": head, "round": round_no, "dispositions": []})})
        return steps

    def test_the_default_buys_two_responses_before_a_human_is_asked(self):
        # #163: a second review that narrows a finding is still answerable.
        for how, heads in (("disputed", [HEAD] * 3),
                           ("fixed", ["1" * 40, "2" * 40, "3" * 40])):
            with self.subTest(how):
                self.assertEqual(self.negotiate(heads), [
                    ralph_review_wait.REVIEW, ralph_review_wait.RESPOND,
                    ralph_review_wait.REVIEW, ralph_review_wait.RESPOND,
                    ralph_review_wait.REVIEW, ralph_review_wait.ESCALATE])

    def test_a_round_limit_below_one_is_not_a_valid_config(self):
        path = os.path.join(self.tmp.name, "ralph.yml")
        with open(path, "w") as fh:
            fh.write("version: 1\ngating:\n  - name: t\n    run: 'true'\n"
                     "notify:\n  github: someone\nreview:\n  max_rounds: 0\n")

        validated = ralph_config.load_and_validate(path)

        self.assertFalse(validated.ok)
        self.assertIn("max_rounds", " ".join(validated.errors))


class Clock:
    """A driven clock: nothing sleeps, but elapsed time still advances."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class AwaitReview(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.state = {"pr": pull_request(), "comments": []}
        self.acts = []

    def fetch(self):
        return self.state["pr"]

    def comments(self):
        return self.state["comments"]

    def act(self, step, pull_request_):
        """Stand in for a Negotiation Round: it publishes a review."""
        self.acts.append(step)
        self.state["pr"] = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}])
        return True, [], False

    def await_(self, window=100, first_poll=30):
        return ralph_review_wait.await_review(
            ralph_review_wait.WaitPolicy(window_seconds=window,
                                         first_poll=first_poll),
            fetch=self.fetch, act=self.act, read_comments=self.comments,
            sleep=self.clock.sleep, now=self.clock.now)

    def test_it_reviews_the_head_once_then_waits_out_the_window(self):
        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.EXPIRED)
        self.assertEqual(len(self.acts), 1)
        self.assertEqual(result.invocations, 1)
        self.assertLessEqual(sum(self.clock.sleeps), 100)
        self.assertGreater(result.polls, 1)

    def test_the_answer_to_a_review_leaves_a_head_that_is_reviewed_again(self):
        # The negotiation advances inside one window: review, answer, review.
        # The answer appends a commit, so the new head has no review yet.
        answered = "1" * 40

        def act(step, pull_request_):
            self.acts.append(step)
            head = pull_request_["headRefOid"]
            if step == ralph_review_wait.REVIEW:
                self.state["pr"] = pull_request(head=head, reviews=[
                    {"body": ralph_review.review_marker(head)}])
                self.state["comments"] += [{"body": ralph_review.result_record(
                    {"head": head, "round": 1, "verdict": "request_changes",
                     "findings": [{"id": "F-1", "blocking": True}]})}]
            else:
                self.state["pr"] = pull_request(head=answered)
            return True, [], False

        self.act = act
        result = self.await_(window=100, first_poll=30)

        self.assertEqual(self.acts[:3], [ralph_review_wait.REVIEW,
                                         ralph_review_wait.RESPOND,
                                         ralph_review_wait.REVIEW])
        self.assertEqual(result.kind, ralph_review_wait.EXPIRED)

    def test_a_deadlock_ends_the_wait_and_spends_no_invocation(self):
        # There is nothing left to wait for: the Story is blocked and a human
        # has been asked. Sitting out the rest of the window would hold the
        # tick's lock over work that has already stopped.
        self.state["pr"] = pull_request(reviews=[
            {"body": ralph_review.review_marker(HEAD)}])
        self.state["comments"] = [{"body": ralph_review.result_record(
            {"head": HEAD, "round": 1, "verdict": "request_changes",
             "findings": [{"id": "F-1", "blocking": True}]})}]

        result = ralph_review_wait.await_review(
            ralph_review_wait.WaitPolicy(window_seconds=100, first_poll=30,
                                         max_rounds=1),
            fetch=self.fetch, act=self.act, read_comments=self.comments,
            sleep=self.clock.sleep, now=self.clock.now)

        self.assertEqual(result.kind, ralph_review_wait.ESCALATE)
        self.assertEqual(self.acts, [ralph_review_wait.ESCALATE])
        self.assertEqual(result.invocations, 0)

    def test_a_step_that_failed_is_left_for_the_next_tick_not_retried(self):
        # A step that failed on its own terms rather than the provider's -- gh
        # refused the review here -- gets one retry on the next tick, not one
        # per poll. (An outage is the other case, and #61 rides that one out
        # inside the window instead.)
        self.act = lambda step, pr: (False, ["gh refused the review"], False)

        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.FAILED)
        self.assertEqual(result.invocations, 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_a_merged_pull_request_is_finished_at_once_and_ends_the_wait(self):
        self.state["pr"] = pull_request(state="MERGED")

        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.FINISH)
        self.assertEqual(self.acts, [ralph_review_wait.FINISH])
        self.assertEqual(result.invocations, 0)
        self.assertEqual(result.polls, 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_a_closed_unmerged_pull_request_ends_the_wait_immediately(self):
        self.state["pr"] = pull_request(state="CLOSED")

        result = self.await_()

        self.assertEqual(result.kind, ralph_review_wait.GONE)
        self.assertEqual(self.acts, [])
        self.assertEqual(self.clock.sleeps, [])


class CliAwaitReview(unittest.TestCase):
    """Executed against a mock `gh`, with a window short enough to close."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.log = os.path.join(self.root, "calls.log")
        self._write(".ralph.yml",
                    "version: 1\ngating:\n  - name: t\n    run: 'true'\n"
                    "review:\n  wait_minutes: 0.005\n  poll_seconds: 0.01\n"
                    "models:\n  profiles:\n"
                    "    - key: claude-opus\n      provider: claude\n"
                    "      model: claude-opus-5\n"
                    "    - key: codex-high\n      provider: codex\n"
                    "      model: gpt-5-codex\n"
                    "  defaults:\n    implementation: claude-opus\n"
                    "    review: codex-high\n"
                    "notify:\n  github: someone\n")
        self._write("story.json", json.dumps({
            "number": 54, "title": "Wait for review",
            "body": "## Acceptance Criteria\n\n- [ ] waits\n",
            "labels": [{"name": "state:in-review"}, {"name": "type:afk"}]}))

    def _write(self, name, text):
        path = os.path.join(self.root, name)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def _gh(self, prs, view):
        self._write("prs.json", json.dumps(prs))
        self._write("pr.json", json.dumps(view))
        path = self._write("gh", "")
        with open(path, "w") as fh:
            fh.write('#!/usr/bin/env bash\n'
                     'echo "gh $*" >> "$RALPH_LOG"\n'
                     'if [[ "$1 $2" == "pr list" ]]; then cat "%(r)s/prs.json"; fi\n'
                     'if [[ "$1 $2" == "pr view" ]]; then cat "%(r)s/pr.json"; fi\n'
                     'exit 0\n' % {"r": self.root})
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def claimable(self, slot="1", takeover_on=None):
        """A repository with an `origin` to hold Claims on (#139).

        With *takeover_on*, the mock `gh` hands the Claim to Slot 2 on its
        first call of that kind -- a takeover during a poll, after the
        dispatcher fenced the window's entry and before the step it leads to.
        """
        origin = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, origin, True)
        for args in (("init", "-q", "."), ("init", "-q", "--bare", origin),
                     ("remote", "add", "origin", origin)):
            subprocess.run(["git"] + list(args), cwd=self.root, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        got = subprocess.run([os.path.join(REPO_ROOT, "bin", "ralph"), "--claim",
                              "54", ".ralph.yml"], cwd=self.root, text=True,
                             env=dict(os.environ, RALPH_SLOT=slot, **GIT_ENV),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(got.returncode, 0, got.stderr)
        if takeover_on:
            path = os.path.join(self.root, "gh")
            with open(path) as fh:
                script = fh.read()
            with open(path, "w") as fh:
                fh.write(script.replace(
                    'echo "gh $*" >> "$RALPH_LOG"\n',
                    'echo "gh $*" >> "$RALPH_LOG"\n'
                    'if [[ "$1 $2" == "%s" && ! -e "%s/took-over" ]]; then\n'
                    '  : > "%s/took-over"\n'
                    '  tree="$(git mktree </dev/null)"\n'
                    '  lease="$(printf \'{"expiry":%%s,"holder":"%%s:2"}\\n\' '
                    '"$(( $(date +%%s) + 600 ))" "$(hostname)" '
                    '| git commit-tree "$tree")"\n'
                    '  git push -q --force origin "$lease:refs/ralph/claims/54"\n'
                    'fi\n' % (takeover_on, self.root, self.root), 1))
        return origin

    def history(self):
        """Two real commits, so a round can read the diff it is judging."""
        def commit(name, text, message):
            self._write(name, text)
            subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
            subprocess.run(["git", "-c", "user.name=Ralph",
                            "-c", "user.email=ralph@example.invalid",
                            "commit", "-qm", message], cwd=self.root,
                           check=True, stdout=subprocess.DEVNULL)
            got = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root,
                                 stdout=subprocess.PIPE, text=True, check=True)
            return got.stdout.strip()

        base = commit("thing.py", "def thing():\n    return 1\n", "base")
        return base, commit("thing.py", "def thing():\n    return 2\n", "head")

    def _reviewer_taken_over_mid_invocation(self, head, answer=None):
        """A Review Agent that answers properly and is taken over while it runs.

        The window's own fence passed, so the refusal can only come from
        `run_round`'s publish fence (#139, F-2): the takeover lands *inside*
        the invocation, which is the case a once-per-step fence cannot see.
        With *answer*, the agent prints that instead of a review.
        """
        payload = os.path.join(self.root, "review.json")
        with open(os.path.join(REPO_ROOT, "test", "fixtures", "reviews",
                               "cross-cutting.json")) as fh:
            review = dict(json.load(fh), head=head, round=1,
                          model="gpt-5-codex")
        with open(payload, "w") as fh:
            if answer is None:
                fh.write("```json\n%s\n```\n" % json.dumps(review))
            else:
                fh.write(answer)
        for name in ("claude", "codex"):
            path = self._write(name, "")
            with open(path, "w") as fh:
                fh.write('#!/usr/bin/env bash\n'
                         'cat >/dev/null\n'
                         'echo "%s LAUNCHED" >> "$RALPH_LOG"\n'
                         'tree="$(git mktree </dev/null)"\n'
                         'lease="$(printf \'{"expiry":%%s,"holder":"%%s:2"}\\n\' '
                         '"$(( $(date +%%s) + 600 ))" "$(hostname)" '
                         '| git commit-tree "$tree")"\n'
                         'git push -q --force origin '
                         '"$lease:refs/ralph/claims/54"\n'
                         'cat "%s"\n' % (name, payload))
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def _provider_that_must_not_run(self):
        for name in ("claude", "codex"):
            path = self._write(name, "")
            with open(path, "w") as fh:
                fh.write('#!/usr/bin/env bash\n'
                         'echo "%s LAUNCHED" >> "$RALPH_LOG"\nexit 1\n' % name)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def run_await(self, slot=None):
        env = dict(os.environ, **GIT_ENV,
                   PATH=self.root + os.pathsep + os.environ["PATH"],
                   RALPH_LOG=self.log)
        env.pop("RALPH_SLOT", None)
        if slot:
            env["RALPH_SLOT"] = slot
        for name in ("RALPH_CLAUDE", "RALPH_CODEX"):
            env.pop(name, None)
        proc = subprocess.run(
            [os.path.join(REPO_ROOT, "bin", "ralph"), "--await-review",
             os.path.join(self.root, "story.json"), ".ralph.yml", self.root],
            cwd=self.root, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        calls = ""
        if os.path.exists(self.log):
            with open(self.log) as fh:
                calls = fh.read()
        return proc, calls

    def test_a_reviewed_head_is_waited_on_without_launching_any_model(self):
        head = "a" * 40
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        self._gh([{"number": 70, "body": marked}],
                 {"number": 70, "body": marked, "state": "OPEN",
                  "headRefOid": head, "baseRefOid": "b" * 40,
                  "reviews": [{"body": ralph_review.review_marker(head)}],
                  "comments": []})
        self._provider_that_must_not_run()

        proc, calls = self.run_await()

        self.assertEqual(proc.returncode, ralph_review_wait.EXIT_WINDOW_EXPIRED,
                         proc.stderr)
        self.assertNotIn("LAUNCHED", calls)
        self.assertGreater(calls.count("gh pr view"), 1)  # it polled
        self.assertIn("window", proc.stdout + proc.stderr)

    def test_a_takeover_during_a_poll_stops_the_window_mutating(self):
        # F-2 of round 1: the window is fenced once, on entry, and then sleeps
        # between polls -- longer than a lease, if the machine suspends. Every
        # step it decides on asks the fence again, so a Story taken over
        # mid-window is neither reviewed nor completed by its former holder.
        head = "a" * 40
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        self._gh([{"number": 70, "body": marked}],
                 {"number": 70, "body": marked, "state": "OPEN",
                  "headRefOid": head, "baseRefOid": "b" * 40,
                  "reviews": [], "comments": []})
        self._provider_that_must_not_run()
        self.claimable(takeover_on="pr list")

        proc, calls = self.run_await(slot="1")

        self.assertEqual(proc.returncode, ralph_claim.EXIT_CLAIM_LOST, proc.stderr)
        self.assertNotIn("LAUNCHED", calls)
        self.assertIn(socket.gethostname() + ":2", proc.stderr)
        self.assertIn("54", proc.stderr)

    def test_a_takeover_inside_the_invocation_ends_the_window_as_a_lost_claim(self):
        # The other half of F-2: the window fenced the step it was about to
        # take, and the takeover landed *inside* the Review Agent's
        # invocation, so only `run_round`'s own publish fence sees it. Its
        # exit 21 has to stay a lost Claim all the way out -- read as a
        # failed review step instead, the Tick would ask the circuit breaker
        # about a Story it no longer owns.
        self.claimable()
        base, head = self.history()
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        self._gh([{"number": 70, "body": marked}],
                 {"number": 70, "body": marked, "state": "OPEN",
                  "headRefOid": head, "baseRefOid": base,
                  "reviews": [], "comments": []})
        self._reviewer_taken_over_mid_invocation(head)

        proc, calls = self.run_await(slot="1")

        self.assertEqual(proc.returncode, ralph_claim.EXIT_CLAIM_LOST,
                         proc.stdout + proc.stderr)
        self.assertIn("codex LAUNCHED", calls)      # the invocation happened
        self.assertNotIn("pulls/70/reviews", calls)  # and published nothing
        self.assertNotIn("ralph:attempt", calls)
        self.assertIn(socket.gethostname() + ":2", proc.stderr)

    def test_a_takeover_inside_an_invocation_that_answered_nothing_spends_no_attempt(self):
        # F-2 of round 2: an answer that does not validate never reaches the
        # publish fence, and the window then charged the Story an Attempt --
        # the Story another Slot now holds -- and ended with 19, not 21. The
        # Attempt is a write like any other, so it asks the fence first.
        self.claimable()
        base, head = self.history()
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        self._gh([{"number": 70, "body": marked}],
                 {"number": 70, "body": marked, "state": "OPEN",
                  "headRefOid": head, "baseRefOid": base,
                  "reviews": [], "comments": []})
        self._reviewer_taken_over_mid_invocation(head, answer="no review here\n")
        # The Story itself, so an Attempt has something to count from and is
        # really written -- an empty read would fail it quietly.
        self._write("issue.json", json.dumps({
            "number": 54, "title": "Wait for review", "state": "OPEN",
            "body": "", "comments": [],
            "labels": [{"name": "state:in-review"}]}))
        gh = os.path.join(self.root, "gh")
        with open(gh) as fh:
            script = fh.read()
        with open(gh, "w") as fh:
            fh.write(script.replace(
                'exit 0\n',
                'if [[ "$1 $2" == "issue view" ]]; then cat "%s/issue.json"; fi\n'
                'exit 0\n' % self.root))

        proc, calls = self.run_await(slot="1")

        self.assertEqual(proc.returncode, ralph_claim.EXIT_CLAIM_LOST,
                         proc.stdout + proc.stderr)
        self.assertIn("codex LAUNCHED", calls)
        self.assertNotIn("pulls/70/reviews", calls)
        self.assertNotIn("ralph:attempt", calls)
        self.assertNotIn("state:blocked", calls)
        self.assertIn(socket.gethostname() + ":2", proc.stderr)

    def test_a_story_whose_pull_request_already_merged_is_closed_not_resumed(self):
        # The #61 stall: completion merged the pull request, then gh failed to
        # delete the local branch (checked out in an iteration worktree) and the
        # Story was never closed. Open-only discovery then saw nothing, every
        # tick. Now the merged pull request is found and the Story is closed --
        # without merging again, and without launching any model.
        head = "a" * 40
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        self._write("merged.json", json.dumps([{"number": 70, "body": marked}]))
        self._gh([], {"number": 70, "body": marked, "state": "MERGED",
                      "headRefOid": head, "baseRefOid": "b" * 40,
                      "headRefName": "ralph/54-wait-for-review",
                      "reviews": [], "comments": [], "statusCheckRollup": []})
        path = os.path.join(self.root, "gh")
        with open(path) as fh:
            script = fh.read()
        with open(path, "w") as fh:
            fh.write(script.replace(
                'if [[ "$1 $2" == "pr list" ]]; then cat',
                'if [[ "$1 $2" == "pr list" && "$*" == *"--state merged"* ]]; '
                'then cat "%s/merged.json"; exit 0; fi\n'
                'if [[ "$1 $2" == "pr list" ]]; then cat' % self.root))
        self._provider_that_must_not_run()

        proc, calls = self.run_await()

        self.assertEqual(proc.returncode, ralph_review_wait.EXIT_COMPLETED,
                         proc.stdout + proc.stderr)
        self.assertIn("gh issue close 54", calls)
        self.assertIn("already merged", calls)
        self.assertNotIn("gh pr merge", calls)
        self.assertNotIn("LAUNCHED", calls)
        # Branch deletion is best-effort: this temp dir is no git repository,
        # so it fails -- and the Story is complete regardless.
        self.assertIn("could not delete the story branch", proc.stderr)

    def test_a_head_held_for_a_human_exits_with_its_own_code(self):
        # #195. This temp dir is no git repository, so the reviewed diff cannot
        # be read and the control-plane rule fails closed: the head is protected.
        head = "a" * 40
        marked = ralph_review.MANAGED_PR_MARKER + "\n\nRefs #54\n"
        with open(os.path.join(self.root, ".ralph.yml"), "a") as fh:
            fh.write("control_plane:\n  protected:\n    - prompts/**\n")
        self._gh([{"number": 70, "body": marked}],
                 {"number": 70, "body": marked, "state": "OPEN",
                  "headRefOid": head, "baseRefOid": "b" * 40,
                  "reviews": [], "comments": [], "statusCheckRollup": [
                      {"name": "t", "status": "COMPLETED",
                       "conclusion": "SUCCESS"},
                      {"context": "ralph/model-review", "state": "SUCCESS"}]})
        self._write("comments.json", json.dumps({"comments": [
            {"body": ralph_review.control_plane_hold_record(
                head, ["prompts/review.v1.md"])}]}))
        path = os.path.join(self.root, "gh")
        with open(path) as fh:
            script = fh.read()
        with open(path, "w") as fh:
            fh.write(script.replace(
                "exit 0\n", 'if [[ "$1 $2" == "issue view" ]]; then '
                'cat "%s/comments.json"; fi\nexit 0\n' % self.root))
        self._provider_that_must_not_run()

        proc, calls = self.run_await()

        self.assertEqual(proc.returncode, ralph_review_wait.EXIT_HELD,
                         proc.stdout + proc.stderr)
        self.assertIn("held for a human approval", proc.stdout)
        self.assertEqual(calls.count("gh pr view"), 1)
        self.assertNotIn("gh pr comment", calls)
        self.assertNotIn("LAUNCHED", calls)

    def test_nothing_to_negotiate_ends_the_wait_at_once(self):
        self._gh([{"number": 12, "body": "a human pull request"}], {})
        self._provider_that_must_not_run()

        proc, calls = self.run_await()

        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("LAUNCHED", calls)


if __name__ == "__main__":
    unittest.main()
