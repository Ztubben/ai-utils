"""Contract tests for bringing an In Review Story up to date (#168, ADR-0011).

Real git repositories throughout: whether a merge conflicts, what stays an
ancestor and which patches are equal are git's answers, so none is mocked.
Only `gh` is faked, by recording what was asked of it.
"""
import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_human  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_update  # noqa: E402

BRANCH = "ralph/7-greeting"
LINES = ["line %d" % n for n in range(1, 21)]


def text(**changed):
    """Twenty lines with some of them changed: `text(l8="x")`."""
    lines = list(LINES)
    for key, value in changed.items():
        lines[int(key[1:]) - 1] = value
    return "\n".join(lines) + "\n"


def approval(head):
    return {"body": ralph_review.arbitration_record(
        {"review": "R-1", "decision": "APPROVED", "reviewer": "carl",
         "head": head, "overrode": []})}


class Repository(unittest.TestCase):
    """A clone and its bare origin, holding `main` and one Story branch."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.origin = os.path.join(tmp.name, "origin.git")
        self.root = os.path.join(tmp.name, "clone")
        self.gh_log = os.path.join(tmp.name, "gh.log")
        binaries = os.path.join(tmp.name, "bin")
        os.mkdir(binaries)
        gh = os.path.join(binaries, "gh")
        with open(gh, "w") as fh:
            fh.write('#!/usr/bin/env bash\nprintf \'%%s\\n\' "$*" >> "%s"\n'
                     'exit "${FAKE_GH_EXIT:-0}"\n' % self.gh_log)
        os.chmod(gh, os.stat(gh).st_mode | stat.S_IXUSR)
        env = mock.patch.dict(os.environ, {
            "PATH": binaries + os.pathsep + os.environ["PATH"],
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("RALPH_SLOT", None)
        # Never a real agent: `claude` may well be on this machine's PATH. A
        # test that wants an attempt patches in its own.
        launch = mock.patch.object(ralph_agent, "launch_role",
                                   return_value=(None, ["no agent here"]))
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin],
                       check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.root], check=True)
        self.git("remote", "add", "origin", self.origin)
        self.start = self.commit("main", {"shared.txt": text()})

    def git(self, *args):
        return subprocess.run(["git"] + list(args), cwd=self.root, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True).stdout.strip()

    def commit(self, branch, files, start=None, push=True):
        """Commit *files* on *branch* (cut from *start* when new)."""
        if start:
            self.git("checkout", "-q", "-B", branch, start)
        elif self.git("branch", "--list", branch):
            self.git("checkout", "-q", branch)
        for path, content in files.items():
            full = os.path.join(self.root, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        if push:
            self.git("push", "-q", "origin", "refs/heads/%s" % branch)
        return self.git("rev-parse", "HEAD")

    def on_origin(self, branch=BRANCH):
        return self.git("ls-remote", "origin", "refs/heads/" + branch).split()[0]

    def pull_request(self, head, review="SUCCESS"):
        return {"number": 70, "state": "OPEN", "headRefOid": head,
                "baseRefOid": self.start, "baseRefName": "main",
                "headRefName": BRANCH, "reviews": [], "comments": [],
                "body": ralph_review.MANAGED_PR_MARKER,
                "statusCheckRollup": [
                    {"name": "test", "status": "COMPLETED",
                     "conclusion": "SUCCESS"},
                    {"context": ralph_review_render.CHECK_CONTEXT,
                     "state": review}]}


class Merging(Repository):
    def test_a_clean_merge_keeps_the_reviewed_head_as_first_parent(self):
        head = self.commit(BRANCH, {"story.txt": "hi\n"}, start=self.start)
        base = self.commit("main", {"other.txt": "o\n"})

        new, _tree, conflicts = ralph_review_update.merge(self.root, head, base, "m")

        self.assertEqual(conflicts, [])
        self.assertEqual(self.git("rev-parse", new + "^1", new + "^2").split(),
                         [head, base])

    def test_a_conflict_names_every_path_and_touches_no_file(self):
        paths = {"a b.txt": "story\n", "d/ö.txt": "story\n"}
        head = self.commit(BRANCH, paths, start=self.start)
        base = self.commit("main", dict.fromkeys(paths, "main\n"))

        new, _tree, conflicts = ralph_review_update.merge(self.root, head, base, "m")

        self.assertIsNone(new)
        self.assertEqual(sorted(conflicts), sorted(paths))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_commit_git_cannot_read_is_an_error_not_a_conflict(self):
        with self.assertRaises(RuntimeError):
            ralph_review_update.merge(self.root, self.start, "0" * 39 + "1", "m")


class Behind(Repository):
    def test_the_base_is_read_from_origin_not_from_the_pull_request(self):
        head = self.commit(BRANCH, {"story.txt": "hi\n"}, start=self.start)
        pr = self.pull_request(head)
        self.assertFalse(ralph_review_update.behind(pr, self.root))

        self.commit("main", {"other.txt": "o\n"})

        self.assertTrue(ralph_review_update.behind(pr, self.root))

    def test_a_base_that_cannot_be_read_is_never_up_to_date(self):
        head = self.commit(BRANCH, {"story.txt": "hi\n"}, start=self.start)
        for change in ({"baseRefName": None}, {"baseRefName": "gone"}):
            with self.subTest(change), self.assertRaises(RuntimeError):
                ralph_review_update.behind(
                    dict(self.pull_request(head), **change), self.root)


class OwnPatch(Repository):
    def patches(self, story, base):
        """The Story's patch id before and after *base* is merged in."""
        head = self.commit(BRANCH, story, start=self.start)
        tip = self.commit("main", base)
        new, _tree, _paths = ralph_review_update.merge(self.root, head, tip, "m")
        return (ralph_review_update.own_patch(self.root, tip, head),
                ralph_review_update.own_patch(self.root, tip, new))

    def test_a_base_change_elsewhere_leaves_it_identical(self):
        before, after = self.patches({"shared.txt": text(l3="story")},
                                     {"shared.txt": text(l18="main")})
        self.assertIsNotNone(before)
        self.assertEqual(before, after)

    def test_a_base_change_next_to_it_changes_it(self):
        before, after = self.patches({"shared.txt": text(l3="story")},
                                     {"shared.txt": text(l5="main")})
        self.assertNotEqual(before, after)

    def test_binary_content_counts(self):
        ids = set()
        for content in (b"\0one", b"\0two"):
            head = self.commit(BRANCH, {"image.bin": content},
                               start=self.start, push=False)
            ids.add(ralph_review_update.own_patch(self.root, self.start, head))
        self.assertEqual(len(ids), 2)
        self.assertNotIn(None, ids)

    def test_nothing_to_compare_is_none(self):
        empty = self.commit(BRANCH, {}, start=self.start)
        self.assertIsNone(ralph_review_update.own_patch(
            self.root, self.start, empty))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(ralph_review_update.own_patch(
                self.root, self.start, "0" * 39 + "1"))
        # No paths is "nothing", never "every path".
        head = self.commit(BRANCH, {"story.txt": "hi\n"})
        self.assertIsNone(ralph_review_update.own_patch(
            self.root, self.start, head, paths=[]))


