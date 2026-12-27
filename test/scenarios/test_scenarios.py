"""The scenario tier (#87, PRD #85): every world in `worlds/` run through the
real Tick, plus contract tests for the harness's own fakes.

A scenario test is generated per world file, so adding a scenario means adding
a fixture, never harness code.
"""
import json
import os
import subprocess
import sys
import unittest

import harness

sys.path.insert(0, os.path.join(harness.REPO_ROOT, "lib"))
import ralph_ledger  # noqa: E402
import ralph_review  # noqa: E402


def _scenario_test(spec):
    defect = spec.get("known_defect")
    name = spec["name"]

    def test(self):
        if defect is None:
            result = harness.run_scenario(json.loads(json.dumps(spec)))
            self.assertLessEqual(result.ticks, spec["ticks"])
            return
        # A world may be committed red ahead of its fix (PRD #85: every Loop
        # bug is reproduced as a scenario first). It must stay red for the
        # named reason -- any other failure is a real one -- and once it goes
        # green the Story that fixed it has to remove the declaration.
        try:
            harness.run_scenario(json.loads(json.dumps(spec)))
        except harness.ScenarioFailure as exc:
            self.assertIn(defect.get("failure")
                          or "invariant %s violated" % defect["invariant"], str(exc))
        else:
            self.fail("%s now passes: %s is fixed, remove known_defect from the world"
                      % (name, defect["story"]))
    test.__doc__ = spec.get("description")
    return test


class Scenarios(unittest.TestCase):
    pass


for _name in harness.all_worlds():
    for _spec in harness.variants(harness.load(_name)):
        setattr(Scenarios, "test_" + _spec["name"], _scenario_test(_spec))


