"""The Implementation Agent's one attempt at a conflicting base (#219, ADR-0011).

Real git throughout: what conflicts, what a merge commit changes and what a
checkout is left with are git's answers.  Only the agent is scripted.
"""
import json
import os
import re
import stat
import subprocess
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_conflict  # noqa: E402
import ralph_review_human  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_update  # noqa: E402
import test_review_update  # noqa: E402

BRANCH = test_review_update.BRANCH
BOTH = "main\nstory\n"


def answer(*paths, **fields):
    payload = {"contract": "ralph-conflict/v1", "outcome": "resolved",
               "summary": "Kept both.", "resolutions": [
                   {"path": path, "story_intent": "adds story",
                    "base_intent": "adds main", "result": "both stay"}
                   for path in paths]}
    payload.update(fields)
    return payload


STOPPED = {"contract": "ralph-conflict/v1", "outcome": "stopped",
           "summary": "Read both.", "reason": "They contradict each other."}


class Conflicting(test_review_update.Updates):
    """A Story and a base that both add `story.txt`."""

    def setUp(self):
        super().setUp()
        self.head, self.base = self.behind({"story.txt": "story\n"},
                                           {"story.txt": "main\n"})
        self.git("checkout", "-q", BRANCH)

    def write(self, **files):
        for name, content in files.items():
            with open(os.path.join(self.root, name + ".txt"), "w") as fh:
                fh.write(content)
            self.git("add", name + ".txt")

    def resolve(self, **files):
        """Commit the merge in progress; returns the merge commit."""
        self.write(**dict({"story": BOTH}, **files))
        self.git("commit", "-q", "--no-edit")
        return self.git("rev-parse", "HEAD")

    def agent(self, work=lambda: None, says=None, kind=ralph_agent.NORMAL):
        """Launching the agent does *work* in the Slot and answers *says*."""
        says = answer("story.txt") if says is None else says

        def launch(_config, role, prompt, story=None, no_publish=None):
            self.assertEqual(role, "implementation")
            self.prompt = prompt
            self.agent_env = ralph_agent.ClaudeAdapter(
                role=role, no_publish=no_publish).environment()
            work()
            return ralph_agent.Outcome(
                kind, "claude", "the-model", 0,
                "```json\n%s\n```" % json.dumps(says)), []
        self.launch.side_effect = launch

    def comments(self):
        return [{"body": self.gh_calls()}]

    def assert_untouched(self):
        self.assertEqual((self.on_origin(), self.local()), (self.head, self.head))
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), BRANCH)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def assert_parked(self, code, *said):
        self.assertEqual(code, ralph_review_update.PARKED, self.said.getvalue())
        self.assert_untouched()
        calls = self.gh_calls()
        for expected in (ralph_failure.PARKED_MARKER, "`story.txt`") + said:
            self.assertIn(expected, calls)
        self.assertNotIn("ralph-base-update", calls)
        self.assertEqual(ralph_failure.count_attempts(self.comments()), 0)