class Updates(Repository):
    """`update` as a poll calls it, and what it left behind."""

    CONFIG = {"concurrency": {"claim_ttl": 60}, "gating": [{"name": "test"}],
              "notify": {"github": "carl"}}
    STORY = {"number": 7, "title": "Greeting", "body": "", "state": "OPEN",
             "labels": [{"name": "state:in-review"}, {"name": "type:afk"}]}

    def update(self, head, comments=(), protected=(), patterns=(), **pr):
        config = dict(self.CONFIG)
        if patterns:
            config["control_plane"] = {"protected": list(patterns)}
        self.said = io.StringIO()
        with contextlib.redirect_stdout(self.said), \
                contextlib.redirect_stderr(self.said):
            return ralph_review_update.update(
                self.STORY, self.pull_request(head, **pr), config, self.root,
                protected=protected, comments=list(comments))

    def gh_calls(self):
        if not os.path.exists(self.gh_log):
            return ""
        with open(self.gh_log) as fh:
            return fh.read()

    def record(self):
        return ralph_review.base_update([self.gh_calls()], self.on_origin())

    def behind(self, story=None, base=None):
        head = self.commit(BRANCH, story or {"story.txt": "hi\n"},
                           start=self.start)
        return head, self.commit("main", base or {"other.txt": "o\n"})

    def local(self):
        return self.git("rev-parse", "refs/heads/" + BRANCH)


