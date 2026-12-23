"""Unit tests for the .ralph.yml config validator (US-002).

Pure-logic tests over good/malformed config fixtures, plus a couple of
subprocess checks of `bin/ralph --check-config` exit codes.
"""
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB_DIR = os.path.join(REPO_ROOT, "lib")
FIXTURES = os.path.join(REPO_ROOT, "test", "fixtures", "config")
SAMPLE = os.path.join(REPO_ROOT, ".ralph.yml.sample")
RALPH = os.path.join(REPO_ROOT, "bin", "ralph")

sys.path.insert(0, LIB_DIR)
import ralph_config  # noqa: E402


def valid(name):
    return os.path.join(FIXTURES, "valid", name)


def invalid(name):
    return os.path.join(FIXTURES, "invalid", name)


class ImportCost(unittest.TestCase):
    def test_importing_the_module_does_not_load_jsonschema(self):
        # #175: most short CLI calls import this module and validate nothing,
        # and jsonschema is most of what such a call costs to start.
        proc = subprocess.run(
            [sys.executable, "-c",
             "import sys; import ralph_config; "
             "sys.exit('jsonschema' in sys.modules)"],
            cwd=LIB_DIR, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class BenchSection(unittest.TestCase):
    """#185: `bench` opts a project into Agent Bench Verification."""

    def check(self, bench):
        with open(valid("minimal.yml")) as fh:
            text = fh.read() + "\nbench:\n" + bench
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".ralph.yml")
            with open(path, "w") as fh:
                fh.write(text)
            return (ralph_config.load_and_validate(path),
                    ralph_config.bench_verifier(path))

    def test_the_verifier_defaults_to_human(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertEqual(result.config["bench"], {"verifier": "human"})
        self.assertEqual(ralph_config.bench_verifier(valid("minimal.yml")), "human")
        self.assertEqual(ralph_config.bench_verifier("/no/such/file"), "human")

    def test_agent_is_accepted_with_an_instructions_file(self):
        with tempfile.NamedTemporaryFile() as fh:
            result, verifier = self.check(
                "  verifier: agent\n  instructions: %s\n" % fh.name)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(verifier, "agent")
        self.assertIn("bench verifier: agent", result.summary())

    def test_a_home_relative_instructions_file_is_expanded(self):
        with tempfile.TemporaryDirectory() as home:
            open(os.path.join(home, "bench.md"), "w").close()
            with unittest.mock.patch.dict(os.environ, HOME=home):
                result, _ = self.check("  instructions: ~/bench.md\n")
        self.assertTrue(result.ok, result.errors)

    def test_other_values_are_rejected_by_field(self):
        for bench, field in (("  verifier: robot\n", "bench/verifier"),
                             ("  tester: agent\n", "bench/tester"),
                             ("  instructions: docs/bench.md\n", "bench/instructions"),
                             ("  instructions: /no/such/file.md\n",
                              "bench/instructions: file not found")):
            with self.subTest(bench=bench):
                result, _ = self.check(bench)
                self.assertFalse(result.ok)
                self.assertTrue(result.errors[0].startswith(field), result.errors)


class ValidConfigTests(unittest.TestCase):
    def test_claim_ttl_is_defaulted_to_ten_minutes(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertEqual(result.config["concurrency"]["claim_ttl"], 600)

    def test_the_shipped_defaults_are_readable_without_a_config(self):
        # The mutation fence (#139) must renew a Claim even when the target
        # repository's .ralph.yml cannot be read, and never by hard-coding the
        # lease the schema already ships.
        shipped = ralph_config.defaults()
        self.assertEqual(shipped["concurrency"]["claim_ttl"], 600)
        self.assertEqual(shipped["concurrency"]["claim_ttl"],
                         ralph_config.load_and_validate(
                             valid("minimal.yml")).config["concurrency"]["claim_ttl"])
        # A caller may not mutate the shipped defaults out from under the next.
        shipped["concurrency"]["claim_ttl"] = 1
        self.assertEqual(ralph_config.defaults()["concurrency"]["claim_ttl"], 600)

    def test_feature_exclusive_is_defaulted_on(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertIs(result.config["concurrency"]["feature_exclusive"], True)

    def test_max_slots_is_defaulted_to_one(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertEqual(result.config["concurrency"]["max_slots"], 1)

    def test_cli_validates_claim_ttl_and_names_unknown_concurrency_fields(self):
        import tempfile
        with open(valid("minimal.yml")) as fh:
            minimal = fh.read()
        for block, rc, message in (
            ("claim_ttl: 120", 0, "claim ttl: 120"),
            ("claim_ttl: 0", 1, "concurrency/claim_ttl"),
            ("claim_ttl: tomorrow", 1, "concurrency/claim_ttl"),
            ("typo: 10", 1, "concurrency/typo"),
            ("feature_exclusive: false", 0, "feature exclusive: False"),
            ("feature_exclusive: maybe", 1, "concurrency/feature_exclusive"),
            ("max_slots: 3", 0, "max slots: 3"),
            ("max_slots: 0", 1, "concurrency/max_slots"),
            ("max_slots: many", 1, "concurrency/max_slots"),
        ):
            with self.subTest(block=block), tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as fh:
                fh.write(minimal + "\nconcurrency:\n  " + block + "\n")
                fh.flush()
                proc = subprocess.run([RALPH, "--check-config", fh.name],
                                      text=True, capture_output=True)
                self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
                self.assertIn(message, proc.stdout + proc.stderr)

    def test_a_gating_step_may_not_take_the_review_contexts_name(self):
        # #173: the model review would answer for that step's CI check.
        import tempfile
        import ralph_review_render
        self.assertEqual(ralph_config.RESERVED_CHECK,
                         ralph_review_render.CHECK_CONTEXT)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yml") as fh:
            fh.write("version: 1\nnotify:\n  github: maintainer\ngating:\n"
                     "  - name: test\n    run: 'true'\n"
                     "  - name: %s\n    run: 'true'\n"
                     % ralph_review_render.CHECK_CONTEXT)
            fh.flush()
            proc = subprocess.run([RALPH, "--check-config", fh.name],
                                  text=True, capture_output=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("gating/1/name", proc.stderr)

    def test_minimal_config_is_valid(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.errors, [])

    def test_full_config_is_valid(self):
        result = ralph_config.load_and_validate(valid("full.yml"))
        self.assertTrue(result.ok, result.errors)

    def test_shipped_sample_config_validates(self):
        self.assertTrue(os.path.exists(SAMPLE), "a documented sample .ralph.yml must ship")
        result = ralph_config.load_and_validate(SAMPLE)
        self.assertTrue(result.ok, result.errors)

    def test_defaults_are_applied_when_omitted(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertEqual(result.config["branching"]["base"], "main")
        self.assertEqual(result.config["limits"]["max_attempts"], 3)
        self.assertEqual(result.config["limits"]["circuit_breaker"], 2)

    def test_pointer_drift_is_refused_by_default(self):
        # #96: the committed ai-utils pointer is the version that must run.
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertIs(result.config["tooling"]["allow_pointer_drift"], False)

    def test_pointer_drift_can_be_allowed_deliberately(self):
        result = ralph_config.load_and_validate(valid("pointer-drift-allowed.yml"))
        self.assertTrue(result.ok, result.errors)
        self.assertIs(result.config["tooling"]["allow_pointer_drift"], True)

    def test_feature_pattern_default_when_omitted(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.config["branching"]["feature_pattern"],
                         "feature/{issue}-{slug}")

    def test_evidence_folder_default_when_omitted(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        self.assertEqual(result.config["evidence"]["folder"],
                         "docs/evidence/{issue}/")
        self.assertIn("evidence folder: docs/evidence/{issue}/", result.summary())

    def test_a_gating_step_runs_locally_unless_it_says_github(self):
        result = ralph_config.load_and_validate(os.path.join(
            REPO_ROOT, "test", "fixtures", "gating", "deferred.yml"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual([s["runs"] for s in result.config["gating"]],
                         ["github", "local"])
        self.assertEqual(ralph_config.deferred_steps(result.config), ("hil-sim",))
        self.assertIn("gating steps: hil-sim (github), lint", result.summary())
        omitted = ralph_config.load_and_validate(valid("minimal.yml")).config
        self.assertEqual({s["runs"] for s in omitted["gating"]}, {"local"})
        self.assertEqual(ralph_config.deferred_steps(omitted), ())

    def test_the_sample_config_shows_where_a_step_runs(self):
        with open(SAMPLE) as fh:
            self.assertRegex(fh.read(), r"(?m)^    runs: local\b.*github")

    def test_evidence_folder_can_be_configured(self):
        result = ralph_config.load_and_validate(valid("evidence-folder.yml"))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.config["evidence"]["folder"], "proof/story-{issue}")

    def test_explicit_values_override_defaults(self):
        result = ralph_config.load_and_validate(valid("full.yml"))
        self.assertEqual(result.config["limits"]["max_attempts"], 5)
        self.assertEqual(result.config["limits"]["circuit_breaker"], 3)

    def test_summary_mentions_key_settings(self):
        result = ralph_config.load_and_validate(valid("full.yml"))
        summary = result.summary()
        self.assertIn("base branch: main", summary)
        self.assertIn("build", summary)
        self.assertIn("test", summary)

    def test_summary_includes_the_feature_pattern(self):
        result = ralph_config.load_and_validate(valid("minimal.yml"))
        summary = result.summary()
        self.assertIn("feature/{issue}-{slug}", summary)
        self.assertNotIn("rescue", summary)


class InvalidConfigTests(unittest.TestCase):
    def _assert_invalid_mentioning(self, fixture, needle):
        result = ralph_config.load_and_validate(invalid(fixture))
        self.assertFalse(result.ok)
        self.assertTrue(result.errors)
        joined = "\n".join(result.errors)
        self.assertIn(needle, joined,
                      "expected an error mentioning %r, got: %s" % (needle, joined))

    def test_missing_gating_is_rejected(self):
        self._assert_invalid_mentioning("missing-gating.yml", "gating")

    def test_a_non_boolean_pointer_drift_is_rejected(self):
        self._assert_invalid_mentioning("bad-pointer-drift.yml", "tooling/allow_pointer_drift")

    def test_a_gating_step_running_anywhere_else_is_rejected(self):
        self._assert_invalid_mentioning("bad-gating-runs.yml", "gating/0/runs: ")

    def test_bad_afk_merge_is_rejected(self):
        self._assert_invalid_mentioning("bad-afk-merge.yml", "afk_merge")

    def test_feature_pattern_missing_issue_placeholder_is_rejected(self):
        self._assert_invalid_mentioning("bad-feature-pattern.yml", "feature_pattern")

    def test_an_unusable_evidence_folder_is_rejected(self):
        """One folder per Story, inside the repository it is evidence for."""
        with open(valid("minimal.yml")) as fh:
            minimal = fh.read()
        for folder in ("docs/evidence/", "docs/{issue}-{slug}/", "/tmp/{issue}/",
                       "../evidence/{issue}/"):
            with self.subTest(folder=folder), tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, ".ralph.yml")
                with open(path, "w") as fh:
                    fh.write(minimal + "\nevidence:\n  folder: '%s'\n" % folder)
                result = ralph_config.load_and_validate(path)
                self.assertFalse(result.ok)
                self.assertIn("evidence/folder", result.errors[0])

    def test_a_committed_rescue_pattern_is_now_an_unknown_key(self):
        """PRD #69: reset-on-block no longer creates a rescue branch.

        The key is refused rather than accepted-and-ignored, so a repository
        that still carries it is told once, by name, instead of quietly
        keeping a setting that governs nothing.
        """
        self._assert_invalid_mentioning("removed-rescue-pattern.yml",
                                        "rescue_pattern")

    def test_wrong_types_are_rejected(self):
        self._assert_invalid_mentioning("wrong-types.yml", "max_attempts")

    def test_label_override_is_rejected(self):
        # The canonical state:/type:/prio: label scheme is mandated, not overridable.
        self._assert_invalid_mentioning("label-override.yml", "labels")

    def test_empty_config_is_rejected(self):
        result = ralph_config.load_and_validate(invalid("empty.yml"))
        self.assertFalse(result.ok)
        self.assertTrue(result.errors)


class MissingConfigTests(unittest.TestCase):
    def test_missing_file_fails_loud(self):
        result = ralph_config.load_and_validate(os.path.join(FIXTURES, "does-not-exist.yml"))
        self.assertFalse(result.ok)
        joined = "\n".join(result.errors).lower()
        self.assertIn("not found", joined)


class CliTests(unittest.TestCase):
    def _run(self, path):
        return subprocess.run(
            [RALPH, "--check-config", path],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def test_check_config_exits_zero_for_valid(self):
        proc = self._run(valid("full.yml"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())

    def test_check_config_exits_nonzero_for_invalid(self):
        proc = self._run(invalid("bad-afk-merge.yml"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"afk_merge", proc.stdout)

    def test_check_config_exits_nonzero_for_missing(self):
        proc = self._run(os.path.join(FIXTURES, "does-not-exist.yml"))
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
