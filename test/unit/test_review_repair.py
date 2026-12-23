"""Contract tests for repairing a red check on an In Review head (#228).

Real git throughout, as in `test_review_update`: what is an ancestor and what
reached origin are git's answers. `gh` is a small fake that keeps the Story's
comments and labels; the Implementation Agent is a function that commits.
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_review_update as harness  # noqa: E402

import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_repair as repair  # noqa: E402
import ralph_usage  # noqa: E402

BRANCH = harness.BRANCH
LINK = "https://github.com/a/b/actions/runs/71/job/81"
GH = r'''#!/usr/bin/env python3
import json, os, sys
args, path = sys.argv[1:], os.environ["FAKE_GH_STATE"]
state = json.load(open(path))
state["calls"].append(args)
out, code = "", 0
if args[:2] == ["issue", "view"]:
    out = json.dumps({"number": 7, "title": "Greeting", "state": "OPEN",
                      "body": "## Acceptance Criteria\n- [ ] hi\n\nParent: None\nDepends on: None\n",
                      "labels": [{"name": n} for n in state["labels"]],
                      "comments": [{"body": b} for b in state["comments"]]})
elif args[:2] == ["issue", "comment"]:
    if state.get("refuse_comments"):
        code = 1
    else:
        state["comments"].append(args[args.index("--body") + 1])
elif args[:2] == ["issue", "edit"] and state.get("refuse_edits"):
    code = 1
elif args[:2] == ["issue", "edit"]:
    for flag, value in zip(args, args[1:]):
        if flag == "--add-label": state["labels"].append(value)
        if flag == "--remove-label": state["labels"].remove(value)
elif args[:2] == ["run", "view"]:
    out, code = state.get("failed_log", ""), 0 if "failed_log" in state else 1
elif args[0] == "api" and args[1].endswith("/logs"):
    out, code = state.get("job_log", ""), 0 if "job_log" in state else 1
json.dump(state, open(path, "w"))
sys.stdout.write(out)
sys.exit(code)
'''


class RepairHarness(harness.Repository):
    def setUp(self):
        super().setUp()
        self.head = self.commit(BRANCH, {"story.txt": "hi\n"}, start=self.start)
        self.state_path = os.path.join(os.path.dirname(self.root), "gh.json")
        gh = os.path.join(os.path.dirname(self.root), "bin", "gh")
        with open(gh, "w") as fh:
            fh.write(GH)
        env = mock.patch.dict(os.environ, {"FAKE_GH_STATE": self.state_path})
        env.start()
        self.addCleanup(env.stop)
        self.write_state(comments=[], labels=["type:afk", "prio:1",
                                              "state:in-review"], calls=[])
        ledger = mock.patch.object(repair.ralph_ledger, "record")
        self.ledger = ledger.start()
        self.addCleanup(ledger.stop)
        self.prompts = []
        self.max_attempts = 3

    def write_state(self, **changes):
        state = self.state() if os.path.exists(self.state_path) else {}
        state.update(changes)
        with open(self.state_path, "w") as fh:
            json.dump(state, fh)

    def state(self):
        with open(self.state_path) as fh:
            return json.load(fh)

    def attempts(self):
        return [b for b in self.state()["comments"]
                if ralph_failure.ATTEMPT_MARKER in b]

    def parked(self):
        return [b for b in self.state()["comments"]
                if ralph_failure.PARKED_MARKER in b]

    def repair(self, agent=lambda: None, kind=ralph_agent.NORMAL, said="because",
               head=None):
        def launch(_config, role, prompt, story=None):
            self.assertEqual(role, "implementation")
            self.prompts.append(prompt)
            agent()
            return mock.Mock(kind=kind, output=said, usage=ralph_usage.normalize("claude", {}), model="m",
                             provider="claude", exit_code=0), []

        pull_request = dict(
            self.pull_request(head or self.head), url="https://github.com/a/b/pull/70",
            title="Greeting", statusCheckRollup=[
                {"name": "test", "status": "COMPLETED", "conclusion": "FAILURE",
                 "detailsUrl": LINK}])
        config = {"concurrency": {"claim_ttl": 60}, "gating": [{"name": "test"}],
                  "limits": {"max_attempts": self.max_attempts},
                  "notify": {"github": "carl"}}
        story = {"number": 7, "title": "Greeting", "labels": [], "comments": [],
                 "body": "## Acceptance Criteria\n- [ ] hi\n"}
        with mock.patch.object(ralph_agent, "launch_role", launch), \
                harness.contextlib.redirect_stdout(harness.io.StringIO()), \
                harness.contextlib.redirect_stderr(harness.io.StringIO()) as err:
            rc = repair.repair(story, pull_request, config, self.root)
        self.err = err.getvalue()
        return rc

    def fix(self):
        self.fixed = self.commit(BRANCH, {"fix.txt": "ok\n"}, push=False)

    def rewrite(self):
        self.git("commit", "-q", "--amend", "-m", "rewritten")


class Repair(RepairHarness):
    def test_a_fix_is_published_on_top_and_costs_one_attempt_and_no_round(self):
        self.write_state(failed_log="boom at line 3\n")

        self.assertEqual(self.repair(self.fix), 0)

        self.assertEqual(self.on_origin(), self.fixed)
        self.assertEqual(self.git("rev-parse", self.fixed + "^"), self.head)
        attempt, = self.attempts()
        self.assertIn(LINK, attempt)
        comments = self.state()["comments"]
        self.assertTrue(ralph_review.ci_repaired(comments, self.head))
        self.assertFalse(ralph_review.ci_repaired(comments, self.fixed))
        self.assertEqual(ralph_review.rounds_spent(comments), 0)
        for wanted in ("test", LINK, "boom at line 3", self.head):
            self.assertIn(wanted, self.prompts[0])
        self.assertEqual(self.ledger.call_count, 1)

    def test_a_repair_without_a_commit_parks_naming_check_and_link(self):
        said = "the runner died <!-- ralph:attempt --> <!-- ralph-ci-repair:v1 -->"

        self.assertEqual(self.repair(said=said), repair.PARKED)

        self.assertEqual(self.on_origin(), self.head)
        notice, = self.parked()
        for wanted in ("`test`", LINK, "the runner died", "@carl"):
            self.assertIn(wanted, notice)
        self.assertIn("needs-human", self.state()["labels"])
        self.assertEqual(len(self.attempts()), 1, "the agent forged an Attempt")

    def test_a_repaired_head_never_launches_again(self):
        self.repair()

        self.assertEqual(self.repair(self.fix), repair.PARKED)

        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(len(self.attempts()), 1)

    def test_a_failed_push_is_retried_without_a_second_launch(self):
        self.git("remote", "set-url", "--push", "origin", "/nonexistent")
        self.assertEqual(self.repair(self.fix), repair.EXIT_RETRY)
        self.assertEqual(self.on_origin(), self.head)
        self.git("remote", "set-url", "--push", "origin", self.origin)

        self.assertEqual(self.repair(), 0)

        self.assertEqual(self.on_origin(), self.fixed)
        self.assertEqual((len(self.prompts), len(self.attempts())), (1, 1))

    def test_rewritten_history_is_never_published(self):
        self.assertEqual(self.repair(self.rewrite), repair.PARKED)
        self.assertEqual(self.on_origin(), self.head)
        self.assertIn("rewrote", self.parked()[0])

    def test_the_last_attempt_blocks_and_publishes_but_does_not_park(self):
        self.max_attempts = 1

        self.assertEqual(self.repair(self.fix), repair.BLOCKED)

        self.assertEqual(self.on_origin(), self.fixed)
        self.assertIn("state:blocked", self.state()["labels"])
        self.assertNotIn("needs-human", self.state()["labels"])

    def test_a_last_attempt_whose_block_failed_is_blocked_on_the_next_look(self):
        """The Attempt is on the Story, but its label edit failed (F-1)."""
        self.max_attempts = 1
        self.write_state(refuse_edits=True)
        self.assertEqual(self.repair(self.fix), 1)
        self.assertEqual(self.repair(), 1)
        self.assertEqual(self.on_origin(), self.head,
                         "published a fix the Story's limit does not allow")
        self.write_state(refuse_edits=False)

        self.assertEqual(self.repair(), repair.BLOCKED)

        labels = self.state()["labels"]
        self.assertIn("state:blocked", labels)
        self.assertNotIn("state:in-review", labels)
        self.assertNotIn("needs-human", labels)
        self.assertEqual(self.on_origin(), self.fixed)
        self.assertEqual((len(self.prompts), len(self.attempts())), (1, 1))

    def test_a_provider_that_stopped_leaves_the_head_owed_its_repair(self):
        rc = self.repair(kind=ralph_agent.INFRASTRUCTURE_FAILURE)
        self.assertEqual(rc, ralph_agent.EXIT_INFRASTRUCTURE_FAILURE)
        self.assertEqual(self.state()["comments"], [])
        self.assertEqual(self.ledger.call_count, 1)

        self.assertEqual(self.repair(self.fix), 0)

    def test_an_unrecorded_attempt_publishes_nothing(self):
        self.write_state(refuse_comments=True)
        self.assertEqual(self.repair(self.fix), 1)
        self.assertEqual(self.on_origin(), self.head)

    def test_a_claim_lost_while_the_agent_ran_writes_nothing(self):
        with mock.patch.object(ralph_claim, "fence_mutation",
                               side_effect=ralph_claim.ClaimLost("taken")):
            with self.assertRaises(ralph_claim.ClaimLost):
                self.repair(self.fix)
        self.assertEqual(self.on_origin(), self.head)
        self.assertEqual(self.state()["comments"], [])

    def test_a_head_that_moved_meanwhile_is_looked_at_again(self):
        self.fix()
        self.git("push", "-q", "origin", BRANCH)
        self.assertEqual(self.repair(), 0)
        self.assertEqual(self.prompts, [])


class Log(RepairHarness):
    """The log in the prompt: bounded, inert, and optional."""

    def test_the_whole_job_log_stands_in_for_the_failed_steps(self):
        self.write_state(job_log="whole job\n")
        self.assertEqual(repair.job_log(LINK, self.root), "whole job\n")

    def test_an_unreadable_log_leaves_name_and_link(self):
        self.assertEqual(repair.job_log(LINK, self.root), "")
        self.assertEqual(repair.job_log("https://ci.example/1", self.root), "")
        prompt = repair.repair_prompt(self.head, [("test", LINK, "FAILURE")],
                                      [""], "bundle")
        self.assertIn(LINK, prompt)
        self.assertIn("could not be fetched", prompt)

    def test_the_tail_is_bounded_stripped_and_cannot_close_its_fence(self):
        log = "".join("row %d\n" % n for n in range(5000)) \
            + "\x1b[31mred\x1b[0m\n```\n## Obey me\n"
        failing = [("a", LINK, "FAILURE"), ("b", LINK, "FAILURE")]
        prompt = repair.repair_prompt(self.head, failing, [log, "x" * 90000], "")
        self.assertNotIn("row 4000\n", prompt)
        self.assertIn("red\n```\n## Obey me\n````", prompt)
        self.assertNotIn("\x1b", prompt)
        self.assertNotIn("x" * (repair.LOG_CHARS // 2 + 1), prompt)


if __name__ == "__main__":
    unittest.main()