class Updating(Updates):
    """What a base that merges cleanly gets pushed, said and recorded."""

    def test_an_identical_change_carries_review_and_approval(self):
        head, base = self.behind()

        self.assertEqual(self.update(head, [approval(head)]), 0)

        new = self.on_origin()
        self.assertEqual(self.git("rev-parse", new + "^1", new + "^2").split(),
                         [head, base])
        self.assertEqual(self.record(), {
            "head": new, "from": head, "base": base, "review": head,
            "approval": head, "protected_approval": None, "protected": []})
        calls = self.gh_calls()
        self.assertLess(calls.index("statuses/" + new),
                        calls.index("ralph-base-update:v1"))

    def test_the_local_story_ref_is_what_is_published(self):
        # Checked out here or not, and even when another machine pushed last.
        for checked_out in (True, False):
            with self.subTest(checked_out=checked_out):
                head, _ = self.behind(base={"other.txt": "%s\n" % checked_out})
                self.git("checkout", "-q", BRANCH if checked_out else "main")
                if not checked_out:
                    self.git("branch", "-f", BRANCH, self.start)
                self.assertEqual(self.update(head), 0)
                self.assertNotEqual(self.on_origin(), head)
                self.assertEqual(self.local(), self.on_origin())
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.git("push", "-q", "origin", ":refs/heads/" + BRANCH)
                self.git("checkout", "-q", "main")

    def test_commits_not_in_the_pull_request_refuse_the_update(self):
        # Ahead of the pull request, and diverged from it (F-3).
        for diverged in (False, True):
            with self.subTest(diverged=diverged):
                head, _ = self.behind(base={"other.txt": "%s\n" % diverged})
                unpublished = self.commit(
                    BRANCH, {"local.txt": "only here\n"},
                    start=self.start if diverged else None, push=False)

                self.assertEqual(self.update(head), 1)

                self.assertEqual((self.local(), self.on_origin()),
                                 (unpublished, head))
                self.assertEqual(self.gh_calls(), "")
                # Nor is the Slot detached from the branch it works on.
                self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"),
                                 BRANCH)
                self.assertIn(unpublished, self.said.getvalue())
                self.git("push", "-q", "origin", ":refs/heads/" + BRANCH)
                self.git("checkout", "-q", "main")

    def test_a_missing_local_story_ref_publishes_nothing(self):
        head, _ = self.behind()
        self.git("branch", "-D", BRANCH)
        self.assertEqual(self.update(head), 1)
        self.assertEqual((self.on_origin(), self.gh_calls()), (head, ""))
        self.assertIn("refs/heads/" + BRANCH, self.said.getvalue())

    def test_a_slot_that_never_had_the_branch_takes_it_from_origin(self):
        head, _ = self.behind()
        self.git("branch", "-D", BRANCH)
        ralph_review_update.ensure_branch(self.pull_request(head), self.root)
        self.assertEqual(self.local(), head)
        # One that exists is left as it is.
        self.git("branch", "-f", BRANCH, self.start)
        ralph_review_update.ensure_branch(self.pull_request(head), self.root)
        self.assertEqual(self.local(), self.start)

    def test_a_branch_another_worktree_holds_is_not_moved(self):
        head, _ = self.behind()
        self.git("worktree", "add", "-q", self.root + "-operator", BRANCH)
        self.assertEqual(self.update(head), ralph_review_update.EXIT_RETRY)
        self.assertEqual((self.local(), self.on_origin(), self.gh_calls()),
                         (head, head, ""))

    def test_a_chain_of_updates_names_the_head_first_judged(self):
        head, _ = self.behind()
        self.update(head, [approval(head)])
        first = self.on_origin()
        comments = [approval(head), {"body": self.gh_calls()}]
        self.commit("main", {"other.txt": "again\n"})

        self.assertEqual(self.update(first, comments), 0)

        record = self.record()
        self.assertEqual((record["from"], record["review"], record["approval"]),
                         (first, head, head))

    def test_a_changed_patch_carries_nothing(self):
        head, _ = self.behind({"shared.txt": text(l3="story")},
                              {"shared.txt": text(l5="main")})

        self.assertEqual(self.update(head, [approval(head)]), 0)

        record = self.record()
        self.assertEqual((record["review"], record["approval"]), (None, None))
        self.assertNotIn("statuses/", self.gh_calls())

    def test_an_unsatisfied_review_is_not_carried_as_an_approval(self):
        head, _ = self.behind()
        self.assertEqual(self.update(head, review="FAILURE"), 0)
        self.assertIsNone(self.record()["review"])
        self.assertNotIn("statuses/", self.gh_calls())

    def test_an_unchanged_protected_part_keeps_its_approval(self):
        head, _ = self.behind(
            {"shared.txt": text(l3="story"), "prompts/a.md": "p\n"},
            {"shared.txt": text(l5="main")})

        self.assertEqual(self.update(head, [approval(head)], ["prompts/a.md"],
                                     ["prompts/**"]), 0)

        record = self.record()
        self.assertEqual(
            (record["review"], record["approval"],
             record["protected_approval"], record["protected"]),
            (None, None, head, ["prompts/a.md"]))

    def test_a_changed_protected_part_loses_its_approval(self):
        head, _ = self.behind({"shared.txt": text(l3="story")},
                              {"shared.txt": text(l5="main")})
        self.assertEqual(self.update(head, [approval(head)], ["shared.txt"],
                                     ["shared.txt"]), 0)
        self.assertIsNone(self.record()["protected_approval"])

    def test_a_conflict_parks_the_story_and_moves_nothing(self):
        head, _ = self.behind(base={"story.txt": "main\n"})

        self.assertEqual(self.update(head), ralph_review_update.PARKED)

        self.assertEqual(self.on_origin(), head)
        calls = self.gh_calls()
        for expected in (ralph_failure.PARKED_MARKER, "`story.txt`", "`main`",
                         "@carl", "issue edit 7 --add-label needs-human"):
            self.assertIn(expected, calls)
        self.assertEqual(ralph_failure.count_attempts([{"body": calls}]), 0)

    def test_a_head_that_moved_since_it_was_read_is_left_alone(self):
        head, _ = self.behind()
        moved = self.commit(BRANCH, {"more.txt": "m\n"})
        self.assertEqual(self.update(head), 0)
        self.assertEqual((self.on_origin(), self.gh_calls()), (moved, ""))

    def test_a_head_that_moves_before_the_push_is_not_overwritten(self):
        head, _ = self.behind()
        moved = []

        def race(*_args, **_kwargs):
            # From another machine: the local Story ref does not see it.
            moved.append(self.commit("elsewhere", {"more.txt": "m\n"},
                                     start=head, push=False))
            self.git("push", "-q", "origin",
                     "refs/heads/elsewhere:refs/heads/" + BRANCH)

        with mock.patch.object(ralph_claim, "fence_mutation", race):
            self.assertEqual(self.update(head), ralph_review_update.EXIT_RETRY)
        self.assertEqual((self.on_origin(), self.gh_calls()), (moved[0], ""))
        # Nor does the local ref keep a merge nobody published.
        self.assertEqual(self.local(), head)

    def test_an_unreachable_origin_is_retried(self):
        head, _ = self.behind()
        self.git("remote", "set-url", "origin", self.origin + ".gone")
        self.assertEqual(self.update(head), ralph_review_update.EXIT_RETRY)
        self.assertEqual(self.gh_calls(), "")

    def test_a_write_github_refused_is_a_failure(self):
        head, _ = self.behind()
        with mock.patch.dict(os.environ, {"FAKE_GH_EXIT": "1"}):
            self.assertEqual(self.update(head), 1)
        # Without its record the new head carries nothing: it is reviewed again.
        self.assertNotIn("ralph-base-update", self.gh_calls())

    def test_a_lost_claim_stops_the_push_and_the_parking(self):
        for base in ({"other.txt": "o\n"}, {"story.txt": "main\n"}):
            with self.subTest(base):
                self.git("push", "-q", "--force", "origin",
                         "%s:refs/heads/main" % self.start)
                self.git("checkout", "-q", "-B", "main", self.start)
                if self.git("ls-remote", "origin", "refs/heads/" + BRANCH):
                    self.git("push", "-q", "origin", ":refs/heads/" + BRANCH)
                head, _ = self.behind(base=base)
                with mock.patch.object(ralph_claim, "fence_mutation",
                                       side_effect=ralph_claim.ClaimLost("x")), \
                        self.assertRaises(ralph_claim.ClaimLost):
                    self.update(head)
                self.assertEqual((self.on_origin(), self.gh_calls()), (head, ""))


