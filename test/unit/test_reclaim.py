"""A Slot reclaims its own Claims left behind by an aborted Tick (#178).

Two causes strand a Claim on origin after a hand-run Tick is aborted: a Tick
killed outright runs no trap at all, and a second Ctrl-C used to cut the EXIT
trap's release short. Either way the next Tick in the *same* Slot was refused
its own Story -- and with `feature_exclusive`, every sibling -- until the lease
ran out. Pure selection, the CLI on a real bare remote, and real Ticks that are
killed, interrupted twice, and told to stop while their agent is still running.
"""
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest

from test_claim import RALPH, alive, feature_story, prd
from test_frozen_tooling import SelfHostedWorld, _write_exec, ready_story

import ralph_claim

HOST = socket.gethostname()
NOW = 1700000000.0
A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


def lease(holder, expiry, clone="here"):
    return ralph_claim.Lease(holder, expiry, clone)


class Reclaimable(unittest.TestCase):
    """Which Claims a Tick takes back: exactly its own live ones."""

    def test_only_this_slots_live_claims_are_reclaimed(self):
        observed = {
            7: (A, lease("host:1", NOW + 300)),     # ours, live
            8: (B, lease("host:2", NOW + 300)),     # same host, other Slot
            9: (C, lease("other:1", NOW + 300)),    # same Slot, other host
            10: (D, lease("host:1", NOW + 300)),    # ours, live
        }
        self.assertEqual(ralph_claim.reclaimable("host:1", "here", observed, NOW),
                         [(7, A), (10, D)])

    def test_a_lease_of_another_clone_or_of_an_unnamed_one_is_not_ours(self):
        observed = {7: (A, lease("host:1", NOW + 300, "elsewhere")),
                    8: (B, lease("host:1", NOW + 300, None))}
        self.assertEqual(ralph_claim.reclaimable("host:1", "here", observed, NOW), [])
        # Nor does not knowing which clone this is make them ours.
        self.assertEqual(ralph_claim.reclaimable("host:1", None, observed, NOW), [])

    def test_the_clone_survives_the_lease_encoding_and_may_be_absent(self):
        for value in (lease("host:1", NOW), lease("host:1", NOW, None)):
            self.assertEqual(ralph_claim.decode(ralph_claim.encode(value)), value)

    def test_an_expired_claim_is_left_to_the_ordinary_takeover(self):
        observed = {7: (A, lease("host:1", NOW))}
        self.assertEqual(ralph_claim.reclaimable("host:1", "here", observed, NOW), [])

    def test_a_holder_is_matched_exactly_never_by_prefix(self):
        observed = {7: (A, lease("host:11", NOW + 300)),
                    8: (B, lease("ghost:1", NOW + 300))}
        self.assertEqual(ralph_claim.reclaimable("host:1", "here", observed, NOW), [])

    def test_each_delete_swaps_from_the_object_id_observed(self):
        plan = ralph_claim.release_plan(7, A)
        self.assertEqual(plan.commands, [["git", "push", "--porcelain",
                         "--force-with-lease=refs/ralph/claims/7:" + A,
                         "origin", ":refs/ralph/claims/7"]])


