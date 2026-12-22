"""Unit tests for the canonical Ralph story-format validator (US-003).

The ralph-story formatting skill emits GitHub issues in a canonical
label + body shape. This validates that shape so example runs produce
well-formed issues the selection engine (US-004) can consume, and so a
human can lint skill output with `ralph --lint-story`.
"""
import glob
import json
import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB_DIR = os.path.join(REPO_ROOT, "lib")
INVALID = os.path.join(REPO_ROOT, "test", "fixtures", "stories", "invalid")
EXAMPLES = os.path.join(REPO_ROOT, "skills", "ralph-story", "examples")
RALPH = os.path.join(REPO_ROOT, "bin", "ralph")

sys.path.insert(0, LIB_DIR)
import ralph_story  # noqa: E402


def load(path):
    with open(path) as fh:
        return json.load(fh)


def invalid(name):
    return load(os.path.join(INVALID, name))


def example(name):
    return load(os.path.join(EXAMPLES, name))


class ExampleStoriesAreCanonical(unittest.TestCase):
    def test_every_shipped_example_validates(self):
        paths = sorted(glob.glob(os.path.join(EXAMPLES, "*.json")))
        self.assertTrue(paths, "the skill must ship example issues")
        for path in paths:
            result = ralph_story.validate_story(load(path))
            self.assertTrue(result.ok, "%s: %s" % (os.path.basename(path), result.errors))

    def test_afk_example_is_classified_afk(self):
        result = ralph_story.validate_story(example("afk-story.json"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.fields["type"], "afk")
        self.assertFalse(result.fields["is_blocker"])

    def test_hil_example_is_classified_hil_with_bench(self):
        result = ralph_story.validate_story(example("hil-story.json"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.fields["type"], "hil")
        self.assertTrue(result.fields["has_bench"])

    def test_hil_example_depends_on_is_parsed(self):
        result = ralph_story.validate_story(example("hil-story.json"))
        self.assertEqual(result.fields["depends_on"], [42])

    def test_afk_example_depends_on_none(self):
        result = ralph_story.validate_story(example("afk-story.json"))
        self.assertEqual(result.fields["depends_on"], [])

    def test_blocker_example_is_a_blocker_kept_out_of_ready(self):
        result = ralph_story.validate_story(example("blocker.json"))
        self.assertTrue(result.ok, result.errors)
        self.assertTrue(result.fields["is_blocker"])
        self.assertNotEqual(result.fields["state"], "ready")

    def test_feature_story_examples_carry_their_prd_as_parent(self):
        for name in ("afk-story.json", "hil-story.json"):
            result = ralph_story.validate_story(example(name))
            self.assertTrue(result.ok, result.errors)
            self.assertEqual(result.fields["parent"], 41, name)

    def test_prd_example_is_exempt_and_surfaces_depends_on(self):
        # A PRD is not a story: no state:/type: labels, no acceptance
        # criteria, but its own Depends on: list for cross-Feature ordering.
        result = ralph_story.validate_story(example("prd.json"))
        self.assertTrue(result.ok, result.errors)
        self.assertTrue(result.fields["is_prd"])
        self.assertEqual(result.fields["depends_on"], [40])


class MalformedStoriesAreRejected(unittest.TestCase):
    def _assert_invalid_mentioning(self, fixture, needle):
        result = ralph_story.validate_story(invalid(fixture))
        self.assertFalse(result.ok, "expected %s to be rejected" % fixture)
        joined = "\n".join(result.errors)
        self.assertIn(needle, joined,
                      "expected an error mentioning %r, got: %s" % (needle, joined))

    def test_missing_acceptance_is_rejected(self):
        self._assert_invalid_mentioning("missing-acceptance.json", "Acceptance Criteria")

    def test_hitl_spelling_is_rejected(self):
        # Terminology is standardized on HIL, not HITL.
        self._assert_invalid_mentioning("hitl-typo.json", "HITL")

    def test_hil_without_bench_procedure_is_rejected(self):
        self._assert_invalid_mentioning("hil-missing-bench.json", "Bench Test Procedure")

    def test_two_type_labels_are_rejected(self):
        self._assert_invalid_mentioning("two-types.json", "type")

    def test_two_prio_labels_are_rejected(self):
        # prio is optional, but at most one: two prio:N labels are ambiguous.
        self._assert_invalid_mentioning("two-prios.json", "prio")

    def test_missing_depends_on_is_rejected(self):
        self._assert_invalid_mentioning("missing-depends.json", "Depends on")

    def test_blocker_in_ready_is_rejected(self):
        self._assert_invalid_mentioning("blocker-ready.json", "state:ready")

    def test_missing_parent_is_rejected(self):
        # Every story links to its Feature's PRD (or opts out explicitly).
        self._assert_invalid_mentioning("missing-parent.json", "Parent:")


class LabelShapeIsFlexible(unittest.TestCase):
    def test_in_review_is_a_valid_story_state(self):
        story = {
            "number": 48,
            "title": "Review the implementation",
            "labels": ["state:in-review", "type:afk"],
            "body": "## Acceptance Criteria\n- [ ] review it\n\nParent: #42\nDepends on: None\n",
        }
        result = ralph_story.validate_story(story)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.fields["state"], "in-review")

    def test_in_review_remains_mutually_exclusive_with_other_states(self):
        story = {
            "number": 48,
            "title": "Review the implementation",
            "labels": ["state:in-progress", "state:in-review", "type:afk"],
            "body": "## Acceptance Criteria\n- [ ] review it\n\nParent: #42\nDepends on: None\n",
        }
        result = ralph_story.validate_story(story)
        self.assertFalse(result.ok)
        self.assertTrue(any("exactly one state:*" in error
                            for error in result.errors), result.errors)

    def test_plain_string_labels_are_accepted(self):
        story = {
            "number": 1,
            "title": "String labels",
            "labels": ["state:ready", "type:afk", "prio:3"],
            "body": "## Acceptance Criteria\n- [ ] ok\n\nParent: None\nDepends on: None\n",
        }
        result = ralph_story.validate_story(story)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.fields["prio"], 3)