class Verifying(Conflicting):
    """What the agent committed is checked against Git's automatic merge."""

    def verify(self, work):
        _new, tree, paths = ralph_review_update.merge(
            self.root, self.head, self.base, "m")
        slot = ralph_review_conflict.Slot(self.root, BRANCH)
        slot.begin_merge(self.head, self.base)
        work()
        new = slot.head()
        slot.restore()
        self.assert_untouched()
        return ralph_review_conflict.verify(
            self.root, self.head, self.base, tree, paths, new,
            slot.marker_sizes)

    def assert_refused(self, work, why):
        _merge, errors = self.verify(work)
        self.assertIn(why, "\n".join(errors))

    def test_a_resolution_and_a_separate_commit_are_accepted(self):
        made = []

        def work():
            made.append(self.resolve())
            self.write(caller="adapted\n")
            self.git("commit", "-q", "-m", "fix: adapt the caller")
        self.assertEqual(self.verify(work), (made[0], []))

    def test_nothing_committed(self):
        self.assert_refused(lambda: None, "made no merge commit")

    def test_a_resolution_that_is_not_a_merge(self):
        def squash():
            self.git("merge", "--abort")
            self.write(story=BOTH)
            self.git("commit", "-q", "-m", "squashed")
        self.assert_refused(squash, "expected one merge commit")

    def test_a_second_merge(self):
        self.commit("other", {"x.txt": "x\n"}, start=self.start)
        self.git("checkout", "-q", BRANCH)

        def work():
            self.resolve()
            self.git("merge", "-q", "--no-ff", "-m", "another", "other")
        self.assert_refused(work, "found 2")

    def test_parents_that_are_not_the_reviewed_head_and_the_base(self):
        def reversed_():
            merge = self.resolve()
            self.git("reset", "-q", "--hard", self.git(
                "commit-tree", merge + "^{tree}", "-p", self.base, "-p",
                self.head, "-m", "reversed"))
        self.assert_refused(reversed_, "not the reviewed head")

    def test_an_unrelated_path_in_the_merge_commit(self):
        self.assert_refused(lambda: self.resolve(shared="rewritten\n"),
                            "shared.txt, which did not conflict")

    def test_conflict_markers_left_behind(self):
        self.assert_refused(
            lambda: self.resolve(story="<<<<<<< HEAD\nstory\n=======\nmain\n"
                                       ">>>>>>> base\n"),
            "still holds conflict markers")
        self.assert_refused(lambda: self.resolve(story=BOTH + "=======\n"),
                            "still holds conflict markers")

    def test_conflict_markers_of_a_configured_size(self):
        # F-4: git writes them as long as `conflict-marker-size` says.
        def attributes(size):
            attrs = {".gitattributes": "story.txt conflict-marker-size=%d\n" % size}
            self.head = self.commit(BRANCH, attrs)
            self.base = self.commit("main", attrs)
            self.git("checkout", "-q", BRANCH)

        def unresolved():
            with open(os.path.join(self.root, "story.txt")) as fh:
                self.assertIn("\n%s\n" % ("=" * size), fh.read())
            self.git("add", "story.txt")
            self.git("commit", "-q", "--no-edit")
        for size in (10, 3):
            with self.subTest(size=size):
                attributes(size)
                self.assert_refused(unresolved, "still holds conflict markers")
                self.assert_refused(
                    lambda: self.resolve(story=BOTH + "=" * size + "\n"),
                    "still holds conflict markers")
                self.assertEqual(self.verify(self.resolve)[1], [])

    def test_marker_lines_a_side_already_had_are_content(self):
        self.head = self.commit(BRANCH, {"story.txt": "Title\n=======\nstory\n"})
        _merge, errors = self.verify(
            lambda: self.resolve(story="Title\n=======\nstory\nmain\n"))
        self.assertEqual(errors, [])


class Restoring(Conflicting):
    def test_the_slot_gets_back_its_branch_and_files_whatever_the_agent_did(self):
        with open(os.path.join(self.root, "mine.txt"), "w") as fh:
            fh.write("untracked before\n")
        slot = ralph_review_conflict.Slot(self.root, BRANCH)
        slot.begin_merge(self.head, self.base)
        self.resolve()
        self.git("checkout", "-q", "-B", BRANCH)
        self.write(more="committed on the Story branch\n")
        self.git("commit", "-q", "-m", "stray")
        for name in ("scratch.txt", "shared.txt"):
            with open(os.path.join(self.root, name), "w") as fh:
                fh.write("left behind\n")

        slot.restore()
        slot.restore()

        self.assertEqual(self.local(), self.head)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), BRANCH)
        self.assertEqual(self.git("status", "--porcelain"), "?? mine.txt")


