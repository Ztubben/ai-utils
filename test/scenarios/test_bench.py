"""Agent Bench Verification through the real Tick (#185, #186, #187, ADR-0012)."""
import json
import os
import re
import tempfile
import unittest
from unittest import mock

import harness
import invariants
import ralph_bench

FEATURE = {"number": 10, "title": "The salutations Feature", "labels": ["prd"],
           "body": "## Problem\nNo salutations.\n\nDepends on: None\n"}
# Keeps the Feature open, so the test is about the Story and not integration.
SIBLING = {"number": 2, "title": "Add the farewell",
           "labels": ["type:afk", "prio:2", "state:ready", "needs-human"],
           "body": "## Acceptance Criteria\n- [ ] it exists\n\nParent: #10\nDepends on: None\n"}

# An `update` hook: the best-effort cleanup after the first merge fails once.
REFUSE_FIRST_DELETION = """#!/bin/sh
case "$1 $3" in
  refs/heads/ralph/*" 0000000000000000000000000000000000000000")
    [ -e refused ] || { touch refused; exit 1; } ;;
esac
"""


def world_spec(**over):
    spec = harness.load("hil_bench_agent_passes")
    spec.update(over)
    return spec


class BenchAgent(unittest.TestCase):
    def run_world(self, spec):
        result = harness.run_scenario(spec, keep=True)
        self.addCleanup(result.world.cleanup)
        self.world = result.world
        self.state = result.world.state()
        self.story = self.state["issues"]["1"]
        self.bodies = [c["body"] for c in self.story["comments"]]
        self.agents = [c for c in result.world.calls() if c["tool"] not in ("gh", "git")]
        return result

    def bench_runs(self):
        return [c for c in self.agents if c["phase"] == "bench"]

    def assert_passed_at(self, anchor):
        """One report, then one closing comment naming the model and the anchor."""
        (report,) = [b for b in self.bodies if b.startswith("<!-- ralph-bench-report:v1")]
        self.assertTrue(report.startswith(ralph_bench.REPORT_MARKER_TEMPLATE % anchor))
        self.assertIn("Observed step 2.", report)
        (closing,) = [b for b in self.bodies if b.startswith("Bench-verified")]
        self.assertIn("codex-scenario", closing)
        self.assertIn(anchor, closing)
        self.assertEqual(self.story["state"], "CLOSED")

    def test_the_review_model_runs_the_procedure_at_the_anchor(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md") as instructions:
            instructions.write("Serial port: /dev/ttyBENCH0. Never open relay 3.\n")
            instructions.flush()
            spec = world_spec()
            spec["config"]["bench"]["instructions"] = instructions.name
            self.run_world(spec)
        (run,) = self.bench_runs()
        (pull,) = self.state["pulls"].values()
        self.assertEqual((run["tool"], run["model"]), ("codex", "codex-scenario"))
        # The scripted agent reports the commit it finds checked out, and Ralph
        # refuses a report about any commit but the anchor.
        self.assertEqual(run["head"], pull["mergedHeadOid"])
        self.assertIn("1. Flash the board.\n2. Read the greeting on the serial port.",
                      run["prompt"])
        self.assertIn("Serial port: /dev/ttyBENCH0. Never open relay 3.", run["prompt"])
        self.assertEqual(pull["state"], "MERGED")
        self.assert_passed_at(run["head"])

    def test_a_feature_story_is_verified_at_its_merge_and_closed(self):
        spec = world_spec()
        story = spec["github"]["issues"][0]
        story["body"] = story["body"].replace("Parent: None", "Parent: #10")
        spec["github"]["issues"] += [dict(FEATURE), dict(SIBLING)]
        self.run_world(spec)
        (run,) = self.bench_runs()
        self.assert_passed_at(run["head"])

    def test_an_invalid_report_records_nothing_and_is_retried(self):
        spec = world_spec(expect={"1": "awaiting-bench"}, ticks=3)
        spec["agents"]["bench"] = "invalid-output"
        spec["steps"] = [{"slot": "1", "action": "tick"}] * 3
        self.run_world(spec)
        self.assertGreaterEqual(len(self.bench_runs()), 2)
        self.assertFalse([b for b in self.bodies if "ralph-bench-report" in b])
        self.assertNotIn("needs-human", self.story["labels"])
        self.assertFalse([label for label in self.story["labels"] if "attempt" in label])

    def test_a_continuing_run_waits_for_its_next_check_and_then_goes_on(self):
        spec = world_spec(expect={"1": "awaiting-bench"}, ticks=3)
        spec["agents"]["bench"] = "bench-soak"
        spec["steps"] = [{"slot": "1", "action": "tick"}] * 3
        result = self.run_world(spec)
        # Two more Ticks ran after the one that started the soak.
        self.assertEqual(len(self.bench_runs()), 1, "#1 was selected again before it was due")
        first = self.bench_runs()[0]
        self.assertNotIn("SOAK-RUN-1", first["prompt"])
        (report,) = [c for c in self.story["comments"]
                     if c["body"].startswith("<!-- ralph-bench-report:v1")]
        self.assertNotIn("needs-human", self.story["labels"])
        due = re.search(r'"next_check": "([^"]+)"', report["body"]).group(1)
        self.assertIn("bench #1 is not due until %s" % due, result.outputs[-1])

        # A week goes by: the recorded time is now in the past.
        world = result.world
        report["body"] = report["body"].replace(due, "2026-01-08T00:00:00Z")
        with open(world.state_path, "w") as fh:
            json.dump(self.state, fh)
        tick = world.tick()
        harness.check_calls(world, 4, tick.stdout)
        runs = [c for c in world.calls() if c.get("phase") == "bench"]
        self.assertEqual(len(runs), 2)
        self.assertIn("SOAK-RUN-1", runs[-1]["prompt"])
        self.assertEqual(world.state()["issues"]["1"]["state"], "CLOSED")

    def test_a_human_verified_project_launches_nothing(self):
        for bench in ({"verifier": "human"}, None):
            with self.subTest(bench):
                spec = world_spec(expect={"1": "awaiting-bench"}, ticks=2)
                spec["config"].pop("bench")
                if bench:
                    spec["config"]["bench"] = bench
                spec["steps"] = [{"slot": "1", "action": "tick"}] * 2
                self.run_world(spec)
                self.assertEqual(self.bench_runs(), [])

    def test_a_bench_failed_feature_story_is_reworked_on_a_fresh_pull_request(self):
        self.rework_a_feature_story()

    def test_the_rework_is_fresh_when_the_merged_branch_survived_on_origin(self):
        build = harness.World._build

        def refusing_the_first_deletion(world):
            build(world)
            hook = os.path.join(world.remote, "hooks", "update")
            with open(hook, "w") as fh:
                fh.write(REFUSE_FIRST_DELETION)
            os.chmod(hook, 0o755)

        with mock.patch.object(harness.World, "_build", refusing_the_first_deletion):
            self.rework_a_feature_story()
        self.assertTrue(os.path.exists(os.path.join(self.world.remote, "refused")))

    def rework_a_feature_story(self):
        spec = harness.load("hil_bench_agent_fails")
        story = spec["github"]["issues"][0]
        story["body"] = story["body"].replace("Parent: None", "Parent: #10")
        spec["github"]["issues"] += [dict(FEATURE), dict(SIBLING)]
        self.run_world(spec)
        failed, passed = [run["head"] for run in self.bench_runs()]
        (reason,) = [b for b in self.bodies if b.startswith(ralph_bench.BENCH_FAIL_PREFIX)]
        self.assertIn(failed, reason)
        self.assertIn("Step 2 is failed here.", reason)
        self.assertNotIn("Observed step 1.", reason)
        first, second = sorted(self.state["pulls"].values(), key=lambda p: p["number"])
        self.assertEqual((first["state"], second["state"]), ("MERGED", "MERGED"))
        self.assertEqual(first["headRefName"], second["headRefName"])
        # The rework starts from the Feature tip that holds the failed work, not
        # from the leftover of the branch that was squashed into it.
        rework = [c for c in self.agents if c["phase"] == "iteration"][1]
        tip_before_rework = harness._git(
            ["--git-dir", self.world.remote, "rev-parse", second["baseRefName"] + "^"],
            self.world.checkout, self.world.env).strip()
        self.assertEqual(rework["checkout"], tip_before_rework)
        self.assertNotEqual(passed, failed)
        self.assertEqual(self.story["state"], "CLOSED")

    def test_only_a_person_step_parks_the_story_until_they_put_it_back(self):
        spec = world_spec()
        spec["agents"]["bench"] = "bench-needs-person"
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        watch = invariants.Watch(world)
        watch.check()

        def tick(final=False):
            proc = world.tick()
            self.assertEqual(proc.returncode, 0, proc.stdout)
            harness.check_calls(world, 1, proc.stdout)
            self.assertEqual(watch.check(final=final), [])

        def runs():
            return [c for c in world.calls() if c.get("phase") == "bench"]

        for _ in range(4):
            tick()
        # Parked on the first bench run, and left alone by every later pass.
        self.assertEqual(len(runs()), 1)
        self.assertIn("None: this is the first run", runs()[0]["prompt"])
        state = world.state()
        issue = state["issues"]["1"]
        self.assertIn("state:awaiting-bench", issue["labels"])
        self.assertIn("needs-human", issue["labels"])
        (asked,) = [c["body"] for c in issue["comments"] if "@maintainer" in c["body"]]
        self.assertIn("Read the greeting on the serial port.", asked)
        self.assertNotIn("Flash the board.", asked)

        issue["labels"].remove("needs-human")
        issue["comments"].append(dict(issue["comments"][-1],
                                      body="I looked: the greeting is there."))
        with open(world.state_path, "w") as fh:
            json.dump(state, fh)
        tick(final=True)
        again = runs()[1]
        self.assertEqual(len(runs()), 2)
        self.assertIn("Step 2 is needs-human here.", again["prompt"])
        self.assertIn("> I looked: the greeting is there.", again["prompt"])
        self.assertEqual(again["head"], runs()[0]["head"])
        self.assertEqual(world.state()["issues"]["1"]["state"], "CLOSED")


class OneBenchClaim(unittest.TestCase):
    """#188: the Bench Claim's edges. The ordinary hand-over between two Slots is
    the world `two_slots_one_bench`."""

    def world(self, spec):
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        return world

    def step(self, world, slot, action, **more):
        proc = world.step(dict(more, slot=slot, action=action))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 0, proc.stdout)
        return proc.stdout

    def claims(self, world):
        return harness._git(["--git-dir", world.remote, "for-each-ref",
                             "--format=%(refname)", "refs/ralph/claims/"],
                            world.checkout, world.env).split()

    def reports(self, world, number):
        return [c for c in world.state()["issues"][number]["comments"]
                if c["body"].startswith("<!-- ralph-bench-report:v1")]

    def test_a_run_whose_bench_claim_was_taken_over_reports_nothing(self):
        # Stepped by hand: once the Claim is lost two runs do overlap, which
        # is what `one-bench-agent` forbids and why the report is discarded.
        world = self.world(harness.load("two_slots_one_bench"))
        self.step(world, "1", "tick", pause="bench-run")
        self.assertEqual(world.paused_story("1"), 1)
        self.assertIn("refs/ralph/claims/bench", self.claims(world))
        self.step(world, "1", "expire", claim="bench")
        self.step(world, "2", "tick")
        self.assertEqual(len(self.reports(world, "2")), 1)
        output = self.step(world, "1", "resume")
        self.assertIn("the Bench Claim is no longer held by", output)
        self.assertIn("bench run for #1 reached no verdict", output)
        story = world.state()["issues"]["1"]
        self.assertEqual(self.reports(world, "1"), [])
        self.assertEqual(story["state"], "OPEN")
        self.assertIn("state:awaiting-bench", story["labels"])
        self.assertNotIn("needs-human", story["labels"])
        self.assertEqual(self.claims(world), [])
        self.step(world, "1", "tick")
        self.assertEqual(world.state()["issues"]["1"]["state"], "CLOSED")

    def test_a_bench_claim_lost_before_the_launch_launches_no_agent(self):
        # F-1 of PR #241 round 1: Slot 1 sleeps while it checks out the anchor.
        world = self.world(harness.load("two_slots_one_bench"))

        def bench_runs():
            return [(c["slot"], c["story"]) for c in world.calls()
                    if c.get("phase") == "bench"]
        self.step(world, "1", "tick", pause="bench-checkout")
        self.assertEqual(world.paused_story("1"), 1)
        self.step(world, "1", "expire", claim="bench")
        self.step(world, "2", "tick", pause="bench-run")
        self.assertEqual(world.paused_story("2"), 2)
        # Slot 2's Bench Agent is on the bench for all of this.
        output = self.step(world, "1", "resume")
        self.assertIn("the Bench Claim held by", output)
        self.assertIn("bench run for #1 reached no verdict", output)
        self.assertEqual(bench_runs(), [])
        self.assertEqual(self.reports(world, "1"), [])
        story = world.state()["issues"]["1"]
        self.assertEqual(story["state"], "OPEN")
        self.assertIn("state:awaiting-bench", story["labels"])
        self.assertNotIn("needs-human", story["labels"])
        self.assertIn("refs/ralph/claims/bench", self.claims(world))
        # The run that held the bench is unharmed, and #1 is verified later.
        self.step(world, "2", "resume")
        self.assertEqual(len(self.reports(world, "2")), 1)
        self.step(world, "1", "tick")
        self.assertEqual(world.state()["issues"]["1"]["state"], "CLOSED")
        self.assertEqual(sorted(story for _, story in bench_runs()), [1, 2])

    def test_the_bench_claim_is_released_whatever_the_outcome(self):
        for profile in ("cooperative", "invalid-output", "session-limit"):
            with self.subTest(profile):
                spec = world_spec()
                spec["agents"]["bench"] = profile
                world = self.world(spec)
                self.step(world, "1", "tick", pause="bench-run")
                self.assertIn("refs/ralph/claims/bench", self.claims(world))
                output = self.step(world, "1", "resume")
                self.assertIn("released the Bench Claim", output)
                self.assertEqual(self.claims(world), [])


if __name__ == "__main__":
    unittest.main()