class HappyPathIsReallyDriven(unittest.TestCase):
    """What the one happy-path run left behind, beyond "the Story closed"."""

    @classmethod
    def setUpClass(cls):
        cls.result = harness.run_scenario(harness.load("afk_happy_path"), keep=True)
        cls.world = cls.result.world
        cls.state = cls.world.state()
        cls.calls = cls.world.calls()

    @classmethod
    def tearDownClass(cls):
        cls.world.cleanup()

    def test_the_story_pull_request_merged_into_the_base_on_the_remote(self):
        (pr,) = self.state["pulls"].values()
        self.assertEqual(pr["state"], "MERGED")
        base = subprocess.run(
            ["git", "--git-dir", self.world.remote, "rev-parse", "refs/heads/main"],
            stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
        self.assertEqual(base, pr["mergeCommit"])

    def test_both_roles_ran_their_configured_provider_and_prompt_was_recorded(self):
        agents = [c for c in self.calls if c["tool"] not in ("gh", "git")]
        self.assertEqual([(c["tool"], c["role"], c["phase"]) for c in agents],
                         [("claude", "implementation", "iteration"), ("codex", "review", "review")])
        self.assertIn("Next action: start #1", agents[0]["prompt"])
        self.assertIn("Exact head commit:", agents[1]["prompt"])

    def test_the_review_status_is_bound_to_the_merged_head(self):
        (pr,) = self.state["pulls"].values()
        statuses = self.state["statuses"][pr["mergedHeadOid"]]
        self.assertEqual([(s["context"], s["state"]) for s in statuses],
                         [("ralph/model-review", "success")])


class EvidenceReachesThePullRequest(unittest.TestCase):
    """#194: golf_practice #45 parked on a human to attach its screenshots."""

    def test_committed_screenshots_are_shown_and_no_human_is_asked(self):
        result = harness.run_scenario(
            harness.load("evidence_reaches_the_pull_request"), keep=True)
        self.addCleanup(result.world.cleanup)
        (pr,) = result.world.state()["pulls"].values()
        _, section = pr["body"].split("\n## Evidence\n")
        blob = r"https://\S+/blob/%s/docs/evidence/1/" % pr["mergedHeadOid"]
        self.assertRegex(section, r"!\[greeting\.png\]\(%sgreeting\.png\?raw=true\)" % blob)
        self.assertRegex(section, r"- \[run\.txt\]\(%srun\.txt\)" % blob)
        calls = result.world.calls()
        self.assertEqual([c["phase"] for c in calls if c["tool"] not in ("gh", "git")],
                         ["iteration", "review"])
        self.assertFalse([c for c in calls if c["tool"] == "gh"
                          and "--add-label" in c["argv"] and "needs-human" in
                          c["argv"][c["argv"].index("--add-label") + 1]])


class CriteriaMappingFollowsTheHead(unittest.TestCase):
    """#206: the reviewer and the pull request read the mapping of one revision."""

    def test_the_bundle_and_the_pull_request_show_each_heads_own_mapping(self):
        result = harness.run_scenario(
            harness.load("criteria_mapping_follows_the_head"), keep=True)
        self.addCleanup(result.world.cleanup)
        calls = result.world.calls()
        body, reviewed = "", []
        for call in calls:
            if call["tool"] == "gh" and "--body" in call["argv"] and (
                    call["argv"][:2] in (["pr", "create"], ["pr", "edit"])):
                body = call["argv"][call["argv"].index("--body") + 1]
            elif call.get("phase") == "review":
                reviewed.append((call["head"], call["prompt"], body))
        self.assertEqual(len(reviewed), 2)
        self.assertNotEqual(reviewed[0][0], reviewed[1][0])
        for (head, prompt, shown), command in zip(
                reviewed, ("`cat story-1.txt`", "`cat test-story-1.txt`")):
            mapping = shown.split("## Criteria Mapping\n")[1].split("<!--")[0].strip()
            self.assertIn("- Command: " + command, mapping)
            self.assertIn("/blob/%s/docs/evidence/1/criteria.yml" % head, mapping)
            self.assertIn(mapping, prompt)
        (pr,) = result.world.state()["pulls"].values()
        self.assertEqual(pr["body"], reviewed[1][2])


class DeferredGateWaitsForGitHub(unittest.TestCase):
    """#216: what each Review Agent was told about CI when it was launched."""

    def run_world(self, **changes):
        spec = harness.load("deferred_gate_waits_for_github")
        spec["config"]["gating"][0].update(changes.pop("step", {}))
        spec["github"].update(changes.pop("github", {}))
        spec["config"]["review"].update(changes.pop("review", {}))
        spec.update(changes)
        result = harness.run_scenario(spec, keep=True)
        self.addCleanup(result.world.cleanup)
        return result, [c for c in result.world.calls() if c.get("phase") == "review"]

    def ci_status(self, call):
        text = call["prompt"].split("## Current CI Status", 1)[1]
        return [entry["conclusion"] for entry in json.loads(
            text.split("```json\n", 1)[1].split("\n```", 1)[0])
            if entry.get("name") == "test"]

    def test_every_reviewed_head_had_already_passed(self):
        result, reviews = self.run_world()
        (pr,) = result.world.state()["pulls"].values()
        self.assertEqual(pr["state"], "MERGED")
        self.assertEqual(len({c["head"] for c in reviews}), 2)
        self.assertEqual([self.ci_status(c) for c in reviews], [["SUCCESS"]] * 2)

    def test_a_local_step_is_reviewed_while_ci_still_runs(self):
        _, reviews = self.run_world(step={"runs": "local", "run": "true"})
        self.assertEqual(self.ci_status(reviews[0]), [None])

    def test_a_failing_check_is_repaired_and_never_reviewed(self):
        # #228: the same check on every head, so the Attempts run out.
        red = {"ci": [{"__typename": "CheckRun", "name": "test",
                       "status": "COMPLETED", "conclusion": "FAILURE"}],
               "ci_pending_reads": 0}
        result, reviews = self.run_world(
            github=red, ticks=1, expect={"1": "blocked"})
        self.assertEqual(reviews, [])
        self.assertIn("repair", [c.get("phase") for c in result.world.calls()])

    def test_a_red_check_is_repaired_and_only_the_green_head_is_reviewed(self):
        # #217: ai-utils' own setup, from a red deferred check to the merge.
        result, reviews = self.run_world(
            github={"ci_red_heads": 1}, ticks=1,
            agents={"implementation": "cooperative", "review": "cooperative"})
        calls = [c for c in result.world.calls() if c.get("phase")]
        self.assertEqual([c["phase"] for c in calls],
                         ["iteration", "repair", "review"])
        state = result.world.state()
        (pr,) = state["pulls"].values()
        red, green = state["ci_heads"]
        self.assertEqual(calls[1]["head"], red)
        self.assertEqual(reviews[0]["head"], green)
        self.assertEqual(self.ci_status(reviews[0]), ["SUCCESS"])
        self.assertEqual((pr["state"], pr["mergedHeadOid"]), ("MERGED", green))

    def test_an_unfinished_check_is_never_reviewed_and_the_log_says_why(self):
        result, reviews = self.run_world(
            github={"ci_pending_reads": 10 ** 6}, review={"wait_minutes": 0.05},
            ticks=1, expect={"1": "in-review"})
        self.assertEqual(reviews, [])
        self.assertIn("checks/test: pending", result.outputs[0])


class RunnerGoesRed(unittest.TestCase):
    def test_a_story_short_of_its_expected_state_fails_the_scenario(self):
        spec = harness.load("afk_happy_path")
        spec.update(ticks=1, expect={"1": "blocked"})
        with self.assertRaises(harness.ScenarioFailure) as caught:
            harness.run_scenario(spec)
        self.assertIn("#1 expected blocked", str(caught.exception))


class NegotiationIsReallyDriven(unittest.TestCase):
    """What a request-changes -> fix -> re-review negotiation left on GitHub."""

    @classmethod
    def setUpClass(cls):
        cls.result = harness.run_scenario(harness.load("negotiation_fix"), keep=True)
        cls.world = cls.result.world
        cls.state = cls.world.state()
        cls.calls = cls.world.calls()
        (cls.pr,) = cls.state["pulls"].values()

    @classmethod
    def tearDownClass(cls):
        cls.world.cleanup()

    def test_two_rounds_were_reviewed_at_two_heads(self):
        heads = [r["commit_id"] for r in self.pr["reviews"]]
        self.assertEqual(len(heads), 2)
        self.assertNotEqual(heads[0], heads[1])
        self.assertEqual(heads[1], self.pr["mergedHeadOid"])

    def test_the_finding_thread_got_a_reply_and_the_pr_a_response(self):
        thread = [c for c in self.pr["reviewComments"] if c["in_reply_to_id"] is None]
        replies = [c for c in self.pr["reviewComments"] if c["in_reply_to_id"]]
        self.assertEqual(len(thread), 1)
        self.assertTrue(thread[0]["body"].startswith("**F-1**"))
        self.assertEqual([r["in_reply_to_id"] for r in replies], [thread[0]["id"]])
        self.assertTrue(any("accepted" in c["body"] for c in self.pr["comments"]))

    def test_each_role_was_told_the_round_and_head_it_acted_on(self):
        told = [(c["phase"], c["round"]) for c in self.calls if c["tool"] not in ("gh", "git")]
        self.assertEqual(told, [("iteration", None), ("review", 1),
                                ("response", 1), ("review", 2)])
        response = next(c for c in self.calls if c.get("phase") == "response")
        self.assertIn("## Open findings (round 1", response["prompt"])
        self.assertIn("--model", response["argv"])

    def test_the_response_names_the_model_that_ran_as_the_ledger_does(self):
        # #94: read from the same run as the rest of the negotiation.
        story = self.state["issues"]["1"]
        response = next(c for c in self.calls if c.get("phase") == "response")
        launched = response["model"]
        record = ralph_review.latest_response(story["comments"], response["head"])
        _, events = ralph_ledger.find_ledger(story["comments"])
        ledger = [e["model"] for e in events if e["phase"] == "response"]
        self.assertEqual(record["model"], launched)
        self.assertEqual(ledger, [launched])
        self.assertTrue(any("Implementing model: `%s`" % launched in c["body"]
                            for c in self.pr["comments"]))


class ResponseRounds(unittest.TestCase):
    """#94: what counts as an answer."""

    def run_world(self, name, **agents):
        spec = harness.load(name)
        spec["agents"] = dict(spec["agents"], **agents)
        if agents:
            spec["expect"] = next(case["expect"] for slot in spec["matrix"].values()
                                  for profile, case in slot.items()
                                  if profile == list(agents.values())[0])
        result = harness.run_scenario(spec, keep=True)
        self.addCleanup(result.world.cleanup)
        return result.world.state(), result.world.calls()

    def test_a_no_op_answer_is_refused_and_escalated_in_the_same_tick(self):
        state, calls = self.run_world("negotiation_fix", response="literal-noop")
        story = state["issues"]["1"]
        self.assertIn("needs-human", story["labels"])
        self.assertIn("was not answered", story["comments"][-1]["body"])
        (pr,) = state["pulls"].values()
        self.assertEqual(len(pr["reviews"]), 1)             # no round was spent on it
        self.assertFalse(any("ralph-review-response" in c["body"]
                             for c in story["comments"]))

    def test_a_dispute_without_a_commit_is_still_an_answer_and_re_reviewed(self):
        state, calls = self.run_world("negotiation_dispute")
        (pr,) = state["pulls"].values()
        heads = [r["commit_id"] for r in pr["reviews"]]
        self.assertEqual(len(heads), 3)
        self.assertEqual(len(set(heads)), 1)                # re-reviewed, same head
        # The default budget: two answers, and the third review escalates (#163).
        self.assertEqual([(c["phase"], c["round"]) for c in calls
                          if c["tool"] not in ("gh", "git")],
                         [("iteration", None), ("review", 1), ("response", 1),
                          ("review", 2), ("response", 2), ("review", 3)])


class AStoryWithoutCi(unittest.TestCase):
    def test_the_operator_is_told_which_check_never_reported(self):
        result = harness.run_scenario(
            harness.load("story_without_ci_stays_in_review"), keep=True)
        self.addCleanup(result.world.cleanup)
        self.assertIn("no check named test reported", result.outputs[-1])
        self.assertEqual([pr["state"] for pr in result.world.state()["pulls"].values()],
                         ["OPEN"])


class SuperprojectPointer(unittest.TestCase):
    """#96, #146: the ai-utils that runs is the one the Superproject commits."""

    def tick(self, name):
        world = harness.World(harness.load(name))
        self.addCleanup(world.cleanup)
        return world, world.tick()

    def git(self, world, *args, cwd=None):
        return subprocess.run(["git"] + list(args), cwd=cwd or world.checkout, env=world.env,
                              stdout=subprocess.PIPE, text=True, check=True).stdout.strip()

    def test_a_moved_checkout_has_no_effect_the_pinned_commit_runs(self):
        # ADR-0009: the submodule checkout carries a commit and edits that
        # cannot select work; the Tick runs a frozen copy of the pin instead.
        world, proc = self.tick("pointer_drift")
        pinned = self.git(world, "ls-tree", "HEAD", "ai-utils").split()[2]
        home = os.path.join(world.checkout, "ai-utils")
        copy = os.path.join(home, ".git", "ralph-tooling", pinned)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("the moved checkout ran", proc.stdout)
        self.assertIn("running the superproject Tooling Commit %s from %s"
                      % (pinned, copy), proc.stdout)
        self.assertIn("matches the committed pointer", proc.stdout)
        self.assertEqual(self.git(world, "rev-parse", "HEAD", cwd=copy), pinned)
        self.assertNotEqual(self.git(world, "rev-parse", "HEAD", cwd=home), pinned)
        self.assertTrue(any(c["tool"] not in ("gh", "git") for c in world.calls()))

    def test_a_pin_failing_preflight_is_refused_before_anything_moves(self):
        world = harness.World(harness.load("pointer_pin_fails_preflight"))
        self.addCleanup(world.cleanup)
        home = os.path.join(world.checkout, "ai-utils")
        # A Superproject never falls back (#148), even to a commit that passed.
        good = self.git(world, "rev-parse", "HEAD~2", cwd=home)
        copies = os.path.join(home, ".git", "ralph-tooling")
        os.makedirs(copies)
        with open(os.path.join(copies, "last-known-good"), "w") as fh:
            fh.write(good + "\n")
        proc = world.tick()
        pinned = self.git(world, "ls-tree", "HEAD", "ai-utils").split()[2]
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("pinned at ai-utils (%s) fails preflight at the config check"
                      % pinned, proc.stdout)
        self.assertNotIn("Last-Known-Good", proc.stdout)
        self.assertFalse(os.path.exists(os.path.join(copies, good)))
        self.assertEqual([c for c in world.calls() if c["tool"] not in ("gh", "git")], [])
        self.assertFalse(any(c["argv"][:2] == ["issue", "edit"] for c in world.calls()))

    def test_an_allowed_drift_is_logged_and_proceeds(self):
        world, proc = self.tick("pointer_drift_allowed")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("WARNING: running a mismatched ai-utils", proc.stdout)


class FakeGhContract(unittest.TestCase):
    """The fake remembers, follows the remote, and fails closed."""

    def setUp(self):
        self.world = harness.World(harness.load("afk_happy_path"))
        self.addCleanup(self.world.cleanup)

    def gh(self, *args):
        proc = self.world.gh(*args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_writes_are_visible_to_later_reads(self):
        self.gh("issue", "comment", "1", "--body", "hello")
        self.gh("issue", "edit", "1", "--add-label", "state:in-progress",
                "--remove-label", "state:ready")
        view = json.loads(self.gh("issue", "view", "1", "--json", "labels,comments"))
        self.assertEqual([c["body"] for c in view["comments"]], ["hello"])
        names = [label["name"] for label in view["labels"]]
        self.assertIn("state:in-progress", names)
        self.assertNotIn("state:ready", names)

    def test_an_unknown_label_is_refused_like_github(self):
        proc = self.world.gh("issue", "edit", "1", "--add-label", "no-such-label")
        self.assertNotEqual(proc.returncode, 0)

    def test_pull_request_head_follows_the_remote_branch(self):
        env, checkout = self.world.env, self.world.checkout

        def git(*args):
            return subprocess.run(["git"] + list(args), cwd=checkout, env=env, check=True,
                                  stdout=subprocess.PIPE, text=True).stdout.strip()

        def commit_and_push(text):
            with open(os.path.join(checkout, "f.txt"), "a") as fh:
                fh.write(text)
            git("add", "f.txt")
            git("commit", "-qm", text)
            git("push", "-q", "origin", "HEAD:refs/heads/topic")
            return git("rev-parse", "HEAD")

        git("checkout", "-qb", "topic")
        first = commit_and_push("one\n")
        self.gh("pr", "create", "--base", "main", "--head", "topic",
                "--title", "t", "--body", "b")
        view = lambda: json.loads(self.gh("pr", "view", "2", "--json", "headRefOid"))
        self.assertEqual(view()["headRefOid"], first)
        second = commit_and_push("two\n")
        self.assertEqual(view()["headRefOid"], second)

    def test_an_unemulated_subcommand_fails_naming_the_call(self):
        proc = self.world.gh("gist", "list")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unemulated gh call: gh gist list", proc.stderr)

    def test_an_unemulated_api_route_or_flag_fails_too(self):
        for args in (("api", "repos/{owner}/{repo}/branches"),
                     ("issue", "view", "1", "--json", "labels", "--web")):
            proc = self.world.gh(*args)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertIn("unemulated gh call", proc.stderr)

    def test_the_harness_fails_a_scenario_that_made_an_unemulated_call(self):
        # The Loop swallows some gh failures on purpose, so the harness must
        # read the call log rather than rely on an exit code surfacing.
        self.world.gh("gist", "list")
        with self.assertRaises(harness.ScenarioFailure) as caught:
            harness.check_calls(self.world, 1, "")
        self.assertIn("gist", str(caught.exception))

    def test_every_call_is_logged(self):
        self.world.gh("issue", "view", "1", "--json", "number")
        self.world.gh("gist", "list")
        self.assertEqual([c["argv"][:2] for c in self.world.calls()],
                         [["issue", "view"], ["gist", "list"]])


if __name__ == "__main__":
    unittest.main()