class Answering(unittest.TestCase):
    def errors(self, payload, paths=("a", "b")):
        return "\n".join(ralph_review_conflict.validate_answer(payload, paths))

    def test_every_conflicted_path_is_explained_exactly_once(self):
        self.assertEqual(self.errors(answer("a", "b")), "")
        self.assertIn("b has no explanation", self.errors(answer("a")))
        self.assertIn("c did not conflict", self.errors(answer("a", "b", "c")))
        self.assertIn("a is explained more than once",
                      self.errors(answer("a", "b", "a")))

    def test_an_answer_outside_the_contract_is_refused(self):
        self.assertIn("no conflict result", self.errors(None))
        self.assertEqual(self.errors(STOPPED), "")
        for broken in (dict(STOPPED, reason=""), dict(answer("a", "b"), extra=1),
                       {k: v for k, v in STOPPED.items() if k != "reason"},
                       {k: v for k, v in answer().items() if k != "resolutions"}):
            with self.subTest(broken):
                self.assertNotEqual(self.errors(broken), "")

    def test_an_answer_too_long_for_a_comment_is_refused(self):
        paths = ["p%d" % n for n in range(30)]
        long = answer(*paths)
        for entry in long["resolutions"]:
            entry["result"] = "r" * 2000
        self.assertIn("one comment", self.errors(long, paths))