class ParentLinksStoryToItsFeature(unittest.TestCase):
    def _story(self, body):
        return {
            "number": 1, "title": "s",
            "labels": [{"name": "state:ready"}, {"name": "type:afk"}],
            "body": body,
        }

    def test_parent_issue_number_is_parsed(self):
        result = ralph_story.validate_story(self._story(
            "## Acceptance Criteria\n- [ ] ok\n\nParent: #18\nDepends on: None\n"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.fields["parent"], 18)

    def test_parent_none_is_an_orphan_story(self):
        result = ralph_story.validate_story(self._story(
            "## Acceptance Criteria\n- [ ] ok\n\nParent: None\nDepends on: None\n"))
        self.assertTrue(result.ok, result.errors)
        self.assertIsNone(result.fields["parent"])


class PrdIssuesAreExemptFromStoryShape(unittest.TestCase):
    def test_prd_validates_without_state_type_or_acceptance(self):
        prd = {
            "number": 18, "title": "PRD: Feature branches",
            "labels": [{"name": "prd"}],
            "body": "## Summary\n\nOne Feature.\n\nDepends on: #2, #5\n",
        }
        result = ralph_story.validate_story(prd)
        self.assertTrue(result.ok, result.errors)
        self.assertTrue(result.fields["is_prd"])
        self.assertEqual(result.fields["depends_on"], [2, 5])

    def test_regular_story_is_not_a_prd(self):
        story = {
            "number": 1, "title": "s",
            "labels": [{"name": "state:ready"}, {"name": "type:afk"}],
            "body": "## Acceptance Criteria\n- [ ] ok\n\nParent: None\nDepends on: None\n",
        }
        result = ralph_story.validate_story(story)
        self.assertTrue(result.ok, result.errors)
        self.assertFalse(result.fields["is_prd"])


class PrioIsOptional(unittest.TestCase):
    def _story(self, labels):
        return {
            "number": 1, "title": "s", "labels": labels,
            "body": "## Acceptance Criteria\n- [ ] ok\n\nParent: None\nDepends on: None\n",
        }

    def test_no_prio_label_is_valid_with_none_prio(self):
        # A story may omit prio:N; it validates and carries prio=None.
        result = ralph_story.validate_story(
            self._story([{"name": "state:ready"}, {"name": "type:afk"}]))
        self.assertTrue(result.ok, result.errors)
        self.assertIsNone(result.fields["prio"])

    def test_non_numeric_prio_is_rejected(self):
        result = ralph_story.validate_story(
            self._story([{"name": "state:ready"}, {"name": "type:afk"},
                         {"name": "prio:high"}]))
        self.assertFalse(result.ok)
        self.assertTrue(any("prio" in e for e in result.errors))


class PullRequestDependentCriteria(unittest.TestCase):
    """The agent ticks every box before a pull request exists (#194)."""

    def _validate(self, criterion, type_="afk", bench="1. Look at it."):
        body = "## Acceptance Criteria\n\n- [ ] Tests pass\n%s\n" % criterion
        if type_ == "hil":
            body += "\n## Bench Test Procedure\n\n%s\n" % bench
        body += "\nParent: None\nDepends on: None\n"
        return ralph_story.validate_story({
            "number": 45, "title": "t", "body": body,
            "labels": ["state:ready", "type:" + type_]})

    def test_afk_criteria_that_wait_on_the_pull_request_are_errors(self):
        for text in ("Screenshots are attached to the PR",
                     "Screenshots attached",
                     "Screenshots of both views are attached.",
                     "The run's log is attached for the reviewer",
                     "Attach a capture of the run",
                     "The timings are attached on the PR",
                     "A green run is linked in the PR",
                     "Before/after images in the pull request",
                     "Output is added to the story's PR",
                     "The PR description shows the run",
                     "The PR body lists the timings"):
            with self.subTest(text=text):
                result = self._validate("- [ ] " + text)
                self.assertFalse(result.ok)
                self.assertEqual(len(result.errors), 1, result.errors)
                self.assertIn(text, result.errors[0])

    def test_a_wrapped_criterion_is_read_whole(self):
        result = self._validate("- [ ] Screenshots of both views are linked in\n"
                                "      the PR")
        self.assertFalse(result.ok)
        self.assertIn("linked in the PR", result.errors[0])

    def test_branch_checkable_criteria_pass(self):
        for text in ("Screenshots are committed under the Evidence folder",
                     "The lint rejects \"attached to the PR\" and `in the PR`",
                     "A unit test covers the PR body builder",
                     "The orchestrator opens a PR with an Evidence section",
                     "The click handler is attached to the canvas",
                     "The parser returns an error when no debugger is attached",
                     "The tool logs an error when no debugger is attached",
                     "The probe reports a fault with the debugger attached",
                     "The listing reports attached devices",
                     "The form is refused if no photo is attached",
                     "A user can attach an image"):
            with self.subTest(text=text):
                result = self._validate("- [ ] " + text)
                self.assertTrue(result.ok, result.errors)
                self.assertEqual(result.warnings, [])

    def test_hil_criteria_only_warn(self):
        result = self._validate("- [ ] A photo is attached to the PR", "hil")
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("A photo is attached to the PR", result.warnings[0])

    def test_the_bench_test_procedure_may_name_the_pull_request(self):
        for bench in ("1. Attach a photo to the PR",
                      "- [ ] A photo is attached to the PR"):
            with self.subTest(bench=bench):
                result = self._validate("- [ ] Logic is tested", "hil", bench)
                self.assertTrue(result.ok, result.errors)
                self.assertEqual(result.warnings, [])

    def test_shipped_examples_carry_no_warning(self):
        for path in glob.glob(os.path.join(EXAMPLES, "*.json")):
            self.assertEqual(ralph_story.validate_story(load(path)).warnings, [])


class CliLintStory(unittest.TestCase):
    def test_a_warning_is_printed_without_failing(self):
        story = example("hil-story.json")
        story["body"] = story["body"].replace(
            "- [ ] ", "- [ ] A photo is attached to the PR\n- [ ] ", 1)
        proc = subprocess.run([RALPH, "--lint-story", "-"], cwd=REPO_ROOT,
                              input=json.dumps(story), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK:", proc.stdout)
        self.assertIn("WARNING", proc.stderr)
        self.assertIn("A photo is attached to the PR", proc.stderr)

    def _run(self, path):
        return subprocess.run(
            [RALPH, "--lint-story", path],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def test_lint_story_exits_zero_for_valid_example(self):
        proc = self._run(os.path.join(EXAMPLES, "afk-story.json"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())

    def test_lint_story_exits_nonzero_for_malformed(self):
        proc = self._run(os.path.join(INVALID, "hitl-typo.json"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"HITL", proc.stdout)


if __name__ == "__main__":
    unittest.main()