def group_gone(pgid):
    """No live process is left in the process group (zombies do not count)."""
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry) as fh:
                fields = fh.read().rsplit(") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError, IndexError):
            continue
        if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
            return False
    return True


class TickOnGit(unittest.TestCase):
    """Real Ticks and the Claim CLI on a real bare remote."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.world = SelfHostedWorld(self.tmp.name)
        self.ticks = []
        self.addCleanup(self.kill_ticks)

    def kill_ticks(self):
        for proc, out in self.ticks:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            out.close()

    def cli(self, *args, slot="1", cwd=None, env=None):
        return subprocess.run([RALPH] + list(args), cwd=cwd or self.world.checkout,
                              env=dict(self.world.env(), RALPH_SLOT=slot, **(env or {})),
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60)

    def claims(self):
        listing = self.world.git("ls-remote", "origin", "refs/ralph/claims/*")
        return {line.split()[1].rsplit("/", 1)[1]: line.split()[0]
                for line in listing.splitlines()}

    def until(self, condition, what, timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail("timed out waiting until " + what)

    def retarget(self, issue, holder):
        ref = "refs/ralph/claims/" + issue
        old = self.claims()[issue]
        value = ralph_claim.encode(ralph_claim.Lease(holder, time.time() + 600))
        tree = subprocess.run(["git", "mktree"], input="", text=True, check=True,
                              cwd=self.world.checkout, capture_output=True).stdout.strip()
        new = subprocess.run(["git", "commit-tree", tree], input=value, text=True,
                             check=True, cwd=self.world.checkout, capture_output=True,
                             env=dict(self.world.env())).stdout.strip()
        self.world.git("push", "-q", "--force-with-lease=%s:%s" % (ref, old),
                       "origin", "%s:%s" % (new, ref))
        return new

    def start_tick(self, **overrides):
        out = open(os.path.join(self.tmp.name, "tick-%d.out" % len(self.ticks)), "w+")
        proc = subprocess.Popen([os.path.join(self.world.checkout, "bin", "ralph.sh")],
                                cwd=self.world.checkout,
                                env=dict(self.world.env(), **overrides),
                                stdout=out, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True)
        self.ticks.append((proc, out))
        return proc, out

    def output(self, out):
        out.flush()
        with open(out.name) as fh:
            return fh.read()

    def agents(self, script):
        for provider in ("claude", "codex"):
            _write_exec(os.path.join(self.world.mockbin, provider),
                        "#!/usr/bin/env bash\ncat >/dev/null\n" + script)

    def held_agents(self):
        """Agents that say they started, then work until they are stopped.

        GOTCHA: `exec sleep`, not a loop of short sleeps. Bash survives a SIGINT
        that lands just as its foreground child exits normally, so such a loop
        now and then outlives the interrupt and the Tick waits on it forever.
        """
        self.agents("""echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
exec sleep infinity
""")

    def working_agents(self):
        self.agents('echo "worked=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"\n')

    def started(self):
        return any(ln.startswith("started=") for ln in self.world.log_lines())

    def slow_release(self):
        """A git whose Claim deletes are slow and say when they begin."""
        shim = os.path.join(self.tmp.name, "slow-release-git")
        os.makedirs(shim, exist_ok=True)
        real = shutil.which("git")
        mark = os.path.join(self.tmp.name, "releasing")
        _write_exec(os.path.join(shim, "git"), """#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == :refs/ralph/claims/* ]]; then
    echo "$arg" >> "$RELEASE_MARK"
    sleep 1
  fi
done
exec "%s" "$@"
""" % real)
        return {"PATH": shim + os.pathsep + self.world.env()["PATH"],
                "RELEASE_MARK": mark}, mark

    def releases(self, mark):
        if not os.path.exists(mark):
            return []
        with open(mark) as fh:
            return fh.read().split()


class ReclaimOnGit(TickOnGit):
    # --- the reclaim itself ------------------------------------------------

    def test_reclaim_deletes_only_this_slots_own_live_claims(self):
        for issue, slot in (("7", "1"), ("10", "1"), ("8", "2"), ("9", "1")):
            got = self.cli("--claim", issue, slot=slot)
            self.assertEqual(got.returncode, 0, got.stderr)
        # #9 stands for the same Slot number on another machine: rewrite its
        # holder on origin to another host, by compare-and-swap.
        self.retarget("9", "elsewhere:1")
        got = self.cli("--reclaim-claims")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(sorted(self.claims()), ["8", "9"])
        self.assertIn("reclaimed Claim for #7", got.stdout)
        self.assertIn("reclaimed Claim for #10", got.stdout)
        self.assertNotIn("#8", got.stdout)
        self.assertNotIn("#9", got.stdout)

    def test_a_ref_that_moved_since_it_was_observed_is_not_deleted(self):
        self.assertEqual(self.cli("--claim", "7").returncode, 0)
        self.assertEqual(self.cli("--claim", "8").returncode, 0)
        # A git that lets another writer move #7 between the read and the delete.
        shim = os.path.join(self.tmp.name, "moving-git")
        os.makedirs(shim)
        real = shutil.which("git")
        _write_exec(os.path.join(shim, "git"), """#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == ":refs/ralph/claims/7" && ! -e "$MOVE_MARK" ]]; then
    touch "$MOVE_MARK"
    "%s" -C "$MOVE_FROM" push -q --force origin "$MOVE_OID:refs/ralph/claims/7"
  fi
done
exec "%s" "$@"
""" % (real, real))
        moved_to = self.world.git("commit-tree", self.world.git("write-tree"),
                                  "-m", '{"expiry": 1e12, "holder": "elsewhere:3"}')
        self.world.git("push", "-q", "origin", moved_to + ":refs/heads/scratch")
        got = self.cli("--reclaim-claims", env={
            "PATH": shim + os.pathsep + self.world.env()["PATH"],
            "MOVE_MARK": os.path.join(self.tmp.name, "moved"),
            "MOVE_FROM": self.world.checkout, "MOVE_OID": moved_to})
        self.assertNotEqual(got.returncode, 0, got.stdout)
        self.assertIn("#7", got.stderr)
        claims = self.claims()
        self.assertEqual(claims.get("7"), moved_to, "the moved Claim stays")
        self.assertNotIn("8", claims, "one failed delete does not stop the next")
        self.assertIn("reclaimed Claim for #8", got.stdout)

    def test_an_unreachable_origin_is_a_failure_the_tick_can_log(self):
        self.world.git("remote", "set-url", "origin", os.path.join(self.tmp.name, "gone"))
        got = self.cli("--reclaim-claims")
        self.assertEqual(got.returncode, 2)
        self.assertIn("REFUSED", got.stderr)

    # --- real Ticks --------------------------------------------------------

    def test_a_killed_tick_leaves_claims_the_next_tick_in_its_slot_takes_back(self):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        self.held_agents()
        proc, _ = self.start_tick()
        self.until(self.started, "the agent started under both Claims")
        self.assertEqual(sorted(self.claims()), ["10", "11"])
        # SIGKILL, WSL shutdown, power loss: no trap runs.
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        self.until(lambda: group_gone(proc.pid), "every process of the Tick died")
        self.assertEqual(sorted(self.claims()), ["10", "11"], "the Claims are stranded")
        self.working_agents()
        again = self.world.tick()
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertNotIn("REFUSED: claim #11 held by %s:1" % HOST, again.stdout)
        self.assertNotIn("REFUSED", again.stdout)
        self.assertNotIn("could not claim", again.stdout)
        self.assertIn("reclaimed Claim for #11", again.stdout)
        self.assertIn("reclaimed Claim for #10", again.stdout)
        self.assertIn("worked=11", self.world.log_lines(), again.stdout)
        self.assertEqual(self.claims(), {})

    def test_the_reclaim_leaves_another_slots_live_claims_alone(self):
        self.assertEqual(self.cli("--claim", "8", slot="2").returncode, 0)
        before = self.claims()
        self.world.set_backlog([ready_story(7), ready_story(8)])
        self.working_agents()
        proc = self.world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("reclaimed", proc.stdout)
        self.assertEqual(self.claims(), before)
        self.assertIn("worked=7", self.world.log_lines())

    def test_the_reclaim_runs_before_selection(self):
        self.world.set_backlog([ready_story(7)])
        self.working_agents()
        self.assertEqual(self.cli("--claim", "7").returncode, 0)
        proc = self.world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        lines = proc.stdout.splitlines()
        reclaimed = next(i for i, ln in enumerate(lines) if "reclaimed Claim for #7" in ln)
        claimed = next(i for i, ln in enumerate(lines) if "moving #7" in ln)
        self.assertLess(reclaimed, claimed, proc.stdout)
        log = self.world.log_lines()
        self.assertIn("worked=7", log)

    def test_a_tick_that_cannot_take_the_slot_lock_reclaims_nothing(self):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        self.held_agents()
        proc, _ = self.start_tick()
        self.until(self.started, "the agent started under both Claims")
        before = self.claims()
        # Kill the Tick alone: its `work_backlog` subshell and agent live on,
        # orphaned, and still hold the Slot lock through fd 9.
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        again = self.world.tick()
        self.assertEqual(again.returncode, 0, again.stdout)
        self.assertIn("already running", again.stdout)
        self.assertNotIn("reclaimed", again.stdout)
        self.assertEqual(self.claims(), before)

    def test_a_reclaim_failure_is_logged_and_the_tick_goes_on(self):
        self.world.set_backlog([ready_story(7)])
        self.working_agents()
        # The first listing of the Claim refs -- the reclaim's -- fails, as
        # an unreachable origin would; selection's own listing then succeeds.
        shim = os.path.join(self.tmp.name, "failing-git")
        os.makedirs(shim)
        real = shutil.which("git")
        _write_exec(os.path.join(shim, "git"), """#!/usr/bin/env bash
if [[ "$1" == ls-remote && "$*" == *"refs/ralph/claims/*"* && ! -e "$FAIL_MARK" ]]; then
  touch "$FAIL_MARK"
  echo "fatal: unable to access origin" >&2
  exit 128
fi
exec "%s" "$@"
""" % real)
        proc = self.world.tick(PATH=shim + os.pathsep + self.world.env()["PATH"],
                               FAIL_MARK=os.path.join(self.tmp.name, "failed"))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("could not reclaim", proc.stdout)
        self.assertIn("worked=7", self.world.log_lines(), proc.stdout)

    # --- an interrupted Tick still releases --------------------------------

    def test_a_second_signal_during_the_release_still_releases_both_claims(self):
        for second in (signal.SIGINT, signal.SIGTERM):
            for first in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(first=first.name, second=second.name):
                    self.interrupt_twice(first, second)

    def interrupt_twice(self, first, second):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        if os.path.exists(self.world.log):
            os.remove(self.world.log)
        self.held_agents()
        env, mark = self.slow_release()
        if os.path.exists(mark):
            os.remove(mark)
        proc, out = self.start_tick(**env)
        self.until(self.started, "the agent started under both Claims")
        os.killpg(proc.pid, first)
        self.until(lambda: self.releases(mark), "the release began")
        os.killpg(proc.pid, second)
        proc.wait(timeout=60)
        text = self.output(out)
        self.assertEqual(self.claims(), {}, text)
        self.assertIn("released Claim for #11", text)
        self.assertIn("released Claim for Feature #10", text)

    def test_the_first_signal_says_what_it_releases_before_waiting_for_the_agent(self):
        for first in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(first=first.name):
                self.interrupt_held_agent(first, os.killpg)

    def test_term_to_the_tick_pid_announces_before_waiting_for_the_agent(self):
        self.interrupt_held_agent(signal.SIGTERM, os.kill)

    def test_int_to_the_tick_pid_announces_before_waiting_for_the_agent(self):
        self.interrupt_held_agent(signal.SIGINT, os.kill)

    def interrupt_held_agent(self, first, send):
        self.world.set_backlog([prd(10), feature_story(11, 10)])
        if os.path.exists(self.world.log):
            os.remove(self.world.log)
        # An agent that, like Claude Code, needs a second Ctrl-C to quit.
        self.agents("""echo "started=$RALPH_ITERATION_ISSUE" >> "$RALPH_LOG"
n=0
trap 'n=$((n+1)); echo "agent-int-$n" >> "$RALPH_LOG"; (( n >= 2 )) && exit 130' INT
trap 'echo agent-term >> "$RALPH_LOG"; exit 143' TERM
while [[ ! -e "$AGENT_GATE" ]]; do sleep 0.05; done
""")
        gate = os.path.join(self.tmp.name, "agent-gate")
        if os.path.exists(gate):
            os.remove(gate)
        env, mark = self.slow_release()
        if os.path.exists(mark):
            os.remove(mark)
        proc, out = self.start_tick(AGENT_GATE=gate, **env)
        self.until(self.started, "the agent started under both Claims")
        self.assertEqual(sorted(self.claims()), ["10", "11"])
        send(proc.pid, first)
        announce = "interrupted; releasing Claim for #11 and Feature #10, please wait"
        self.until(lambda: announce in self.output(out), "the Tick said so", timeout=5)
        # Said at once: the agent is still running and nothing has
        # been pushed to origin yet.
        self.assertEqual(self.releases(mark), [])
        if send == os.kill:
            self.assertIsNone(proc.poll(), self.output(out))
            self.assertNotIn("agent-term", self.world.log_lines())
            self.assertNotIn("agent-int-1", self.world.log_lines())
        self.assertEqual(sorted(self.claims()), ["10", "11"])
        open(gate, "w").close()
        self.assertEqual(proc.wait(timeout=60), 128 + first, self.output(out))
        text = self.output(out)
        self.assertEqual(self.claims(), {}, text)
        self.assertLess(text.index(announce),
                        text.index("released Claim for #11"), text)

    def test_an_interrupt_with_nothing_held_says_there_is_nothing_to_release(self):
        self.world.set_backlog([ready_story(7)])
        self.working_agents()
        # Selection's read of the Claims (the reclaim's read comes first)
        # hangs until it is interrupted: no Claim is held yet.
        shim = os.path.join(self.tmp.name, "hanging-git")
        os.makedirs(shim)
        _write_exec(os.path.join(shim, "git"), """#!/usr/bin/env bash
if [[ "$1" == ls-remote && "$*" == *"refs/ralph/claims/*"* ]]; then
  echo x >> "$LISTINGS"
  if (( $(wc -l <"$LISTINGS") == 2 )); then
    echo listing >> "$RALPH_LOG"
    while :; do sleep 0.05; done
  fi
fi
exec "%s" "$@"
""" % shutil.which("git"))
        proc, out = self.start_tick(PATH=shim + os.pathsep + self.world.env()["PATH"],
                                    LISTINGS=os.path.join(self.tmp.name, "listings"))
        self.until(lambda: "listing" in self.world.log_lines(), "selection began")
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=60)
        text = self.output(out)
        self.assertIn("interrupted; no Claim to release", text)
        self.assertNotIn("worked=7", self.world.log_lines())
        self.assertEqual(self.claims(), {})

    # --- reconciliation has the same trap ----------------------------------

    def test_reconciliation_still_releases_when_interrupted_twice(self):
        for second in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(second=second.name):
                self.reconcile_interrupted(second)

    def reconcile_interrupted(self, second):
        # A blocked Story the arbitration pass claims; its human-decision read
        # hangs, so the Tick is interrupted inside `reconcile_with_claim`.
        story = feature_story(11, 10)
        story["labels"] = [{"name": n} for n in ("state:blocked", "type:afk", "prio:1")]
        self.world.set_backlog([prd(10), story])
        if os.path.exists(self.world.log):
            os.remove(self.world.log)
        gh = os.path.join(self.world.mockbin, "gh")
        if not os.path.exists(gh + ".real"):
            os.rename(gh, gh + ".real")
        _write_exec(gh, """#!/usr/bin/env bash
if [[ "$1 $2 $3" == "issue view 11" ]] \\
   && git ls-remote origin refs/ralph/claims/10 | grep -q .; then
  echo reconciling >> "$RALPH_LOG"
  exec sleep infinity  # a loop can survive the SIGINT; see `held_agents`
fi
exec "%s.real" "$@"
""" % gh)
        env, mark = self.slow_release()
        if os.path.exists(mark):
            os.remove(mark)
        proc, out = self.start_tick(**env)
        self.until(lambda: "reconciling" in self.world.log_lines(),
                   "arbitration holds both Claims")
        self.assertEqual(sorted(self.claims()), ["10", "11"])
        os.killpg(proc.pid, signal.SIGINT)
        self.until(lambda: self.releases(mark), "the release began")
        os.killpg(proc.pid, second)
        proc.wait(timeout=60)
        text = self.output(out)
        self.assertEqual(self.claims(), {}, text)
        self.assertIn("released Claim for #11", text)
        self.assertIn("released Claim for Feature #10", text)


if __name__ == "__main__":
    unittest.main()
