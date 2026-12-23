"""When a reclaim or a release must *not* happen yet (#178, review of PR #203).

`test_reclaim.py` covers the reclaim and the release themselves. These are the
windows in which either one used to give away a Story that was still being
worked, or lose a Claim nobody then released: an agent that outlives its Tick,
a second clone, a reclaim run by hand, a signal between two shell commands.
"""
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest

from test_claim import feature_story, prd
from test_frozen_tooling import _write_exec, ready_story
from test_reclaim import TickOnGit

import ralph_review
import ralph_review_wait

HEAD = "9" * 40
ANNOUNCE = "interrupted; releasing Claim for #11 and Feature #10, please wait"


def group_members(pgid):
    """pid -> parent pid of every live process in the process group."""
    found = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry) as fh:
                fields = fh.read().rsplit(") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, IndexError):
            continue
        if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
            found[int(entry)] = int(fields[1])
    return found


class ReclaimOnlyWhatIsDead(TickOnGit):
    def test_an_agent_that_outlives_its_tick_and_launcher_keeps_the_slot(self):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        self.agents("""echo "pid=$$" >> "$RALPH_LOG"
while :; do sleep 0.05; done
""")
        proc, out = self.start_tick()
        self.until(lambda: any(ln.startswith("pid=") for ln in self.world.log_lines()),
                   "the agent started")
        agent = next(int(ln[4:]) for ln in self.world.log_lines() if ln.startswith("pid="))
        others = [pid for pid, parent in group_members(proc.pid).items()
                  if agent not in (pid, parent)]
        for pid in others:
            os.kill(pid, signal.SIGKILL)
        proc.wait()
        self.until(lambda: not set(others) & set(group_members(proc.pid)),
                   "everything but the agent died")
        before = self.claims()
        self.assertEqual(sorted(before), ["10", "11"])
        again = self.world.tick()
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertIn("already running", again.stdout)
        self.assertNotIn("reclaimed", again.stdout)
        self.assertEqual(self.claims(), before)
        self.assertIn(agent, group_members(proc.pid), self.output(out))

    def test_another_clone_on_this_host_keeps_its_claims(self):
        self.assertEqual(self.cli("--claim", "7").returncode, 0)
        before = self.claims()
        fresh = os.path.join(self.tmp.name, "fresh-clone")
        self.world.git("clone", "-q", self.world.origin, fresh, cwd=self.tmp.name)
        # A copied clone brings the first one's identity file along with it.
        copied = os.path.join(self.tmp.name, "copied-clone")
        shutil.copytree(self.world.checkout, copied, symlinks=True)
        for clone in (fresh, copied):
            with self.subTest(clone=os.path.basename(clone)):
                got = self.cli("--reclaim-claims", cwd=clone)
                self.assertEqual(got.returncode, 0, got.stderr)
                self.assertEqual(self.claims(), before, got.stdout)
        self.assertEqual(self.cli("--reclaim-claims").returncode, 0)
        self.assertEqual(self.claims(), {}, "its own clone does take it back")

    def test_a_reclaim_by_hand_is_refused_while_a_tick_holds_the_slot(self):
        self.assertEqual(self.cli("--claim", "7").returncode, 0)
        before = self.claims()
        with open(self.world.env()["RALPH_LOCK_PROBE"], "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            got = self.cli("--reclaim-claims")
            self.assertEqual(got.returncode, 2, got.stdout)
            self.assertIn("slot 1", got.stderr)
            self.assertEqual(self.claims(), before)
        self.assertEqual(self.cli("--reclaim-claims").returncode, 0)
        self.assertEqual(self.claims(), {})

    def test_an_unreadable_lease_is_reported_but_is_not_a_failed_reclaim(self):
        self.assertEqual(self.cli("--claim", "7").returncode, 0)
        garbage = self.world.git("commit-tree", self.world.git("write-tree"), "-m", "?")
        self.world.git("push", "-q", "origin", garbage + ":refs/ralph/claims/8")
        got = self.cli("--reclaim-claims")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("#8", got.stderr)
        self.assertEqual(self.claims(), {"8": garbage})


class TheLauncherOutlivesItsAgent(unittest.TestCase):
    """A TERM to the process that launched a provider waits for the provider."""

    def launch(self, before, call):
        code = ("import functools, os, signal, sys\n"
                "sys.path.insert(0, %r)\n"
                "import ralph_agent\n%s\n"
                "print(%s, flush=True)\n" % (os.path.dirname(ralph_review.__file__), before, call))
        return subprocess.run([sys.executable, "-c", code], text=True,
                              capture_output=True, timeout=60)

    # A provider that TERMs its launcher, then goes on to finish its work. Not
    # at once: a TERM during the launch itself is passed on to the provider.
    AGENT = "['sh', '-c', 'sleep 2; kill -TERM $PPID; sleep 0.5; echo finished']"

    def test_the_term_takes_effect_once_the_provider_is_done(self):
        got = self.launch("", "ralph_agent._run_process(%s, '', dict(os.environ))" % self.AGENT)
        self.assertEqual(got.returncode, -signal.SIGTERM, got.stderr)

    def test_a_launcher_with_a_report_to_make_makes_it(self):
        got = self.launch("", "ralph_agent._run_process(%s, '', dict(os.environ), "
                              "term_after=signal.SIG_IGN)" % self.AGENT)
        self.assertEqual((got.returncode, got.stdout), (0, "(0, 'finished\\n')\n"), got.stderr)


class AReviewWaitToldToStop(unittest.TestCase):
    def wait(self, stop_in, act_ok=True):
        stop, attempts = [], []

        def act(step, pull_request):
            if stop_in == "act":
                stop.append(True)
            return act_ok, [] if act_ok else ["exit 5"], not act_ok

        def sleep(seconds):
            stop.append(True)
        reviews = [] if stop_in == "act" else [{"body": ralph_review.review_marker(HEAD)}]
        pull = {"number": 70, "headRefOid": HEAD, "state": "OPEN", "reviews": reviews,
                "body": ralph_review.MANAGED_PR_MARKER, "comments": []}
        result = ralph_review_wait.await_review(
            ralph_review_wait.WaitPolicy(3600, 30), fetch=lambda: pull, act=act,
            sleep=sleep, now=lambda: 0, stopping=lambda: bool(stop),
            record_attempt=lambda *a: attempts.append(a))
        return result, attempts

    def test_it_stops_after_the_sleep_or_the_step_it_was_in(self):
        for where in ("sleep", "act"):
            with self.subTest(where=where):
                result, _ = self.wait(where)
                self.assertEqual((result.kind, result.polls), (ralph_review_wait.STOPPED, 1))

    def test_a_step_the_interrupt_cut_short_costs_no_attempt(self):
        result, attempts = self.wait("act", act_ok=False)
        self.assertEqual(result.kind, ralph_review_wait.STOPPED)
        self.assertEqual(attempts, [])


class InterruptedAtTheWrongMoment(TickOnGit):
    def feature(self):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        if os.path.exists(self.world.log):
            os.remove(self.world.log)

    def gate(self):
        path = os.path.join(self.tmp.name, "gate")
        if os.path.exists(path):
            os.remove(path)
        return path

    def open_gate(self, path):
        open(path, "w").close()

    def test_a_signal_while_the_claims_are_taken_still_releases_them(self):
        shim = os.path.join(self.tmp.name, "claiming-git")
        os.makedirs(shim)
        # The Story's Claim lands on origin, then the push dawdles.
        _write_exec(os.path.join(shim, "git"), """#!/usr/bin/env bash
"%s" "$@"
rc=$?
if [[ "$1" == push && "${!#}" == ?*:refs/ralph/claims/11 ]]; then
  echo claiming >> "$RALPH_LOG"
  sleep 1
fi
exit $rc
""" % shutil.which("git"))
        for send in (os.kill, os.killpg):
            for sent in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(send=send.__name__, signal=sent.name):
                    self.feature()
                    self.working_agents()
                    proc, out = self.start_tick(
                        PATH=shim + os.pathsep + self.world.env()["PATH"])
                    self.until(lambda: "claiming" in self.world.log_lines(),
                               "the Story's Claim is on origin")
                    send(proc.pid, sent)
                    self.assertEqual(proc.wait(timeout=60), 128 + sent, self.output(out))
                    text = self.output(out)
                    self.assertEqual(self.claims(), {}, text)
                    self.assertNotIn("no Claim to release", text)
                    self.assertNotIn("worked=11", self.world.log_lines())

    def test_a_signal_just_as_the_agent_launches_still_waits_for_it(self):
        self.feature()
        gate = self.gate()
        self.agents("""echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
while [[ ! -e "$AGENT_GATE" ]]; do sleep 0.05; done
echo agent-done >> "$RALPH_LOG"
""")
        # TERM the unit between the fork of the launcher and the assignment
        # that records its pid. `$0` is read in the trap: while bash 5.1 sources
        # BASH_ENV it is still "bash", not the script.
        hook = os.path.join(self.tmp.name, "hook.bash")
        with open(hook, "w") as fh:
            fh.write("""set -T
trap 'if [[ "$0" == */ralph.sh && "$BASH_COMMAND" == "LONG_CHILD=\\$!" && ! -e "$HOOKED" ]]; then
        : >"$HOOKED"; kill -TERM "$BASHPID"; fi' DEBUG
""")
        hooked = os.path.join(self.tmp.name, "hooked")
        proc, out = self.start_tick(AGENT_GATE=gate, BASH_ENV=hook, HOOKED=hooked)
        self.until(self.started, "the agent started")
        self.assertTrue(os.path.exists(hooked), "the signal hit the window")
        time.sleep(2)
        self.assertEqual(sorted(self.claims()), ["10", "11"], self.output(out))
        self.open_gate(gate)
        proc.wait(timeout=60)
        self.assertIn("agent-done", self.world.log_lines())
        self.assertEqual(self.claims(), {}, self.output(out))

    def test_a_group_term_holds_the_claims_until_the_agent_is_done(self):
        self.feature()
        gate = self.gate()
        self.agents("""trap 'echo agent-term >> "$RALPH_LOG"' TERM
echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
while [[ ! -e "$AGENT_GATE" ]]; do sleep 0.05; done
echo "the agent's last words"
""")
        temp = os.path.join(self.tmp.name, "tick-tmp")
        os.makedirs(temp)
        proc, out = self.start_tick(AGENT_GATE=gate, TMPDIR=temp)
        self.until(self.started, "the agent started")
        os.killpg(proc.pid, signal.SIGTERM)
        self.until(lambda: "agent-term" in self.world.log_lines(), "the agent was told")
        self.until(lambda: ANNOUNCE in self.output(out), "the Tick said so", timeout=5)
        time.sleep(2)
        self.assertEqual(sorted(self.claims()), ["10", "11"], self.output(out))
        self.open_gate(gate)
        self.assertEqual(proc.wait(timeout=60), 143)
        text = self.output(out)
        self.assertEqual(self.claims(), {}, text)
        # What the agent said is in the log, and nothing is left behind.
        self.assertIn("the agent's last words", text)
        self.assertEqual(os.listdir(temp), [])

    def test_a_wait_that_returns_early_does_not_release_a_working_agents_claims(self):
        self.feature()
        gate = self.gate()
        self.agents("""trap '' TERM
echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
while [[ ! -e "$AGENT_GATE" ]]; do sleep 0.05; done
echo "the agent's last words"
""")
        # Under load, bash 5.1 now and then ends the handler's own `wait` with
        # the signal it is handling, 143, while the child still runs.
        hook = os.path.join(self.tmp.name, "hook.bash")
        with open(hook, "w") as fh:
            fh.write("""wait() {
  if [[ "${FUNCNAME[1]:-}" == unit_interrupted && ! -e "$HOOKED" ]]; then
    : >"$HOOKED"; return 143
  fi
  builtin wait "$@"
}
""")
        hooked = os.path.join(self.tmp.name, "hooked")
        proc, out = self.start_tick(AGENT_GATE=gate, BASH_ENV=hook, HOOKED=hooked)
        self.until(self.started, "the agent started")
        os.kill(proc.pid, signal.SIGTERM)
        self.until(lambda: os.path.exists(hooked), "the wait returned early")
        time.sleep(2)
        self.assertEqual(sorted(self.claims()), ["10", "11"], self.output(out))
        self.open_gate(gate)
        self.assertEqual(proc.wait(timeout=60), 143)
        self.assertIn("the agent's last words", self.output(out))
        self.assertEqual(self.claims(), {}, self.output(out))

    def test_ctrl_backslash_stops_the_agent_and_releases(self):
        self.feature()
        # Bash itself ignores SIGQUIT, and can only trap it when it was not
        # already ignored on entry -- which is what the agent is owed.
        self.agents("""trap 'exit 131' QUIT
echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
while :; do sleep 0.05; done
""")
        proc, out = self.start_tick()
        self.until(self.started, "the agent started")
        os.killpg(proc.pid, signal.SIGQUIT)
        self.assertEqual(proc.wait(timeout=60), 131, self.output(out))
        text = self.output(out)
        self.assertIn(ANNOUNCE, text)
        self.assertEqual(self.claims(), {}, text)
        self.assertEqual(group_members(proc.pid), {})

    def test_a_review_wait_ends_at_once_when_the_tick_is_told_to_stop(self):
        story = ready_story(7)
        story["labels"][0]["name"] = "state:in-review"
        # Reviewed at this head, CI still running: nothing to do but wait.
        pull = {"number": 70, "state": "OPEN", "headRefOid": HEAD,
                "baseRefOid": "b" * 40, "headRefName": "ralph/7-s7", "comments": [],
                "body": ralph_review.MANAGED_PR_MARKER + "\n\nRefs #7\n",
                "reviews": [{"body": ralph_review.review_marker(HEAD)}],
                "statusCheckRollup": [{"name": "test", "status": "IN_PROGRESS",
                                       "conclusion": ""}]}
        with open(os.path.join(self.world.gh_dir, "pull.json"), "w") as fh:
            json.dump(pull, fh)
        gh = os.path.join(self.world.mockbin, "gh")
        os.rename(gh, gh + ".real")
        _write_exec(gh, """#!/usr/bin/env bash
case "$1 $2" in
  "pr list") echo "[$(cat "$RALPH_GH_DIR/pull.json")]" ;;
  "pr view") cat "$RALPH_GH_DIR/pull.json" ;;
  "api "*) echo '[]' ;;
  "issue view") [[ "$*" == *"--json comments" ]] && echo polled >> "$RALPH_LOG"
                exec "%s.real" "$@" ;;
  *) exec "%s.real" "$@" ;;
esac
""" % (gh, gh))
        for sent in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sent.name):
                self.world.set_backlog([story])
                if os.path.exists(self.world.log):
                    os.remove(self.world.log)
                proc, out = self.start_tick()
                self.until(lambda: "polled" in self.world.log_lines(), "the first poll")
                time.sleep(1)
                self.assertIsNone(proc.poll(), self.output(out))
                self.assertEqual(sorted(self.claims()), ["7"])
                os.kill(proc.pid, sent)
                self.assertEqual(proc.wait(timeout=20), 128 + sent)
                self.assertEqual(self.claims(), {}, self.output(out))

    def test_an_interrupt_in_the_last_pass_is_not_a_clean_exit(self):
        gh = os.path.join(self.world.mockbin, "gh")
        os.rename(gh, gh + ".real")
        _write_exec(gh, """#!/usr/bin/env bash
if [[ "$1 $2" == "issue list" ]] && grep -qa unpark-stories "/proc/$PPID/cmdline"; then
  echo unparking >> "$RALPH_LOG"
  while :; do sleep 0.05; done
fi
exec "%s.real" "$@"
""" % gh)
        proc, out = self.start_tick()
        self.until(lambda: "unparking" in self.world.log_lines(), "the unpark pass began")
        os.killpg(proc.pid, signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=60), 143, self.output(out))
        self.assertIn("interrupted; ending the tick", self.output(out))

    @unittest.skipIf(os.geteuid() == 0, "root writes through a read-only mode")
    def test_a_prompt_that_cannot_be_written_launches_no_agent(self):
        self.world.set_backlog([ready_story(7)])
        self.working_agents()
        # The iteration's second temp file, its prompt, refuses the write.
        _write_exec(os.path.join(self.world.mockbin, "mktemp"), """#!/usr/bin/env bash
file="$("%s" "$@")" || exit
if [[ -n "${RALPH_ITERATION_ISSUE:-}" ]]; then
  echo mktemp >> "$MKTEMPS"
  (( $(wc -l <"$MKTEMPS") == 2 )) && chmod 444 "$file"
fi
printf '%%s\\n' "$file"
""" % shutil.which("mktemp"))
        got = self.world.tick(MKTEMPS=os.path.join(self.tmp.name, "mktemps"))
        self.assertNotIn("worked=7", self.world.log_lines(), got.stdout)
        self.assertEqual(got.returncode, 1, got.stdout)
        self.assertIn("no agent could be launched for #7", got.stdout)
        self.assertEqual(self.claims(), {})


if __name__ == "__main__":
    unittest.main()