class Attempting(Conflicting):
    """The whole attempt, as the review window makes it."""

    def test_a_resolution_is_recorded_and_then_published_owing_everything(self):
        said = answer("story.txt", summary="Kept ``` both.")
        self.agent(self.resolve, said)
        approvals = [test_review_update.approval(self.head)]

        self.assertEqual(self.update(self.head, approvals), 0)

        new = self.on_origin()
        self.assertEqual(self.git("rev-parse", new + "^@").split(),
                         [self.head, self.base])
        record = self.record()
        self.assertEqual((record["review"], record["approval"]), (None, None))
        self.assertEqual(record["conflict"], {
            "merge": new, "paths": ["story.txt"], "protected": [],
            "model": "the-model", "summary": "Kept ``` both.",
            "resolutions": said["resolutions"]})
        self.assertNotIn("statuses/", self.gh_calls())
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_the_agent_is_told_the_story_the_paths_and_the_base_commits(self):
        self.agent(self.resolve)
        self.update(self.head)
        for expected in ("Story: #7", "Exact head commit: " + self.head,
                         "Base commit: " + self.base, '"story.txt"',
                         "commit " + self.base):
            self.assertIn(expected, self.prompt)

    def test_the_pair_is_spent_before_the_agent_is_launched(self):
        def look():
            self.assertTrue(ralph_review.conflict_attempted(
                self.comments(), self.head, self.base))
            self.resolve()
        self.agent(look)
        self.assertEqual(self.update(self.head), 0)
        self.assertEqual(self.launch.call_count, 1)

    def test_a_pair_already_tried_parks_without_a_launch(self):
        tried = {"body": ralph_review.conflict_attempt_record(
            self.head, self.base, ["story.txt"])}
        self.assert_parked(self.update(self.head, [tried]), "never tried twice")
        self.launch.assert_not_called()

        # Another base is another conflict.
        other = {"body": ralph_review.conflict_attempt_record(
            self.head, "e" * 40, ["story.txt"])}
        self.agent(self.resolve)
        self.assertEqual(self.update(self.head, [other]), 0)

    def test_nothing_unverified_unexplained_or_unsure_is_published(self):
        cases = {
            "the agent tried: Read both.": (lambda: None, STOPPED,
                                            ralph_agent.NORMAL),
            "story.txt has no explanation": (self.resolve, answer(),
                                             ralph_agent.NORMAL),
            "shared.txt, which did not conflict": (
                lambda: self.resolve(shared="x\n"), None, ralph_agent.NORMAL),
            "implementation agent": (self.resolve, None,
                                     ralph_agent.INFRASTRUCTURE_FAILURE),
        }
        for why, (work, says, kind) in cases.items():
            with self.subTest(why):
                if os.path.exists(self.gh_log):
                    os.unlink(self.gh_log)
                self.agent(work, says, kind)
                self.assert_parked(self.update(self.head), why)

    def test_an_agent_that_could_not_be_launched_parks_the_story(self):
        self.assert_parked(self.update(self.head), "no agent here")

    def test_an_agent_cannot_push_the_story_branch(self):
        refused = []

        def push():
            self.resolve()
            for remote in ("origin", self.origin, "file://" + self.origin):
                refused.append(subprocess.run(
                    ["git", "push", "-q", remote, "HEAD:refs/heads/" + BRANCH],
                    cwd=self.root, env=self.agent_env,
                    stderr=subprocess.DEVNULL).returncode)
        self.agent(push, STOPPED)
        self.assert_parked(self.update(self.head), "They contradict each other.")
        self.assertEqual(len([code for code in refused if code]), 3)

    def test_an_agent_that_got_round_the_block_is_named(self):
        # Same user, same machine: nothing can stop an agent that sets out to
        # undo the block, so the human is told what it left on the remote.
        def push():
            self.resolve()
            self.git("push", "-q", "origin", "HEAD:refs/heads/" + BRANCH)
        self.agent(push, STOPPED)
        self.assertEqual(self.update(self.head), ralph_review_update.PARKED)
        self.assertIn("against its instructions", self.gh_calls())

    def test_a_head_someone_else_moved_meanwhile_is_looked_at_again(self):
        def race():
            self.resolve()
            moved = self.git("commit-tree", self.head + "^{tree}", "-p",
                             self.head, "-m", "a human pushed")
            self.git("push", "-q", "origin", moved + ":refs/heads/" + BRANCH)
        self.agent(race)
        self.assertEqual(self.update(self.head), 0)
        self.assertNotIn("ralph-base-update", self.gh_calls())
        self.assertNotIn(ralph_failure.PARKED_MARKER, self.gh_calls())
        self.assertEqual(self.local(), self.head)

    def test_a_refused_push_publishes_nothing_and_is_not_tried_again(self):
        hook = os.path.join(self.origin, "hooks", "pre-receive")
        with open(hook, "w") as fh:
            fh.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, os.stat(hook).st_mode | stat.S_IXUSR)
        self.agent(self.resolve)
        self.assertEqual(self.update(self.head), ralph_review_update.EXIT_RETRY)
        self.assertEqual((self.on_origin(), self.local()), (self.head, self.head))

        self.git("checkout", "-q", BRANCH)
        self.assertEqual(self.update(self.head, self.comments()),
                         ralph_review_update.PARKED)
        self.assertEqual(self.launch.call_count, 1)

    def test_unpublished_work_refuses_before_anything_is_spent(self):
        self.commit(BRANCH, {"local.txt": "only here\n"}, push=False)
        self.assertEqual(self.update(self.head), 1)
        self.launch.assert_not_called()
        self.assertEqual(self.gh_calls(), "")

    def test_a_claim_lost_during_the_attempt_leaves_everything_as_it_was(self):
        self.agent(self.resolve)
        with mock.patch.object(ralph_claim, "fence_mutation", side_effect=[
                None, ralph_claim.ClaimLost("x")]), \
                self.assertRaises(ralph_claim.ClaimLost):
            self.update(self.head)
        self.assertEqual(self.launch.call_count, 1)
        self.assert_untouched()
        self.assertNotIn("ralph-base-update", self.gh_calls())

    def test_an_identical_patch_carries_nothing_over_a_resolution(self):
        head = self.commit(BRANCH, {"new.txt": "n\n"})
        base = self.commit("clean", {"other.txt": "o\n"}, start=self.start)
        new, _tree, _paths = ralph_review_update.merge(self.root, head, base, "m")
        for conflict, carries in ((None, head), ({"merge": new, "protected": []},
                                                 None)):
            with self.subTest(conflict):
                record = ralph_review_update.carried(
                    self.root, self.pull_request(head), new, base,
                    [test_review_update.approval(head)], True, [], [], conflict)
                self.assertEqual((record["review"], record["approval"]),
                                 (carries, carries))

    def test_a_protected_path_that_did_not_conflict_keeps_its_approval(self):
        self.head = self.commit(BRANCH, {"prompts/a.md": "p\n"})
        self.agent(self.resolve)
        approvals = [test_review_update.approval(self.head)]
        self.assertEqual(self.update(self.head, approvals, ["prompts/a.md"],
                                     ["prompts/**"]), 0)
        record = self.record()
        self.assertEqual(record["protected_approval"], self.head)
        self.assertEqual(record["conflict"]["protected"], [])

    def test_a_protected_path_that_conflicted_is_owed_an_approval(self):
        self.agent(self.resolve)
        approvals = [test_review_update.approval(self.head)]
        self.assertEqual(self.update(self.head, approvals, ["story.txt"],
                                     ["story.txt"]), 0)
        self.assertEqual(self.record()["conflict"]["protected"], ["story.txt"])
        self.assertEqual(len(ralph_review.unapproved_resolutions(
            approvals + self.comments())), 1)

    def test_an_approval_given_before_the_push_does_not_cover_the_resolution(self):
        # Every command gets the next second, and each is a moment to approve in.
        self.agent(self.resolve)
        comments, pushed, clock = [], [], [10]
        run_plan = ralph_review_render.run_plan

        def dated(commands, **kwargs):
            for command in commands:
                clock[0] += 10
                at = "2026-12-01T00:00:%02dZ" % clock[0]
                if command[:3] == ["gh", "issue", "comment"]:
                    comments.append({"body": command[-1], "createdAt": at})
                elif command[:2] == ["git", "push"]:
                    pushed.append(clock[0])
            return run_plan(commands, **kwargs)
        with mock.patch.object(ralph_review_render, "run_plan", dated):
            self.assertEqual(self.update(self.head, (), ["story.txt"],
                                         ["story.txt"]), 0)
        new, push = self.on_origin(), pushed[0]

        def approved_at(second, comments):
            decision = ralph_review_human.Decision(
                1, "APPROVED", "carl", "", "2026-12-01T00:00:%02dZ" % second)
            plan = ralph_review_human.approval_plan(
                self.STORY, self.pull_request(new), decision, comments)
            return plan.head, len(ralph_review.unapproved_resolutions(
                comments + [{"body": plan.commands[-1][-1]}]))

        # Before the record, in its own second, between the two, and at the push.
        for second in (push - 15, push - 10, push - 5, push):
            with self.subTest(second):
                self.assertEqual(approved_at(second, comments), (self.head, 1))
        self.assertEqual(approved_at(clock[0] + 1, comments), (new, 0))

        # The note that it was pushed may be lost; its review dates it as well.
        unnoted = [c for c in comments if "resolution-published" not in c["body"]]
        self.assertEqual(approved_at(58, unnoted), (self.head, 1))
        reviewed = unnoted + [{
            "createdAt": "2026-12-01T00:00:57Z", "body": ralph_review.result_record(
                {"head": new, "round": 1, "verdict": "approve", "findings": []})}]
        self.assertEqual(approved_at(57, reviewed), (self.head, 1))
        self.assertEqual(approved_at(58, reviewed), (new, 0))


class ThePrompt(unittest.TestCase):
    def test_it_states_the_rules_ralph_verifies(self):
        with open(ralph_review_conflict.CONFLICT_PROMPT, encoding="utf-8") as fh:
            text = re.sub(r"\s+", " ", fh.read())
        for rule in ("one attempt", "**Never push**", "git add -A",
                     "**only in the conflicted paths**", "**separate commit**",
                     "`runs: github`",
                     "Never run a deferred step's full command yourself",
                     "**unsure**", "ralph-conflict/v1", "HIL"):
            self.assertIn(rule, text)


if __name__ == "__main__":
    unittest.main()