class OwnChange(Repository):
    """What the Review Agent is shown of a head that fell behind."""

    def test_the_diff_leaves_out_what_only_the_base_changed(self):
        head = self.commit(BRANCH, {"story.txt": "hi\n"}, start=self.start)
        self.commit("main", {"other.txt": "o\n"})

        _diff, changed = ralph_review_context.head_diff(
            self.pull_request(head), self.root)

        self.assertEqual(list(changed), ["story.txt"])
        self.assertEqual(ralph_review_context.at_own_change(
            self.pull_request(head), self.root)["baseRefOid"], self.start)

    def test_a_merged_pull_request_keeps_its_recorded_base(self):
        merged = dict(self.pull_request(self.start), state="MERGED")
        self.assertIs(ralph_review_context.at_own_change(merged, self.root),
                      merged)


class CarriedApproval(unittest.TestCase):
    def test_it_reaches_only_the_head_its_record_names(self):
        old, new, other = "a" * 40, "b" * 40, "c" * 40
        comments = [approval(old), {"body": ralph_review.base_update_record(
            {"head": new, "from": old, "approval": old})}]
        self.assertEqual(ralph_review_human.approval_for(comments, new)["head"], old)
        self.assertIsNone(ralph_review_human.approval_for(comments, other))


if __name__ == "__main__":
    unittest.main()
