"""The criteria mapping a Story commits for its reviewers (#206)."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_implementation  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_criteria  # noqa: E402
import ralph_review_round  # noqa: E402

URL = "https://github.com/acme/widget"
FOLDER = "docs/evidence/{issue}/"
MAPPING = "docs/evidence/49/criteria.yml"

AFK = """\
criteria:
  1:
    command: python3 -m unittest test.unit.test_greeting
    ci: test
  2:
    evidence: docs/evidence/49/run.txt
"""


def story(kind="afk", criteria=("the greeting exists", "its output is committed")):
    body = "## Acceptance Criteria\n" + "".join("- [x] %s\n" % c for c in criteria)
    if kind == "hil":
        body += "\n## Bench Test Procedure\n1. Measure the pulse.\n"
    return {"number": 49, "title": "Greeting",
            "labels": ["type:%s" % kind, "state:in-progress"],
            "body": body + "\nParent: None\nDepends on: None\n"}


class Repo(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({"a.txt": "one\n"})
        self.git("checkout", "-q", "-b", "story")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
            cwd=self.root, check=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True).stdout.strip()

    def commit(self, files):
        for name, content in files.items():
            path = os.path.join(self.root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        return self.git("rev-parse", "HEAD")

    def mapping(self, text, subject=None, ref="refs/heads/story", files=()):
        self.commit(dict({MAPPING: text}, **dict(files)))
        return self.collect(subject or story(), ref)

    def collect(self, subject, ref="refs/heads/story"):
        return ralph_review_criteria.collect(
            subject, ref, FOLDER, lambda args: self.git(*args), lambda: URL)

    def pull_request(self, head, body=None):
        return {"number": 70, "url": URL + "/pull/70", "state": "OPEN",
                "body": body or ralph_implementation.pull_request_body(49),
                "baseRefOid": self.base, "headRefOid": head,
                "headRefName": "story", "reviews": [], "comments": []}

    def bundle(self, pull_request, subject=None):
        result, _ = ralph_review_context.bundle_for(
            subject or story(), pull_request, 1, self.root)
        self.assertTrue(result.ok, result.errors)
        return result


class Mapping(Repo):
    def test_an_afk_story_names_a_command_a_check_and_committed_evidence(self):
        text = self.mapping(AFK, files={"docs/evidence/49/run.txt": "hi\n"})
        head = self.git("rev-parse", "HEAD")
        self.assertIn("1. the greeting exists\n", text)
        self.assertIn("- Command: `python3 -m unittest test.unit.test_greeting`", text)
        self.assertIn("- CI check: `test`", text)
        self.assertIn("2. its output is committed\n", text)
        self.assertIn("- Evidence: [`docs/evidence/49/run.txt`]"
                      "(%s/blob/%s/docs/evidence/49/run.txt)" % (URL, head), text)
        self.assertNotIn("ending bench", text)
        self.assertNotIn("No verification", text)

    def test_a_hil_bench_criterion_is_pending_and_refers_to_the_procedure(self):
        text = self.mapping(
            "criteria:\n  1: {command: make test}\n  2: {bench: step 1}\n",
            story("hil", ("the logic is right", "the pulse is 10 us")))
        self.assertIn("- Command: `make test`", text)
        self.assertIn("2. the pulse is 10 us\n   - **Pending bench verification**: "
                      "Bench Test Procedure, step 1", text)
        self.assertEqual(text.count("Pending bench"), 1)

    def test_bench_true_refers_to_the_whole_procedure(self):
        text = self.mapping("criteria:\n  1: {bench: true}\n", story("hil", ("x",)))
        self.assertRegex(text, r"\*\*Pending bench verification\*\*: "
                               r"Bench Test Procedure\n")

    def test_an_afk_criterion_cannot_wait_on_the_bench(self):
        text = self.mapping("criteria:\n  1: {bench: true}\n", story(criteria=("x",)))
        self.assertNotIn("Pending bench", text)
        self.assertIn("No verification recorded", text)
        self.assertIn("not a HIL Story", text)

    def test_an_older_story_has_no_mapping(self):
        self.commit({"docs/evidence/49/run.txt": "hi\n"})
        self.assertEqual(ralph_review_criteria.collect(
            story(), "refs/heads/story", FOLDER, lambda args: self.git(*args),
            lambda: self.fail("looked up")), "")

    def test_gaps_are_visible(self):
        text = self.mapping("criteria:\n  1: {evidence: docs/gone.txt}\n"
                            "  7: {ci: test}\n")
        self.assertIn("`docs/gone.txt` is **not committed** at this revision", text)
        self.assertIn("2. its output is committed\n   - **No verification recorded**", text)
        self.assertIn("7: the Story has no such criterion", text)

    def test_a_malformed_mapping_is_reported_not_raised(self):
        for bad in ("criteria: [", "- a\n", "criteria: 3\n", "a: 2026-99-99\n",
                    "criteria:\n  1: words\n", "criteria:\n  1: {comand: x}\n",
                    "criteria:\n  1: {command: 3}\n", "criteria:\n  1: {ci: ['']}\n",
                    "criteria:\n  true: {ci: x}\n"):
            with self.subTest(bad):
                text = self.mapping(bad)
                self.assertIn("**Problems in the mapping file**", text)
                self.assertIn("No verification recorded", text)

    def test_quoted_text_cannot_act_on_the_pull_request(self):
        text = self.mapping(
            "criteria:\n  1: {command: 'echo `x` \"<!-- y -->\" Refs #8'}\n",
            story(criteria=("Closes #5 for @someone <!-- z -->",)))
        body = ralph_review_criteria.with_section(
            ralph_implementation.pull_request_body(49), text)
        for bad in ("Closes #5", "@someone", "<!-- y", "<!-- z"):
            self.assertNotIn(bad, body)
        self.assertFalse(ralph_review_round.references_story({"body": body}, 8))
        self.assertTrue(ralph_review_round.references_story({"body": body}, 49))

    def test_a_multiline_command_keeps_its_lines(self):
        text = self.mapping("criteria:\n  1:\n    command: |\n"
                            "      if make build; then\n        make test\n\n"
                            "      fi # ``` <!-- y -->\n    ci: test\n")
        self.assertIn("   - Command:\n\n"
                      "     ````\n"
                      "     if make build; then\n"
                      "       make test\n"
                      "\n"
                      "     fi # ``` <\u200b!-- y -->\n"
                      "     ````\n"
                      "   - CI check: `test`\n", text)

    def test_a_cut_never_leaves_a_multiline_command_open(self):
        text = self.mapping("criteria:\n  1:\n    command: |\n"
                            + "      make test\n" * 9000)
        self.assertLess(len(text), ralph_review_criteria.LIMIT + 500)
        self.assertNotIn("```", text)
        self.assertIn("Cut here", text)

    def test_a_huge_mapping_is_cut_and_links_the_file(self):
        text = self.mapping("criteria:\n  1: {command: %s}\n" % ("x" * 90000))
        self.assertLess(len(text), ralph_review_criteria.LIMIT + 500)
        self.assertIn("Cut here", text)
        self.assertIn(MAPPING, text)


class OnThePullRequest(Repo):
    def test_the_section_is_replaced_and_everything_else_is_kept(self):
        body = ralph_implementation.pull_request_body(49, mapping="old \\1 words\n")
        new = ralph_review_criteria.with_section(body + "\n\nA human's note", "new \\1\n")
        self.assertNotIn("old", new)
        self.assertIn("new \\1", new)
        self.assertIn("A human's note", new)
        self.assertTrue(ralph_review.is_managed_pr({"body": new}))
        self.assertEqual(ralph_review_criteria.with_section(new, "new \\1\n"), new)
        self.assertNotIn("Criteria Mapping",
                         ralph_review_criteria.with_section(new, ""))

    def test_no_mapping_leaves_the_body_as_it_was(self):
        body = ralph_implementation.pull_request_body(49)
        self.assertEqual(ralph_review_criteria.with_section(body, ""), body)
        self.assertNotIn("Criteria Mapping", body)

    def test_the_plan_shows_the_mapping_on_create_and_edit(self):
        for existing in (None, {"number": 88, "body": ralph_review.MANAGED_PR_MARKER}):
            plan = ralph_implementation.implementation_green_plan(
                story(), existing_pr=existing, mapping="1. mapped\n")
            command = next(c for c in plan.commands if c[:2] == ["gh", "pr"])
            self.assertIn("1. mapped", command[command.index("--body") + 1])

    def test_the_mapping_file_is_not_listed_as_evidence_too(self):
        self.commit({MAPPING: AFK})
        self.assertIsNone(ralph_implementation.collect_evidence(
            "story", FOLDER, 49, cwd=self.root,
            repository_url=lambda cwd: self.fail("looked up")))


class InTheBundle(Repo):
    def test_pull_request_and_bundle_show_the_same_mapping(self):
        text = self.mapping(AFK)
        bundle = self.bundle(self.pull_request(self.git("rev-parse", "HEAD")))
        self.assertEqual(bundle.mapping, text)
        self.assertIn(text.strip(), bundle.text)
        self.assertIn(text.strip(), ralph_implementation.pull_request_body(49, mapping=text))

    def test_a_new_head_refreshes_the_mapping_and_its_links(self):
        self.mapping(AFK, files={"docs/evidence/49/run.txt": "hi\n"})
        old = self.git("rev-parse", "HEAD")
        self.mapping(AFK.replace("test_greeting", "test_fixed"))
        new = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        first = self.bundle(self.pull_request(old)).mapping
        second = self.bundle(self.pull_request(new)).mapping
        self.assertIn("test_greeting", first)
        self.assertIn("test_fixed", second)
        self.assertIn("/blob/%s/docs/evidence/49/run.txt" % new, second)
        self.assertNotIn(old, second)

    def test_a_bundle_without_a_mapping_says_so(self):
        head = self.commit({"b.txt": "two\n"})
        bundle = self.bundle(self.pull_request(head))
        self.assertEqual(bundle.mapping, "")
        self.assertIn("## Criteria Mapping\n\n(none recorded", bundle.text)

    def test_the_configured_evidence_folder_is_read(self):
        head = self.commit({"proof/49/criteria.yml": AFK})
        result, _ = ralph_review_context.bundle_for(
            story(), self.pull_request(head), 1, self.root,
            config={"evidence": {"folder": "proof/{issue}"}})
        self.assertIn("test_greeting", result.mapping)


class RoundRefreshesThePullRequest(Repo):
    def round(self, pull_request, edit_ok=True):
        calls = []

        def run_plan(commands, cwd=None):
            calls.extend(commands)
            return mock.Mock(ok=edit_ok, failed=mock.Mock(output="boom"))

        def conduct(*args, **kwargs):
            calls.append("conduct")
            return ralph_review_round.RoundResult(
                True, [], ralph_review_round.ALREADY_REVIEWED, head="x")

        with mock.patch.object(ralph_review_round.ralph_review_render, "run_plan",
                               run_plan), \
                mock.patch.object(ralph_review_round, "conduct", conduct), \
                mock.patch.object(ralph_review_round.ralph_ledger, "record"), \
                mock.patch.object(ralph_review_round.ralph_usage, "emit"):
            code = ralph_review_round.run_round(story(), pull_request, {},
                                                self.root, comments=[])
        return code, calls

    def test_a_stale_section_is_replaced_before_the_reviewer_runs(self):
        old = self.mapping(AFK)
        body = ralph_implementation.pull_request_body(49, mapping=old)
        new = self.mapping(AFK.replace("test_greeting", "test_fixed"))
        head = self.git("rev-parse", "HEAD")
        code, calls = self.round(self.pull_request(head, body))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [["gh", "pr", "edit", "70", "--body",
                                  ralph_implementation.pull_request_body(49, mapping=new)],
                                 "conduct"])

    def test_a_current_or_absent_mapping_edits_nothing(self):
        head = self.commit({"b.txt": "two\n"})
        self.assertEqual(self.round(self.pull_request(head)), (0, ["conduct"]))
        text = self.mapping(AFK)
        head = self.git("rev-parse", "HEAD")
        body = ralph_implementation.pull_request_body(49, mapping=text)
        self.assertEqual(self.round(self.pull_request(head, body)), (0, ["conduct"]))

    def test_a_failed_refresh_spends_no_invocation(self):
        self.mapping(AFK)
        head = self.git("rev-parse", "HEAD")
        code, calls = self.round(self.pull_request(head), edit_ok=False)
        self.assertEqual(code, 1)
        self.assertNotIn("conduct", calls)


class Prompts(unittest.TestCase):
    def prompt(self, name):
        with open(os.path.join(REPO_ROOT, "prompts", name)) as fh:
            return " ".join(fh.read().split())

    def test_the_implementation_agent_is_told_how_to_record_it(self):
        text = self.prompt("iterate.v1.md")
        for phrase in ("**Criteria Mapping**", "criteria.yml", "command:", "ci:",
                       "evidence:", "bench:"):
            self.assertIn(phrase, text)
        for name in ("respond.v1.md", "arbitration.v1.md"):
            self.assertIn("criteria.yml", self.prompt(name))

    def test_the_reviewer_judges_the_evidence_and_names_the_missing_case(self):
        text = self.prompt("review.v1.md")
        self.assertIn("**Criteria Mapping**", text)
        self.assertIn("exercises the behavior", text)
        self.assertIn("concrete missing case", text)
        self.assertIn("pending bench verification", text)


if __name__ == "__main__":
    unittest.main()
