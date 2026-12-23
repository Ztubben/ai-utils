"""Replaying historical Stories against model pairings (#205).

Everything here runs the real `ralph --replay` against a throwaway repository
and scripted provider CLIs: no credentials, no network, no model.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402
import ralph_replay  # noqa: E402

RALPH = os.path.join(REPO_ROOT, "bin", "ralph")

CONFIG = """\
version: 1
branching: {base: main}
gating: [{name: test, run: "true"}]
notify: {github: someone}
models:
  profiles:
    - {key: opus, provider: claude, model: model-opus}
    - {key: sol, provider: codex, model: model-sol}
    - {key: astra, provider: codex, model: model-astra}
  defaults: {implementation: opus, review: astra}
"""

# Both provider CLIs. What it does is decided by the model it was launched as,
# the role its argv implies, and the files the test left in $FAKE_DIR.
AGENT = r'''#!/usr/bin/env python3
import json, os, re, subprocess, sys, time
name = os.path.basename(sys.argv[0])
argv, prompt = sys.argv[1:], sys.stdin.read()
model = argv[argv.index("--model") + 1]
review = "plan" in argv or "read-only" in argv
fake = os.environ["FAKE_DIR"]
git = lambda *a: subprocess.run(("git",) + a, check=True, text=True,
                                stdout=subprocess.PIPE).stdout.strip()
role = "review" if review else ("respond" if "Ralph Response Prompt" in prompt
                                else "implement")
subprocess.run(["gh", "auth", "status"], check=False)
with open(os.path.join(fake, "launches"), "a") as fh:
    fh.write(json.dumps({
        "model": model, "role": role, "prompt": prompt, "cwd": os.getcwd(),
        "head": git("rev-parse", "HEAD"), "remotes": git("remote"),
        "log": git("log", "--all", "--format=%s"), "status": git("status", "--porcelain"),
        "env": dict(os.environ)}) + "\n")
def done(text, usage=True):
    if name == "claude":
        out = {"result": text}
        if usage:
            out["usage"] = {"input_tokens": 10, "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 5, "output_tokens": 7}
        print(json.dumps(out))
    else:
        print(json.dumps({"item": {"type": "agent_message", "text": text}}))
        if usage:
            print(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 100, "cached_input_tokens": 40,
                "reasoning_output_tokens": 3, "output_tokens": 20}}))
    sys.exit(0)
script = {}
path = os.path.join(fake, "script.json")
if os.path.exists(path):
    script = json.load(open(path)).get(model + "/" + role, {})
if script.get("hang"):
    open(os.path.join(fake, "hanging"), "w").close()
    time.sleep(60)
if script.get("say"):
    done(script["say"], script.get("usage", True))
if script.get("exhausted"):
    print("You've hit your session limit")
    sys.exit(1)
def commit(text, message, *more):
    open("answer.txt", "w").write(text)
    git("add", "answer.txt")
    git("commit", "--allow-empty", "-m", message, *more)
if role == "implement":
    if script.get("handoff") and "HANDOFF-NOTE" not in prompt:
        done("HANDOFF-NOTE: half way")
    commit("wrong\n", "first try")
    done("All green.\nRALPH-STORY-COMPLETE")
head = re.search(r"Exact head commit: (\w+)", prompt).group(1)
round_no = int(re.search(r"Review round: (\d+)", prompt).group(1))
if role == "respond":
    commit("right\n", "fix [F-1]", *(["--amend"] if script.get("rewrite") else []))
    done(json.dumps({"contract": "ralph-response/v1", "head": head, "round": round_no,
        "model": "x", "summary": "fixed", "dispositions": [
            {"id": "F-1", "disposition": "accepted", "note": "fixed"}]}))
wrong = open("answer.txt").read() == "wrong\n"
finding = {"id": "F-1", "blocking": True, "category": "defect",
           "claim": script.get("claim", "The answer is wrong."), "evidence": "answer.txt",
           "requirement": "the answer is right", "verification": "read it",
           "location": {"path": "answer.txt", "line": 1}}
raised = [finding] if wrong or script.get("stubborn") else []
done(json.dumps({"contract": "ralph-review/v1", "head": head, "model": model,
    "round": round_no, "summary": "looked", "findings": raised,
    "verdict": "request_changes" if raised else "approve"}), script.get("usage", True))
'''

FORBIDDEN = '#!/bin/sh\necho "$(basename "$0") $*" >>"$FAKE_DIR/forbidden"\n'


class ReplayFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        self.bin = os.path.join(self.tmp, "bin")
        self.fake = os.path.join(self.tmp, "fake")
        self.out = os.path.join(self.tmp, "out")
        for path in (self.repo, self.bin, self.fake):
            os.mkdir(path)
        for name, body in (("claude", AGENT), ("codex", AGENT), ("systemctl", FORBIDDEN),
                           ("crontab", FORBIDDEN), ("gh", FORBIDDEN)):
            path = os.path.join(self.bin, name)
            self.write(path, body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        self.git("init", "-q", "-b", "main")
        self.write(os.path.join(self.repo, ".ralph.yml"), CONFIG)
        self.base = self.commit("answer.txt", "none\n", "base")
        self.git("checkout", "-q", "-b", "story")
        self.reviewed = self.commit("answer.txt", "wrong\n", "historical patch")
        self.git("checkout", "-q", "main")
        self.write(os.path.join(self.repo, "check.sh"), "grep -qx right answer.txt\n")
        self.git("add", "check.sh")
        self.reference = self.commit("answer.txt", "right\n", "THE-SOLUTION")
        self.case = self.write_case()

    def write(self, path, text):
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def git(self, *args):
        return subprocess.run(
            ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid") + args,
            cwd=self.repo, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()

    def commit(self, name, text, message):
        self.write(os.path.join(self.repo, name), text)
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write_case(self, number=7, **changes):
        case = {"version": 1,
                "story": {"number": number, "title": "Answer it",
                          "body": "## Acceptance Criteria\n\n- [ ] The answer is right\n"},
                "base": self.base, "reference": self.reference,
                "checks": [{"name": "answer", "run": "sh check.sh", "files": ["check.sh"]}],
                "reviewed": {"head": self.reviewed, "confirmed_findings": [
                    {"id": "H-1", "category": "defect", "claim": "The answer is wrong",
                     "path": "answer.txt", "match": ["answer is wrong"]}]}}
        case.update(changes)
        # JSON is YAML, so the fixture needs no second writer.
        return self.write(os.path.join(self.tmp, "%s.yml" % number), json.dumps(case))

    def script(self, **by_agent):
        self.write(os.path.join(self.fake, "script.json"), json.dumps(
            {key.replace("__", "/").replace("_", "-", 1): value
             for key, value in by_agent.items()}))

    def env(self):
        env = dict(os.environ)
        for adapter in ralph_agent.PROVIDERS.values():
            env.pop(adapter.binary_env, None)
        env.update(PATH=self.bin + os.pathsep + env["PATH"], FAKE_DIR=self.fake, TMPDIR=self.tmp,
                   GH_TOKEN="secret", RALPH_SLOT="2", RALPH_CLAIM_ISSUE="7",
                   SSH_AUTH_SOCK="/nowhere")
        return env

    def ralph(self, *args, code=0):
        proc = subprocess.run([RALPH, *args], cwd=self.repo, env=self.env(), text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(proc.returncode, code, proc.stdout)
        return proc.stdout

    def replay(self, *args, code=0, out=None):
        return self.ralph("--replay", self.case, "--out", out or self.out, *args, code=code)

    def launches(self):
        path = os.path.join(self.fake, "launches")
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh]

    def record(self, out=None):
        with open(os.path.join(out or self.out, "replay.json")) as fh:
            return json.load(fh)


REVIEW_BOTH = ("--review-only", "--patch", "reviewed", "--review", "opus", "--review", "astra")


class ReviewOnly(ReplayFixture):
    def test_both_reviewers_get_the_same_evidence_in_fresh_sessions(self):
        self.replay(*REVIEW_BOTH)

        first, second = self.launches()
        self.assertEqual({first["model"], second["model"]}, {"model-opus", "model-astra"})
        self.assertEqual(first["prompt"], second["prompt"])
        self.assertIn("+wrong", first["prompt"])
        self.assertEqual([first["head"], second["head"]], [self.reviewed] * 2)
        self.assertNotEqual(first["cwd"], second["cwd"])
        runs = self.record()["runs"]
        self.assertEqual(len({r["rounds"][0]["evidence_sha256"] for r in runs}), 1)

    def test_the_report_says_who_caught_and_who_missed_the_confirmed_finding(self):
        self.script(model_astra__review={"claim": "I dislike the name."})
        report = self.replay(*REVIEW_BOTH)

        runs = {r["review"]["model"]: r for r in self.record()["runs"]}
        self.assertEqual(runs["model-opus"]["findings"],
                         {"caught": ["H-1"], "missed": [], "unconfirmed": []})
        self.assertEqual(runs["model-astra"]["findings"],
                         {"caught": [], "missed": ["H-1"], "unconfirmed": ["F-1"]})
        self.assertIn("I dislike the name.", report)

    def test_a_second_reviewer_still_runs_when_the_first_is_exhausted(self):
        self.script(model_opus__review={"exhausted": True})
        report = self.replay(*REVIEW_BOTH, code=1)

        self.assertEqual([r["status"] for r in self.record()["runs"]],
                         ["exhausted", "completed"])
        self.assertIn("exhausted", report)

    def test_an_unusable_answer_is_visible_and_its_missing_usage_unavailable(self):
        self.script(model_opus__review={"say": "no idea", "usage": False})
        report = self.replay(*REVIEW_BOTH, code=1)

        run = self.record()["runs"][0]
        self.assertEqual(run["status"], "invalid-output")
        self.assertEqual(run["findings"], None)
        row = next(line for line in report.splitlines() if "| review | model-opus |" in line)
        self.assertIn("unavailable", row)
        self.assertNotIn(" 0 ", row)

    def test_it_refuses_a_case_without_a_reviewed_patch(self):
        self.write_case(reviewed=None)
        self.assertIn("reviewed", self.replay(*REVIEW_BOTH, code=2))
        self.assertEqual(self.launches(), [])


class FullReplay(ReplayFixture):
    def test_a_story_is_implemented_reviewed_reworked_and_scored(self):
        report = self.replay("--pairing", "sol:opus")

        run, = self.record()["runs"]
        self.assertEqual(run["status"], "completed", run)
        self.assertEqual([c["met"] for c in run["checks"]["before_review"]], [False])
        self.assertEqual([c["met"] for c in run["checks"]["after_review"]], [True])
        self.assertEqual(run["rework_rounds"], 1)
        self.assertEqual([r["verdict"] for r in run["rounds"]],
                         ["request_changes", "approve"])
        self.assertEqual([(e["role"], e["model"]) for e in run["usage"]],
                         [("implementation", "model-sol"), ("review", "model-opus"),
                          ("implementation", "model-sol"), ("review", "model-opus")])
        self.assertIn("not scored", report)
        self.assertIn("subscription credits", report)
        usage = next(line for line in report.splitlines() if "| implementation | model-sol |" in line)
        self.assertIn("| 200 | 80 | 6 | 40 | unavailable |", usage)

    def test_the_agent_sees_the_criteria_and_base_but_never_the_answer(self):
        self.replay("--pairing", "sol:opus")

        first = self.launches()[0]
        self.assertEqual(first["head"], self.base)
        self.assertIn("The answer is right", first["prompt"])
        for launch in self.launches():
            self.assertNotIn("THE-SOLUTION", launch["log"])
            self.assertNotIn("check.sh", launch["prompt"])
            self.assertNotIn(self.reference, launch["prompt"])
            self.assertEqual((launch["remotes"], launch["status"]), ("", ""))
            self.assertFalse(launch["cwd"].startswith(self.repo))

    def test_nothing_live_is_touched(self):
        before = self.git("for-each-ref"), self.git("status", "--porcelain")
        self.replay("--pairing", "sol:opus")

        self.assertEqual((self.git("for-each-ref"), self.git("status", "--porcelain")), before)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".git", "ralph")))
        with open(os.path.join(self.fake, "forbidden")) as fh:
            calls = set(fh.read().splitlines())
        # The one call is the scripted agent's own; it holds no credential.
        self.assertEqual(calls, {"gh auth status"})
        for launch in self.launches():
            env = launch["env"]
            for name in ("GH_TOKEN", "RALPH_SLOT", "RALPH_CLAIM_ISSUE", "SSH_AUTH_SOCK"):
                self.assertNotIn(name, env)
            self.assertNotEqual(env.get("GH_CONFIG_DIR", ""), "")
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")

    def test_the_alternating_pairing_swaps_roles_from_case_to_case(self):
        other = self.write_case(number=8)
        self.ralph("--replay", self.case, other, "--out", self.out,
                   "--pairing", "alternate:opus:sol")

        self.assertEqual([(r["case"], r["implementation"]["key"], r["review"]["key"])
                          for r in self.record()["runs"]],
                         [(7, "opus", "sol"), (8, "sol", "opus")])

    def test_a_handoff_is_carried_into_a_fresh_iteration(self):
        self.script(model_sol__implement={"handoff": True})
        self.replay("--pairing", "sol:opus")

        first, second = self.launches()[:2]
        self.assertNotIn("HANDOFF-NOTE", first["prompt"])
        self.assertIn("HANDOFF-NOTE: half way", second["prompt"])

    def test_an_implementation_that_never_finishes_is_incomplete(self):
        self.script(model_sol__implement={"say": "still going"})
        self.replay("--pairing", "sol:opus", "--max-iterations", "2", code=1)

        run, = self.record()["runs"]
        self.assertEqual((run["status"], len(run["usage"])), ("incomplete", 2))

    def test_a_review_that_never_settles_says_so(self):
        self.script(model_sol__respond={"say": "no"})
        self.replay("--pairing", "sol:opus", code=1)

        run, = self.record()["runs"]
        self.assertEqual(run["status"], "invalid-output")
        self.assertEqual([c["met"] for c in run["checks"]["before_review"]], [False])
        self.assertIsNone(run["checks"]["after_review"])

    def test_a_story_still_disputed_at_the_round_limit_says_so(self):
        self.script(model_opus__review={"stubborn": True})
        report = self.replay("--pairing", "sol:opus")

        run, = self.record()["runs"]
        self.assertEqual(run["status"], "completed", run)
        self.assertEqual([r["verdict"] for r in run["rounds"]], ["request_changes"] * 3)
        self.assertEqual(run["rework_rounds"], 2)
        self.assertEqual([c["met"] for c in run["checks"]["after_review"]], [True])
        self.assertIn("still disputed after round 3", report)

    def test_a_fix_that_rewrites_history_is_not_accepted(self):
        self.script(model_sol__respond={"rewrite": True})
        self.replay("--pairing", "sol:opus", code=1)

        run, = self.record()["runs"]
        self.assertNotEqual(run["status"], "completed")
        self.assertEqual(run["rework_rounds"], 0)
        self.assertIsNone(run["checks"]["after_review"])

    def test_the_saved_patch_goes_to_both_reviewers(self):
        self.replay("--pairing", "sol:opus")
        saved = os.path.join(self.out, self.record()["runs"][0]["patch"])
        os.remove(os.path.join(self.fake, "launches"))

        again = os.path.join(self.tmp, "again")
        report = self.replay("--review-only", "--patch", saved, "--review", "opus",
                             "--review", "astra", out=again)

        first, second = self.launches()
        self.assertEqual(first["prompt"], second["prompt"])
        self.assertIn("+wrong", first["prompt"])
        self.assertIn("not scored", report)

        # A human judges the findings, and the report is rendered again.
        path = os.path.join(again, self.record(again)["runs"][0]["patch"], "patch.json")
        with open(path) as fh:
            patch = json.load(fh)
        patch["confirmed_findings"] = [{"id": "H-9", "claim": "wrong", "match": ["wrong"]}]
        self.write(path, json.dumps(patch))
        self.assertIn("H-9", self.ralph("--replay-report", again))

    def test_a_killed_replay_leaves_every_planned_run_visible(self):
        self.script(model_sol__implement={"hang": True})
        proc = subprocess.Popen(
            [RALPH, "--replay", self.case, "--out", self.out, "--pairing", "sol:opus",
             "--pairing", "sol:astra"], cwd=self.repo, env=self.env(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 60
        while not os.path.exists(os.path.join(self.fake, "hanging")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

        self.assertEqual([r["status"] for r in self.record()["runs"]],
                         ["interrupted", "not-started"])
        report = self.ralph("--replay-report", self.out)
        self.assertIn("interrupted", report)
        self.assertIn("not-started", report)
        row = next(line for line in report.splitlines() if "| implementation | model-sol |" in line)
        self.assertIn("unavailable", row)


    def test_ctrl_c_reports_what_ran_and_cleans_up(self):
        self.script(model_sol__implement={"hang": True})
        proc = subprocess.Popen(
            [RALPH, "--replay", self.case, "--out", self.out, "--pairing", "sol:opus"],
            cwd=self.repo, env=self.env(), text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 60
        while not os.path.exists(os.path.join(self.fake, "hanging")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        os.killpg(proc.pid, signal.SIGINT)
        output, _ = proc.communicate(timeout=60)

        self.assertEqual(proc.returncode, 130, output)
        self.assertIn("interrupted", output)
        self.assertEqual([r["status"] for r in self.record()["runs"]], ["interrupted"])
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith("ralph-replay-work-")],
                         [])


class Scoring(ReplayFixture):
    def test_a_check_that_hangs_is_stopped_and_not_met(self):
        work = ralph_replay.Workspace(self.repo)
        self.addCleanup(work.close)
        with mock.patch.object(ralph_replay, "CHECK_TIMEOUT", 0.2):
            result = work._run_check(self.repo, "sleep 60 & sleep 60")
        self.assertEqual((result["met"], result["exit"]), (False, None))
        self.assertIn("stopped after", result["output"])

    def test_an_ambient_python_optimization_does_not_disable_a_checks_assertions(self):
        self.write_case(checks=[{
            "name": "asserted",
            "run": "python3 -c \"assert open('answer.txt').read() == 'right\\n'\""}])
        with mock.patch.dict(os.environ, PYTHONOPTIMIZE="1"):
            self.assertIn("OK", self.ralph("--replay", self.case, "--check-cases"))
            self.replay("--pairing", "sol:opus")

        checks = self.record()["runs"][0]["checks"]
        self.assertEqual([c["met"] for c in checks["before_review"]], [False])
        self.assertEqual([c["met"] for c in checks["after_review"]], [True])

    def test_a_pinned_commit_this_clone_lacks_is_fetched_without_a_ref(self):
        clone = os.path.join(self.tmp, "clone")
        self.git("clone", "-q", "--no-local", "--single-branch", "--branch", "main",
                 self.repo, clone)
        refs = subprocess.check_output(["git", "for-each-ref"], cwd=clone)
        self.assertEqual(ralph_replay.ensure_commits(clone, [self.base, self.reviewed]), [])
        subprocess.check_call(["git", "cat-file", "-e", self.reviewed], cwd=clone)
        self.assertEqual(subprocess.check_output(["git", "for-each-ref"], cwd=clone), refs)
        missing, = ralph_replay.ensure_commits(clone, ["1" * 40])
        self.assertIn("1" * 40, missing)


class Selection(ReplayFixture):
    def test_a_saved_patch_for_another_case_or_base_is_refused(self):
        self.replay(*REVIEW_BOTH)
        saved = os.path.join(self.out, self.record()["runs"][0]["patch"])
        again = os.path.join(self.tmp, "again")
        args = ("--out", again, "--review-only", "--patch", saved, "--review", "opus")
        other = self.write_case(number=8)
        self.assertIn("no --patch covers", self.ralph("--replay", other, *args, code=2))
        moved = self.write_case(base=self.reference)
        self.assertIn("another base", self.ralph("--replay", moved, *args, code=2))
        self.assertFalse(os.path.exists(again))

    def test_an_unusable_selection_launches_nothing(self):
        for args, reason in (
                (("--pairing", "sol:nobody"), "nobody"),
                (("--pairing", "sol:sol"), "same model"),
                ((), "--pairing"),
                (("--review-only", "--patch", "reviewed"), "--review"),
                (("--pairing", "sol:opus", "--bogus"), "--bogus")):
            self.assertIn(reason, self.replay(*args, code=2))
        self.assertEqual(self.launches(), [])
        self.assertFalse(os.path.exists(self.out))

    def test_a_malformed_case_names_the_field(self):
        self.write_case(base="main")
        self.assertIn("base:", self.replay("--pairing", "sol:opus", code=2))

    def test_the_run_directory_must_be_outside_the_repository(self):
        inside = os.path.join(self.repo, "out")
        self.assertIn("outside", self.replay("--pairing", "sol:opus", out=inside, code=2))

    def test_an_existing_run_is_never_overwritten(self):
        self.replay(*REVIEW_BOTH)
        self.assertIn("not empty", self.replay(*REVIEW_BOTH, code=2))

    def test_checks_are_proved_without_a_model(self):
        self.assertIn("OK", self.ralph("--replay", self.case, "--check-cases"))
        self.write_case(checks=[{"name": "vacuous", "run": "true"}])
        self.assertIn("vacuous: already met at the base",
                      self.ralph("--replay", self.case, "--check-cases", code=1))
        self.assertEqual(self.launches(), [])


class ShippedCases(unittest.TestCase):
    def test_every_shipped_case_is_well_formed_and_scored(self):
        names = os.listdir(os.path.join(REPO_ROOT, "replay", "cases"))
        self.assertGreaterEqual(len(names), 3)
        for name in names:
            case, errors = ralph_replay.load_case(
                os.path.join(REPO_ROOT, "replay", "cases", name))
            self.assertEqual(errors, [], name)
            self.assertTrue(case["checks"], name)
            self.assertNotIn("- [x]", case["story"]["body"])
            for finding in case["reviewed"]["confirmed_findings"]:
                # The wording of the finding that was confirmed must itself match.
                raised = dict(finding, location={"path": finding["path"]})
                self.assertEqual(ralph_replay.score_findings([finding], [raised])["missed"],
                                 [], name)

    def test_the_prompt_keeps_the_agent_off_everything_live(self):
        with open(ralph_replay.PROMPT) as fh:
            text = " ".join(fh.read().split())
        for needed in ("RALPH-STORY-COMPLETE", "Do not push", "GitHub", "scheduler",
                       "ralph --run-gating", "Acceptance Criteria"):
            self.assertIn(needed, text)


if __name__ == "__main__":
    unittest.main()
