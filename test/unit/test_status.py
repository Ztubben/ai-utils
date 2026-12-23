"""`ralph --status`: a read-only report of every Loop on this machine (#197, #198, #199,
#201, PRD #196).

The health and attention rules are tested on the pure `build_report`. The rest
runs the real `bin/ralph` with logging fakes of `systemctl`, `journalctl`, `ps`, `gh`
and `git` on `PATH`: what it discovers, what it prints, its exit code, and that
it changes nothing.
"""
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_fallback  # noqa: E402
import ralph_implementation  # noqa: E402
import ralph_slot  # noqa: E402
import ralph_status  # noqa: E402

RALPH = os.path.join(REPO_ROOT, "bin", "ralph")
NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
STARTED = "Mon 2026-12-21 10:02:00 UTC"
NEXT = "Mon 2026-12-21 15:00:00 UTC"


def service(name="ralph.service", repo="/code/app", **props):
    command = props.pop("command", repo + "/ai-utils/bin/ralph.sh")
    found = {
        "Id": name, "LoadState": "loaded", "ActiveState": "inactive",
        "SubState": "dead", "Result": "success", "ExecMainCode": "1",
        "ExecMainStatus": "0", "ExecMainStartTimestamp": STARTED,
        "InactiveExitTimestamp": STARTED, "InvocationID": "a" * 32,
        "ExecStart": "{ path=%s ; argv[]=%s ; ignore_errors=no ; start_time=[n/a] ; "
                     "stop_time=[n/a] ; pid=0 ; code=(null) ; status=0/0 }"
                     % (command.split()[0], command),
        "WorkingDirectory": repo, "Environment": "",
    }
    found.update(props)
    return found


def failed(name="ralph.service", repo="/code/app", **props):
    return service(name, repo, **dict(
        {"ActiveState": "failed", "SubState": "failed", "Result": "exit-code",
         "ExecMainStatus": "1"}, **props))


def timer(name="ralph.timer", unit=None, **props):
    found = {
        "Id": name, "LoadState": "loaded", "ActiveState": "active",
        "SubState": "waiting", "UnitFileState": "enabled",
        "Unit": unit or name.replace(".timer", ".service"),
        "NextElapseUSecRealtime": NEXT, "NextElapseUSecMonotonic": "0",
        "LastTriggerUSec": STARTED,
    }
    found.update(props)
    return found


def issue(number, *labels, **fields):
    return {"number": number, "title": "Story %d" % number,
            "labels": [{"name": name} for name in ("type:afk",) + labels],
            "state": fields.get("state", "OPEN"),
            "body": fields.get("body") or "Parent: None\nDepends on: %s\n"
                    % fields.get("depends", "None")}


def fallback(number, **fields):
    return dict(issue(number, body=ralph_fallback.body(
        "abc123", "test step", "boom", "def456", "carl"), **fields), labels=[])


def pull(number, story, **fields):
    return dict({"number": number, "url": "https://github.com/o/app/pull/%d" % number,
                 "body": ralph_implementation.pull_request_body(story)}, **fields)


# One issue of every kind the backlog tells apart, and closed ones it leaves out.
BACKLOG = [
    issue(1, "state:ready"), issue(2, "state:blocked"),
    issue(3, "state:in-progress", "needs-human"), issue(4, "state:in-review"),
    issue(5, "state:in-review"), issue(6, "state:awaiting-bench"),
    dict(issue(7), labels=[{"name": "prd"}, {"name": "state:ready"}]),
    dict(issue(8), labels=[{"name": "ready-for-human"}]),
    issue(9, "state:in-review", "needs-human", state="CLOSED"),
    dict(issue(10, state="CLOSED"), labels=[{"name": "ready-for-human"}])]


def report(services, timers, repositories=None, journals=None, monotonic=0.0):
    return ralph_status.build_report({
        "host": "box", "monotonic": monotonic, "services": services,
        "timers": timers, "repositories": repositories or {},
        "journals": journals or {}}, NOW)


def only_slot(found):
    return found["loops"][0]["slots"][0]


def kinds(found):
    return [item["kind"] for item in found["attention"]]


class Discovery(unittest.TestCase):
    def test_a_loop_is_a_service_that_runs_a_tick_whatever_its_name(self):
        for command in ("/r/ai-utils/bin/ralph.sh", "/bin/bash /r/bin/ralph.sh --x",
                        "/bin/sh -c cd /r && ai-utils/bin/ralph.sh",
                        "/r/ai-utils/bin/ralph --run",
                        "/usr/bin/env -u X A=b /bin/bash -o pipefail /r/bin/ralph.sh",
                        "/usr/bin/flock -n /tmp/lock /usr/bin/timeout -k 5 5h /r/bin/ralph.sh",
                        "/usr/bin/nice -n 10 /r/bin/ralph --run",
                        "/bin/bash -lc 'cd /r; exec ai-utils/bin/ralph.sh >> log 2>&1'",
                        "/bin/sh -c if test -x bin/ralph.sh; then bin/ralph.sh; fi",
                        "/bin/sh -c echo it's time; /r/bin/ralph.sh",
                        "/bin/bash --norc -eu -o pipefail -c /r/bin/ralph.sh",
                        "/usr/bin/flock -n /tmp/lock /bin/bash /r/bin/ralph.sh -n"):
            with self.subTest(command=command):
                found = report([service("odd.service", command=command)],
                               [timer("odd.timer")])
                self.assertEqual(only_slot(found)["unit"], "odd.service")

    def test_a_service_named_ralph_that_runs_something_else_is_not_a_loop(self):
        for command in ("/usr/bin/ralph-web", "/opt/bin/ralph.shim", "/x/bin/ralph --status"):
            with self.subTest(command=command):
                self.assertEqual(report([service(command=command)], [])["loops"], [])

    def test_a_command_that_only_mentions_a_tick_script_is_not_a_loop(self):
        tick = "/code/app/ai-utils/bin/ralph.sh"
        for command in ("/usr/bin/test -x " + tick, "/usr/bin/env test -x " + tick,
                        "/usr/bin/timeout 5 cat " + tick, "/bin/bash /x/lint.sh " + tick,
                        "/bin/sh -c cd /r && shellcheck " + tick,
                        "/bin/sh -c 'test -x ${ROOT}/bin/ralph.sh'",
                        "/usr/bin/echo ralph --run",
                        # A shell that only reads the script, or never opens it.
                        "/bin/bash -n " + tick, "/bin/bash -en " + tick,
                        "/bin/bash -o noexec " + tick, "/bin/bash -eo noexec " + tick,
                        "/bin/bash -D " + tick, "/bin/bash --dump-strings " + tick,
                        "/bin/bash -s " + tick,
                        "/bin/sh -nc " + tick, "/bin/sh -n -c " + tick,
                        "/bin/sh -c -n " + tick, "/bin/sh -c 'bash -n %s'" % tick,
                        "/usr/bin/env bash -n " + tick, "/bin/bash --version " + tick,
                        "/usr/bin/timeout --help 5 " + tick):
            with self.subTest(command=command):
                found = report([service(command=command)], [])
                self.assertEqual((found["loops"], found["attention"]), ([], []))

    def test_a_tick_script_under_a_path_with_a_space_is_found(self):
        # systemd joins argv unquoted; `path=` still holds the whole executable.
        path = "/code/my app/ai-utils/bin/ralph.sh"
        found = report([service(ExecStart="{ path=%s ; argv[]=%s ; ignore_errors=no ; "
                                          "start_time=[n/a] }" % (path, path))], [timer()])
        self.assertEqual(only_slot(found)["unit"], "ralph.service")

    def test_units_of_one_repository_are_one_loop_with_a_row_per_slot(self):
        found = report(
            [service("ralph@10.service", Environment="RALPH_SLOT=10"),
             service("ralph@2.service", Environment='"X=a b" RALPH_SLOT=2'),
             service("ralph.service"),
             service("other.service", "/code/other")],
            [timer("ralph@10.timer"), timer("ralph@2.timer"), timer(), timer("other.timer")])
        self.assertEqual([(loop["repository"], [s["slot"] for s in loop["slots"]])
                          for loop in found["loops"]],
                         [("/code/app", ["1", "2", "10"]), ("/code/other", ["1"])])
        self.assertEqual(found["attention"], [])


class Health(unittest.TestCase):
    def test_an_idle_slot_reports_its_last_result_and_next_fire(self):
        slot = only_slot(report([service()], [timer()]))
        self.assertEqual(slot["health"], "idle")
        self.assertEqual(slot["last_start"], "2026-12-21T10:02:00Z")
        self.assertEqual(slot["last_result"], "success")
        self.assertEqual(slot["next_fire"], "2026-12-21T15:00:00Z")

    def test_a_oneshot_tick_that_is_activating_is_running(self):
        # A oneshot unit never reaches `active` while its process runs.
        found = report([service(ActiveState="activating", SubState="start")],
                       [timer(SubState="running", NextElapseUSecRealtime="")])
        self.assertEqual(only_slot(found)["health"], "running")
        self.assertIsNone(only_slot(found)["last_result"])
        self.assertEqual(found["attention"], [])

    def test_a_failed_tick_needs_attention_and_carries_its_journal(self):
        found = report([failed()], [timer()],
                       journals={"ralph.service": {"lines": ["bad object"], "error": None}})
        slot = only_slot(found)
        self.assertEqual((slot["health"], slot["last_result"]), ("failed", "exit-code"))
        self.assertEqual(slot["journal"], ["bad object"])
        self.assertEqual(kinds(found), ["failed-tick"])
        item = found["attention"][0]
        self.assertEqual((item["loop"], item["slot"], item["unit"]),
                         ("/code/app", "1", "ralph.service"))
        self.assertIn("status 1", item["reason"])

    def test_a_killed_tick_names_its_signal(self):
        found = report([failed(Result="signal", ExecMainCode="2", ExecMainStatus="15")],
                       [timer()])
        self.assertIn("signal 15", found["attention"][0]["reason"])

    def test_a_failure_waiting_for_its_restart_is_failed_not_running(self):
        found = report([failed(ActiveState="activating", SubState="auto-restart")], [timer()])
        self.assertEqual(only_slot(found)["health"], "failed")

    def test_a_result_systemd_no_longer_remembers_is_unknown_not_success(self):
        # A restarted user manager reports Result=success for a unit it has not
        # run; the timer still knows when it last fired.
        found = report([service(ExecMainStartTimestamp="n/a", InactiveExitTimestamp="n/a",
                                ExecMainCode="0", InvocationID="")], [timer()])
        slot = only_slot(found)
        self.assertEqual((slot["health"], slot["last_result"], slot["last_start"]),
                         ("idle", None, "2026-12-21T10:02:00Z"))

    def test_a_monotonic_timer_has_a_next_fire(self):
        found = report([service()], [timer(NextElapseUSecRealtime="",
                                           NextElapseUSecMonotonic="1h 2min 3.5s")],
                       monotonic=3600.0)
        self.assertEqual(only_slot(found)["next_fire"], "2026-12-21T12:02:03Z")


class TimerAttention(unittest.TestCase):
    def reason(self, timers):
        found = report([service()], timers)
        self.assertEqual(kinds(found), ["timer"])
        return found["attention"][0]["reason"]

    def test_a_missing_timer(self):
        self.assertIn("no timer", self.reason([]))
        self.assertIn("no timer", self.reason([timer(LoadState="not-found")]))

    def test_a_disabled_timer(self):
        self.assertIn("disabled", self.reason(
            [timer(UnitFileState="disabled", ActiveState="inactive")]))

    def test_a_disabled_timer_that_still_runs_is_flagged_too(self):
        self.assertIn("disabled", self.reason([timer(UnitFileState="disabled")]))

    def test_an_enabled_timer_that_is_stopped(self):
        self.assertIn("not active", self.reason([timer(ActiveState="inactive")]))

    def test_a_timer_that_will_not_fire_again(self):
        self.assertIn("no next fire", self.reason([timer(NextElapseUSecRealtime="")]))

    def test_a_timer_with_another_name_counts_by_the_unit_it_starts(self):
        found = report([service()], [timer("nightly.timer", unit="ralph.service")])
        self.assertEqual(found["attention"], [])

    def test_one_working_timer_is_enough(self):
        found = report([service()], [timer(ActiveState="inactive", UnitFileState="disabled"),
                                     timer("nightly.timer", unit="ralph.service")])
        self.assertEqual(found["attention"], [])
        self.assertEqual(only_slot(found)["timer"], "nightly.timer")


class Repositories(unittest.TestCase):
    def test_an_unreadable_repository_is_its_own_error_and_attention(self):
        found = report([service(), service("b.service", "/code/b")],
                       [timer(), timer("b.timer")],
                       repositories={"/code/app": {"name": None, "error": "no network"},
                                     "/code/b": {"name": "o/b", "error": None}})
        self.assertEqual([loop["error"] for loop in found["loops"]], ["no network", None])
        self.assertEqual(kinds(found), ["unreadable-repository"])
        self.assertIn("no network", found["attention"][0]["reason"])
        self.assertEqual(found["loops"][1]["name"], "o/b")


class Backlog(unittest.TestCase):
    def report(self, issues, pulls=()):
        return report([service()], [timer()], repositories={"/code/app": {
            "name": "o/app", "error": None, "issues": issues, "pulls": list(pulls),
            "open_issues": [item for item in issues if item["state"] == "OPEN"]}})

    def backlog(self, issues, pulls=()):
        return self.report(issues, pulls)["loops"][0]["backlog"]

    def numbers(self, rows):
        return [row["number"] for row in rows]

    def test_open_stories_are_counted_by_state(self):
        # Every state is there, so a zero is a fact; a PRD is not a Story.
        self.assertEqual(self.backlog(BACKLOG)["counts"], {
            "ready": 1, "in-progress": 1, "in-review": 2, "awaiting-bench": 1, "blocked": 1})
        self.assertEqual(set(self.backlog([])["counts"].values()), {0})

    def test_needs_human_stories_and_blockers_are_listed(self):
        found = self.backlog(BACKLOG)
        self.assertEqual(found["needs_human"],
                         [{"number": 3, "title": "Story 3", "state": "in-progress"}])
        self.assertEqual(found["blockers"], [{"number": 8, "title": "Story 8"}])

    def test_a_story_in_review_names_its_managed_pull_request(self):
        # As the Loop finds it: by the marker and the Story reference.
        human = pull(41, 5, body="Refs #5")
        rows = self.backlog(BACKLOG, [human, pull(40, 4), pull(42, 55)])["in_review"]
        self.assertEqual(rows, [
            {"number": 4, "title": "Story 4", "pull_requests": [
                {"number": 40, "url": "https://github.com/o/app/pull/40"}]},
            {"number": 5, "title": "Story 5", "pull_requests": []}])

    def test_a_circuit_breaker_halt_needs_attention(self):
        found = self.report([issue(1, "state:ready"),
                             issue(2, "state:blocked", "needs-human")])
        self.assertEqual(kinds(found), ["breaker-halt"])
        self.assertIn("#2", found["attention"][0]["reason"])
        self.assertNotIn("\n", found["attention"][0]["reason"])
        backlog = found["loops"][0]["backlog"]
        self.assertEqual(self.numbers(backlog["halted_by"]), [2])
        self.assertEqual(backlog["next_tick"]["action"], "halt")
        self.assertIn("needs-human", backlog["next_tick"]["reason"])
        self.assertIn("halt (needs-human", ralph_status.render_text(found))

    def test_a_blocked_or_a_parked_story_alone_is_no_halt(self):
        self.assertEqual(self.report(BACKLOG)["attention"], [])
        self.assertEqual(self.report([issue(1, "state:blocked", "needs-human",
                                            state="CLOSED")])["attention"], [])

    def test_an_open_fallback_issue_needs_attention(self):
        found = self.report([fallback(3), issue(4, "state:ready")])
        self.assertEqual(kinds(found), ["fallback-issue"])
        reason = found["attention"][0]["reason"]
        self.assertIn("#3", reason)
        self.assertIn("abc123", reason)
        self.assertNotIn("\n", reason)
        self.assertEqual(found["loops"][0]["backlog"]["fallback_issue"]["number"], 3)
        self.assertEqual(self.report([fallback(3, state="CLOSED")])["attention"], [])

    def test_an_unread_backlog_is_absent_not_empty(self):
        found = report([service()], [timer()], repositories={
            "/code/app": {"name": None, "error": "no network"}})
        self.assertIsNone(found["loops"][0]["backlog"])
        self.assertNotIn("next tick", ralph_status.render_text(found))


def claim(issue, holder="box:1", left=600, clone="c1", error=None):
    return {"issue": issue, "holder": holder, "expiry": NOW.timestamp() + left,
            "clone": clone, "error": error}


def heartbeat(*issues, slot="1", clone="c1", common="/code/app/.git"):
    return {"issues": list(issues), "slot": slot, "clone": clone, "common": common}


def process(pid, ppid, args, elapsed=60):
    return {"pid": pid, "ppid": ppid, "elapsed": elapsed, "args": args}


def running(name="ralph.service", repo="/code/app", **props):
    return service(name, repo, **dict(
        {"ActiveState": "activating", "SubState": "start", "MainPID": "100"}, **props))


TREE = [process(1, 0, "/sbin/init"), process(100, 1, "bash /r/bin/ralph.sh"),
        process(101, 100, "python3 /r/lib/ralph_agent.py launch implementation"),
        process(102, 101, "claude --print", 7500),
        process(103, 102, "/bin/bash -c codex exec"), process(104, 103, "codex exec", 9)]


class Work(unittest.TestCase):
    def build(self, services=None, claims=(), issues=None, slots=None, processes=TREE,
              active=(), stall_after=4 * 3600, repositories=None, heartbeats=()):
        services = services or [running()]
        return ralph_status.build_report({
            "host": "box", "monotonic": 0.0, "services": services, "journals": {},
            "timers": [timer(unit["Id"].replace(".service", ".timer")) for unit in services],
            "repositories": repositories or {"/code/app": {
                "name": "o/app", "error": None, "common": "/code/app/.git",
                "claims": list(claims), "held_issues": issues or {}}},
            "slots": slots or {unit["Id"]: {
                "path": "/code/app.ralph-slot-1", "branch": None, "branch_issue": None,
                "clone": "c1"} for unit in services},
            "processes": {"list": processes, "error": None, "heartbeats": list(heartbeats)},
            "active": list(active),
        }, NOW, stall_after)

    def on_branch(self, issue):
        return {"ralph.service": {"path": "/s", "branch": "ralph/%d-x" % issue,
                                  "branch_issue": issue, "clone": "c1"}}

    def test_the_agent_is_the_one_the_tick_launched_not_one_it_launched_itself(self):
        found = self.build()
        self.assertEqual(only_slot(found)["agent"],
                         {"provider": "claude", "pid": 102, "running_seconds": 7500,
                          "stalled": False})
        self.assertEqual(found["attention"], [])

    def test_an_agent_outside_the_units_tree_is_not_its_agent(self):
        tree = TREE[:3] + [process(500, 1, "claude", 99999)]
        self.assertIsNone(only_slot(self.build(processes=tree))["agent"])
        self.assertIsNone(only_slot(self.build([running(MainPID="0")]))["agent"])

    def test_an_agent_is_recognised_by_path_script_and_override(self):
        for args, provider in (("/home/me/.local/bin/claude --print", "claude"),
                               ("node /usr/bin/codex exec", "codex"),
                               ("/opt/my agent --print", "claude"),
                               ("bash /opt/my agent --print", "claude")):
            with self.subTest(args=args):
                found = self.build([running(Environment='"RALPH_CLAUDE=/opt/my agent"')],
                                   processes=[TREE[1], process(7, 100, args)])
                self.assertEqual(only_slot(found)["agent"]["provider"], provider)

    def test_an_agent_past_the_threshold_is_stalled(self):
        found = self.build(stall_after=7499)
        self.assertTrue(only_slot(found)["agent"]["stalled"])
        self.assertEqual(kinds(found), ["stalled-agent"])
        self.assertEqual(found["attention"][0]["unit"], "ralph.service")
        self.assertIn("pid 102", found["attention"][0]["reason"])
        self.assertEqual(self.build(stall_after=7500)["attention"], [])

    def test_the_default_threshold_is_four_hours(self):
        for elapsed, expected in ((14400, []), (14401, ["stalled-agent"])):
            found = report([running()], [timer()])
            self.assertEqual(found["stall_after"], 14400)
            tree = [TREE[1], process(7, 100, "claude", elapsed)]
            self.assertEqual(kinds(self.build(processes=tree)), expected)

    def test_durations(self):
        for text, seconds in (("4h", 14400), ("90m", 5400), ("1h30m", 5400), ("2d", 172800),
                              ("45s", 45), ("0h", None), ("4", None), ("h", None),
                              ("-1h", None), ("", None)):
            self.assertEqual(ralph_status.parse_duration(text), seconds, text)

    def test_the_story_of_a_feature_slot_is_the_branchs_not_the_prds(self):
        found = self.build(claims=[claim(5), claim(7)], slots=self.on_branch(7),
                           issues={7: {"title": "Seven"}})
        slot = only_slot(found)
        self.assertEqual(slot["story"], {"number": 7, "title": "Seven"})
        self.assertEqual((slot["worktree"], slot["branch"]), ("/s", "ralph/7-x"))

    def test_without_a_branch_the_story_is_the_claim_that_is_no_parent(self):
        issues = {5: {"number": 5, "title": "PRD", "body": "", "labels": [{"name": "prd"}]},
                  7: {"number": 7, "title": "Seven", "body": "Parent: #5", "labels": []}}
        found = self.build(claims=[claim(5), claim(7)], issues=issues)
        self.assertEqual(only_slot(found)["story"]["number"], 7)
        self.assertIsNone(only_slot(self.build(claims=[claim(5), claim(7)]))["story"])

    def test_the_claim_beats_a_stale_branch(self):
        found = self.build(claims=[claim(9)], slots=self.on_branch(7))
        self.assertEqual(only_slot(found)["story"]["number"], 9)

    def test_another_clones_claim_is_not_this_slots_story(self):
        self.assertIsNone(only_slot(self.build(claims=[claim(9, clone="c2")]))["story"])

    def test_an_idle_slot_shows_no_work(self):
        slot = only_slot(self.build([service()], slots=self.on_branch(7)))
        self.assertEqual([slot[key] for key in ("story", "worktree", "branch", "agent")],
                         [None] * 4)

    def test_branch_names_follow_the_configured_pattern(self):
        for branch, pattern, issue in (("ralph/12-a-34", "ralph/{issue}-{slug}", 12),
                                       ("s/a-34/12", "s/{slug}/{issue}", 12),
                                       ("main", "ralph/{issue}-{slug}", None),
                                       (None, "ralph/{issue}-{slug}", None)):
            self.assertEqual(ralph_status.branch_issue(branch, pattern), issue)

    def test_a_live_claim_of_a_running_slot_needs_no_attention(self):
        found = self.build(claims=[claim(7), claim(8, clone=None)])
        self.assertEqual(found["attention"], [])
        self.assertEqual(found["loops"][0]["claims"][0], {
            "issue": 7, "holder": "box:1", "expiry": "2026-12-21T12:10:00Z",
            "expired": False, "orphaned": False, "error": None})

    def test_an_expired_claim_is_flagged_whoever_holds_it(self):
        for holder in ("box:1", "elsewhere:1"):
            found = self.build(claims=[claim(7, holder, left=0)])
            self.assertEqual(kinds(found), ["expired-claim"])
            self.assertTrue(found["loops"][0]["claims"][0]["expired"])
            self.assertIn("#7 held by " + holder, found["attention"][0]["reason"])

    def test_a_claim_of_a_slot_of_this_host_that_is_not_running_is_orphaned(self):
        for held, services in ((claim(7), [service()]),
                               (claim(7, clone=None), [service()]),
                               (claim(7, "box:2"), [running()])):  # a burst that ended
            found = self.build(services, claims=[held])
            self.assertEqual(kinds(found), ["orphaned-claim"])
            self.assertTrue(found["loops"][0]["claims"][0]["orphaned"])

    def test_an_expired_orphan_is_one_attention_item(self):
        found = self.build([service()], claims=[claim(7, left=-60)])
        self.assertEqual(kinds(found), ["expired-claim"])
        self.assertIn("not running", found["attention"][0]["reason"])

    def test_claims_that_only_look_orphaned(self):
        for why, held, options in (
                ("another machine", claim(7, "elsewhere:1"), {}),
                ("a clone no Loop here runs in", claim(7, clone="c9"), {}),
                ("a Tick started during collection", claim(7), {"active": ["ralph.service"]}),
                ("a Tick started by hand", claim(5), {"heartbeats": [heartbeat(7, 5)]}),
                ("a Tick by hand, on old tooling", claim(5, clone=None),
                 {"heartbeats": [heartbeat(7, 5)]})):
            with self.subTest(why):
                self.assertEqual(self.build([service()], claims=[held], **options)
                                 ["attention"], [])

    def test_a_running_slot_of_another_loop_does_not_cover_an_orphan(self):
        repositories = {"/code/app": {"claims": [claim(7), claim(8, clone=None)]},
                        "/code/b": {"claims": []}}
        found = self.build(
            [service(), running("b.service", "/code/b")], repositories=repositories,
            slots={"ralph.service": {"clone": "c1"}, "b.service": {"clone": "c2"}})
        self.assertEqual(kinds(found), ["orphaned-claim"] * 2)

    def test_a_heartbeat_covers_only_the_orphan_it_renews(self):
        """Issue numbers belong to a repository: #7 of another one is another Claim."""
        repositories = {
            "/code/app": {"common": "/code/app/.git", "claims": [claim(7), claim(8, clone=None)]},
            "/code/b": {"common": "/code/b/.git", "claims": [claim(7, clone="c2"),
                                                             claim(8, clone=None)]}}
        found = self.build(
            [service(), service("b.service", "/code/b")], repositories=repositories,
            slots={"ralph.service": {"clone": "c1"}, "b.service": {"clone": "c2"}},
            heartbeats=[heartbeat(7, 8, clone="c2", common="/code/b/.git")])
        self.assertEqual([(item["kind"], item["loop"]) for item in found["attention"]],
                         [("orphaned-claim", "/code/app")] * 2)

    def test_a_heartbeat_of_another_slot_or_an_unknown_one_covers_no_orphan(self):
        for beat in (heartbeat(7, slot="2"), heartbeat(6),
                     heartbeat(7, slot=None, clone=None, common=None)):
            for held in (claim(7), claim(7, clone=None)):
                with self.subTest(beat=beat, held=held):
                    found = self.build([service()], claims=[held], heartbeats=[beat])
                    self.assertEqual(kinds(found), ["orphaned-claim"])

    def test_an_unreadable_lease_is_a_row_and_a_wild_expiry_is_no_crash(self):
        found = self.build(claims=[claim(7, left=1e300),
                                   dict(claim(8, error="bad lease"), holder=None, expiry=None)])
        self.assertEqual(found["loops"][0]["claims"][1]["error"], "bad lease")
        self.assertIn("bad lease", ralph_status.render_text(found))

    def test_the_text_view_shows_the_work_and_the_claims(self):
        text = ralph_status.render_text(self.build(
            claims=[claim(7)], slots=self.on_branch(7), stall_after=60,
            issues={7: {"title": "Seven\x1b[2J"}}))
        for part in ("working on #7 Seven\n", "/s", "ralph/7-x",
                     "claude, pid 102, running 2h 5m (stalled)", "#7     box:1"):
            self.assertIn(part, text)


class Text(unittest.TestCase):
    def test_attention_comes_before_the_loops(self):
        text = ralph_status.render_text(report([failed()], [timer()]))
        self.assertLess(text.index("Needs attention"), text.index("NEXT FIRE"))

    def test_journal_text_cannot_drive_the_terminal(self):
        text = ralph_status.render_text(report(
            [failed()], [timer()],
            journals={"ralph.service": {"lines": ["\x1b[2Jgone\x07"], "error": None}}))
        self.assertIn("gone", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)

    def test_the_text_view_needs_only_the_serialized_report(self):
        found = report([failed()], [timer()])
        self.assertEqual(ralph_status.render_text(json.loads(json.dumps(found))),
                         ralph_status.render_text(found))


class Page(HTMLParser):
    """A rendered page as a browser reads it: its elements, and the text of each."""

    VOID = ("meta",)

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.elements, self.stack = [], []
        self.feed(text)
        self.close()
        assert not self.stack, "unclosed: %s" % self.stack

    def handle_starttag(self, tag, attrs):
        element = {"tag": tag, "attrs": dict(attrs), "text": "",
                   "inside": [parent["tag"] for parent in self.stack]}
        self.elements.append(element)
        if tag not in self.VOID:
            self.stack.append(element)

    def handle_endtag(self, tag):
        assert self.stack.pop()["tag"] == tag, tag

    def handle_data(self, data):
        for element in self.stack:
            element["text"] += data

    def texts(self, tag):
        return [element["text"] for element in self.elements if element["tag"] == tag]


HOSTILE = '<script>alert("x")</script><img src="https://evil.example/x.png">'


class Html(unittest.TestCase):
    def fixture(self, title="A title", line="a log line"):
        """A report with something in every section."""
        issues = [dict(item, title=title) for item in BACKLOG + [
            fallback(20), issue(21, "state:blocked", "needs-human")]]
        units = [running(), failed("ralph@2.service", Environment="RALPH_SLOT=2"),
                 service("b.service", "/code/b")]
        found = ralph_status.build_report({
            "host": "box", "monotonic": 0.0, "services": units,
            "timers": [timer(), timer("ralph@2.timer"), timer("b.timer")],
            "journals": {"ralph@2.service": {"lines": [line], "error": None}},
            "repositories": {
                "/code/app": {"name": "o/app", "error": None, "common": "/code/app/.git",
                              "claims": [claim(4), claim(5, left=-60, holder="far:1")],
                              "held_issues": {4: dict(issue(4), title=title)},
                              "issues": issues, "pulls": [pull(40, 4)],
                              "open_issues": [i for i in issues if i["state"] == "OPEN"]},
                "/code/b": {"name": None, "error": "no network"}},
            "slots": {"ralph.service": {"path": "/code/app.ralph-slot-1", "clone": "c1",
                                        "branch": "ralph/4-x", "branch_issue": 4}},
            "processes": {"list": TREE, "error": None}}, NOW, 3600)
        return json.loads(json.dumps(found))  # what --json prints is enough

    def test_the_page_shows_every_section_of_the_report(self):
        found = self.fixture()
        page = Page(ralph_status.render_html(found))
        body = page.texts("body")[0]
        self.assertEqual({item["kind"] for item in found["attention"]}, {
            "stalled-agent", "failed-tick", "expired-claim", "breaker-halt",
            "fallback-issue", "unreadable-repository"})
        for item in found["attention"]:
            self.assertIn(item["reason"], body)
        for text in ("/code/app", "o/app", "ralph@2.service", "exit-code",
                     "/code/app.ralph-slot-1", "ralph/4-x", "claude, pid 102, running 2h 5m",
                     "far:1", "expired", "#4 A title: PR #40", "#5 A title: no open pull",
                     "#21 A title", "#3 A title (in-progress)", "#8 A title", "#20 A title",
                     "halt (needs-human", "/code/b", "no network"):
            self.assertIn(text, body)
        for state, count in found["loops"][0]["backlog"]["counts"].items():
            self.assertIn("%d %s" % (count, state), body)
        self.assertEqual(page.texts("h2"), ["Needs attention", "/code/app o/app", "/code/b"])

    def test_a_failed_slots_journal_is_in_a_collapsed_block(self):
        page = Page(ralph_status.render_html(self.fixture(line="  boom")))
        block, = [e for e in page.elements if e["tag"] == "details"]
        self.assertNotIn("open", block["attrs"])
        self.assertIn("ralph@2.service", page.texts("summary")[0])
        lines, = [e for e in page.elements if e["tag"] == "pre"]
        self.assertIn("details", lines["inside"])
        self.assertEqual(lines["text"], "  boom")

    def test_the_page_references_nothing_outside(self):
        text = ralph_status.render_html(self.fixture())
        self.assertNotIn("//", text)
        self.assertNotRegex(text, r"(?i)url\(|@import")
        page = Page(text)
        self.assertFalse({"script", "link", "img", "iframe", "a", "base"}
                         & {element["tag"] for element in page.elements})
        for element in page.elements:
            self.assertFalse({"src", "href", "srcset", "style", "action"}
                             & set(element["attrs"]), element)
        self.assertIn("default-src 'none'", text)

    def test_text_from_outside_is_escaped(self):
        plain = Page(ralph_status.render_html(self.fixture()))
        text = ralph_status.render_html(self.fixture(title=HOSTILE, line=HOSTILE + "\x1b[2J"))
        self.assertNotIn("<script", text)
        self.assertNotIn(HOSTILE, text)
        self.assertNotIn("\x1b", text)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", text)
        page = Page(text)
        # It adds no element, and reads as what it was.
        self.assertEqual([e["tag"] for e in page.elements], [e["tag"] for e in plain.elements])
        self.assertEqual(page.texts("pre"), [HOSTILE])
        self.assertIn("#8 " + HOSTILE, page.texts("li"))

    def test_every_string_of_the_report_is_escaped(self):
        def poison(value, key=None):
            if isinstance(value, dict):
                return {name: poison(item, name) for name, item in value.items()}
            if isinstance(value, list):
                return [poison(item) for item in value]
            # The Loop's own words: a time is parsed, and a health compared.
            own = key in ("generated_at", "last_start", "next_fire", "expiry", "health")
            return value + "<b>" if isinstance(value, str) and not own else value
        text = ralph_status.render_html(poison(self.fixture()))
        self.assertIn("&lt;b&gt;", text)
        self.assertNotIn("<b>", text)

    def test_an_empty_machine_and_a_healthy_one_say_so(self):
        self.assertIn("No systemd user service", ralph_status.render_html(report([], [])))
        self.assertIn("Nothing needs attention",
                      ralph_status.render_html(report([service()], [timer()])))


FAKE = r'''#!/usr/bin/env python3
import json, os, sys
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.environ["FAKE_WORLD"]) as fh:
    world = json.load(fh)
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps([tool] + args) + "\n")
if tool == "git":
    os.execv(world["git"], ["git"] + args)
if tool == "systemctl":
    if world.get("systemctl_error"):
        sys.exit(world["systemctl_error"])
    units = world["units"]
    if "list-units" in args:
        for name in units:
            if name not in world["unlisted"]:
                print(name, "loaded inactive dead A description")
    elif "list-unit-files" in args:
        print("ralph@.service static -")
        for name in world["files"]:
            print(name, "disabled enabled")
    elif "show" in args:
        blocks = []
        for name in args[args.index("--") + 1:]:
            props = units.get(name, {"Id": name, "LoadState": "not-found"})
            blocks.append("\n".join("%s=%s" % item for item in props.items()))
        print("\n\n".join(blocks))
    else:
        sys.exit("unexpected systemctl %s" % args)
elif tool == "journalctl":
    print("fatal: loose object is corrupt")
elif tool == "ps":
    if world.get("ps_error"):
        sys.exit(world["ps_error"])
    for row in world["processes"]:
        print("%7d %7d %7d %s" % tuple(row))
elif tool == "gh" and args[:2] == ["issue", "view"]:
    print(json.dumps(next(item for item in world["issues"][os.getcwd()]
                          if item["number"] == int(args[2]))))
elif tool == "gh":
    if os.environ.get("GH_REPO"):  # as the real gh: it wins over the cwd
        print(json.dumps({"nameWithOwner": os.environ["GH_REPO"]}))
        sys.exit()
    if os.getcwd() in world["gh_errors"]:
        sys.exit(world["gh_errors"][os.getcwd()])
    if " ".join(args[:2]) in world["gh_errors"]:
        sys.exit(world["gh_errors"][" ".join(args[:2])])
    if args[:2] in (["issue", "list"], ["pr", "list"]):
        found = world["issues" if args[0] == "issue" else "pulls"].get(os.getcwd(), [])
        if args[args.index("--state") + 1] == "open":
            found = [item for item in found if item.get("state", "OPEN") == "OPEN"]
        fields = args[args.index("--json") + 1].split(",")
        limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
        print(json.dumps([{key: item[key] for key in fields} for item in found[:limit]]))
        sys.exit()
    if args[:2] != ["repo", "view"]:
        sys.exit("unexpected gh %s" % args)
    print(json.dumps({"nameWithOwner": "o/" + os.path.basename(os.getcwd())}))
'''


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)
        self.log = os.path.join(self.tmp, "calls.log")
        git = subprocess.run(["bash", "-c", "command -v git"], check=True, text=True,
                             stdout=subprocess.PIPE).stdout.strip()
        for tool in ("systemctl", "journalctl", "ps", "gh", "git"):
            path = os.path.join(self.bin, tool)
            with open(path, "w") as fh:
                fh.write(FAKE)
            os.chmod(path, 0o755)
        self.app, self.other = self.repo("app"), self.repo("other")
        self.world = {"git": git, "units": {}, "files": [], "unlisted": [], "gh_errors": {},
                      "processes": [], "issues": {}, "pulls": {}}

    def repo(self, name):
        path = os.path.join(self.tmp, name)
        origin = path + ".git"
        for args in (["init", "-q", "--bare", origin], ["init", "-q", path],
                     ["-C", path, "remote", "add", "origin", origin]):
            subprocess.run(["git"] + args, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        return path

    def units(self, *units):
        # The command reads the real clock, so its next fire is far ahead.
        self.world["units"] = {
            unit["Id"]: dict(unit, NextElapseUSecRealtime="Mon 2099-12-21 15:00:00 UTC")
            if unit["Id"].endswith(".timer") else unit for unit in units}

    def status(self, *args):
        return self.ralph("--status", *args)

    def ralph(self, *args, cwd=None):
        with open(os.path.join(self.tmp, "world.json"), "w") as fh:
            json.dump(self.world, fh)
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], TZ="UTC",
                   FAKE_WORLD=os.path.join(self.tmp, "world.json"), FAKE_LOG=self.log)
        # The fakes on PATH must win over a Tick's own provider binaries.
        for adapter in ralph_agent.PROVIDERS.values():
            env.pop(adapter.binary_env, None)
        # As inside a Tick: a read-only subcommand is never fenced.
        env["RALPH_SLOT"] = "3"
        return subprocess.run([RALPH] + list(args), cwd=cwd or self.tmp, env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def calls(self):
        with open(self.log) as fh:
            return [json.loads(line) for line in fh]

    def snapshot(self):
        found = {}
        for repo in (self.app, self.other, self.app + ".git", self.other + ".git"):
            for folder, _, names in os.walk(repo):
                found[folder] = os.stat(folder).st_mtime_ns
                for name in names:
                    path = os.path.join(folder, name)
                    found[path] = os.stat(path).st_mtime_ns
        return found

    def healthy(self):
        self.units(service("ralph.service", self.app), timer(),
                   service("nightly-loop.service", self.other), timer("nightly-loop.timer"),
                   service("dbus.service", "/", command="/usr/bin/dbus-daemon"))

    def test_a_healthy_machine_exits_zero_with_every_loop(self):
        self.healthy()
        done = self.status()
        self.assertEqual(done.returncode, 0, done.stderr)
        for text in ("Nothing needs attention", self.app, "o/app", "ralph.service",
                     self.other, "nightly-loop.service", "idle", "success",
                     "2026-12-21 10:02"):
            self.assertIn(text, done.stdout)
        self.assertNotIn("dbus", done.stdout)

    def test_a_template_instance_is_found_through_its_timer(self):
        self.units(service("ralph@2.service", self.app, Environment="RALPH_SLOT=2"),
                   timer("ralph@2.timer"))
        self.world["unlisted"] = ["ralph@2.service"]
        done = self.status("--json")
        slot = json.loads(done.stdout)["loops"][0]["slots"][0]
        self.assertEqual((slot["unit"], slot["slot"]), ("ralph@2.service", "2"))

    def test_an_unloaded_loop_with_a_disabled_timer_is_found_and_flagged(self):
        self.units(service("ralph.service", self.app),
                   timer(UnitFileState="disabled", ActiveState="inactive"))
        self.world["unlisted"] = self.world["files"] = ["ralph.service", "ralph.timer"]
        done = self.status()
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn("ralph.timer is disabled", done.stdout)

    def test_a_failed_slot_shows_its_last_invocations_journal(self):
        self.units(failed("ralph.service", self.app), timer())
        done = self.status()
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn("loose object is corrupt", done.stdout)
        journal = [call for call in self.calls() if call[0] == "journalctl"]
        self.assertEqual(len(journal), 1)
        self.assertIn("USER_INVOCATION_ID=" + "a" * 32, journal[0])

    def test_json_prints_the_versioned_report(self):
        self.units(failed("ralph.service", self.app), timer())
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        document = json.loads(done.stdout)
        self.assertEqual(document["version"], "ralph-status/v1")
        self.assertEqual([item["kind"] for item in document["attention"]], ["failed-tick"])
        self.assertEqual(document["loops"][0]["slots"][0]["journal"],
                         ["fatal: loose object is corrupt"])

    def test_one_unreadable_repository_does_not_hide_the_others(self):
        gone = os.path.join(self.tmp, "gone")
        plain = os.path.join(self.tmp, "plain")
        os.mkdir(plain)
        self.units(service("ralph.service", self.app), timer(),
                   service("other.service", self.other), timer("other.timer"),
                   service("gone.service", gone), timer("gone.timer"),
                   service("plain.service", plain), timer("plain.timer"))
        self.world["gh_errors"] = {self.other: "gh: not logged in"}
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        loops = {loop["repository"]: loop for loop in json.loads(done.stdout)["loops"]}
        self.assertEqual(len(loops), 4)
        self.assertIsNone(loops[self.app]["error"])
        self.assertIn("not logged in", loops[self.other]["error"])
        self.assertIn("does not exist", loops[gone]["error"])
        self.assertIn("not a git repository", loops[plain]["error"])
        self.assertEqual(loops[self.other]["slots"][0]["health"], "idle")

    def test_a_callers_gh_repo_does_not_answer_for_a_loops_repository(self):
        self.healthy()
        self.world["gh_errors"] = {self.other: "gh: not logged in"}
        with unittest.mock.patch.dict(os.environ, GH_REPO="owner/unrelated"):
            done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        document = json.loads(done.stdout)
        self.assertEqual({loop["repository"]: loop["name"] for loop in document["loops"]},
                         {self.app: "o/app", self.other: None})
        self.assertEqual([(item["kind"], item["loop"]) for item in document["attention"]],
                         [("unreadable-repository", self.other)])

    def git(self, cwd, *args, **options):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t"] + list(args), cwd=cwd,
            check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            **options).stdout.strip()

    def claim(self, repo, issue, slot, left=600, clone=None, message=None):
        """A Claim on the real origin, written by a clone the Loop shares nothing with."""
        writer = os.path.join(self.tmp, "writer")
        if not os.path.isdir(writer):
            self.git(self.tmp, "init", "-q", writer)
        lease = message or ralph_claim.encode(ralph_claim.Lease(slot, time.time() + left, clone))
        oid = self.git(writer, "commit-tree", self.git(writer, "mktree", input=""), input=lease)
        self.git(writer, "push", "-q", repo + ".git", "%s:refs/ralph/claims/%d" % (oid, issue))

    def working(self):
        """`app` runs Slot 2 on Feature Story #7 of PRD #5; `other` is idle, with
        an orphaned, an expired and a malformed Claim."""
        host = socket.gethostname()
        self.git(self.app, "commit", "-q", "--allow-empty", "-m", "x")
        self.git(self.app, "checkout", "-q", "-b", "ralph/99-the-operators-own")
        self.slot = self.app + ".ralph-slot-2"
        self.git(self.app, "worktree", "add", "-q", "-b", "ralph/7-seven", self.slot)
        clone = ralph_slot.clone_id(self.app, {})
        self.claim(self.app, 5, host + ":2", clone=clone)
        self.claim(self.app, 7, host + ":2", clone=clone)
        self.claim(self.other, 11, host + ":1")
        self.claim(self.other, 12, "elsewhere:3", left=-7200)
        self.claim(self.other, 13, "", message="not a lease")
        self.units(running("ralph@2.service", self.app, Environment="RALPH_SLOT=2"),
                   timer("ralph@2.timer"),
                   service("other.service", self.other), timer("other.timer"))
        self.world["issues"] = {self.app: [
            dict(issue(5), title="The PRD", labels=[{"name": "prd"}]),
            dict(issue(7, "state:in-progress", body="Parent: #5"), title="Seven")]}
        self.world["processes"] = [[100, 1, 8000, "bash /r/bin/ralph.sh"],
                                   [102, 100, 7500, "claude --print x"]]

    def test_running_work_and_claims_are_read_from_a_real_origin(self):
        self.working()
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        document = json.loads(done.stdout)
        app, other = document["loops"]
        slot = app["slots"][0]
        self.assertEqual(slot["story"], {"number": 7, "title": "Seven"})
        self.assertEqual(app["backlog"]["counts"]["in-progress"], 1)
        self.assertEqual(app["backlog"]["next_tick"]["story"], 7)
        self.assertEqual((slot["worktree"], slot["branch"]), (self.slot, "ralph/7-seven"))
        self.assertEqual(slot["agent"], {"provider": "claude", "pid": 102,
                                         "running_seconds": 7500, "stalled": False})
        self.assertEqual([(c["issue"], c["holder"]) for c in app["claims"]],
                         [(5, socket.gethostname() + ":2"), (7, socket.gethostname() + ":2")])
        self.assertTrue(all(c["expiry"] for c in app["claims"]))
        self.assertEqual([(c["issue"], c["expired"], c["orphaned"], bool(c["error"]))
                          for c in other["claims"]],
                         [(11, False, True, False), (12, True, False, False),
                          (13, False, False, True)])
        self.assertEqual([(item["kind"], item["loop"]) for item in document["attention"]],
                         [("orphaned-claim", self.other), ("expired-claim", self.other)])

    def test_a_heartbeat_covers_the_claim_of_its_own_repository_only(self):
        """Both Loops idle, both with a live Claim on #7; a Tick started by hand in
        `app` renews its own."""
        self.healthy()
        for repo in (self.app, self.other):
            self.claim(repo, 7, socket.gethostname() + ":1", clone=ralph_slot.clone_id(repo, {}))
        orphaned = lambda: [item["loop"] for item in json.loads(
            self.status("--json").stdout)["attention"] if item["kind"] == "orphaned-claim"]
        self.assertEqual(orphaned(), [self.app, self.other])
        env = {key: value for key, value in os.environ.items() if key != "RALPH_LOCK_DIR"}
        beat = subprocess.Popen(["sleep", "300"], cwd=self.app, env=dict(env, RALPH_SLOT="1"))
        self.addCleanup(beat.wait)
        self.addCleanup(beat.kill)
        self.world["processes"] = [[
            beat.pid, 1, 60, "python3 /r/lib/ralph_claim.py heartbeat-many .ralph.yml 7 "
            + "a" * 40]]
        self.assertEqual(orphaned(), [self.other])

    def test_stall_after_sets_the_threshold(self):
        self.working()
        for args in (("--stall-after", "2h"), ("--json", "--stall-after=2h")):
            self.assertIn("has run for 2h 5m, longer than 2h", self.status(*args).stdout)
        self.assertNotIn("longer than", self.status().stdout)
        for args in (("--stall-after",), ("--stall-after", "soon")):
            self.assertEqual(self.status(*args).returncode, 2)

    def test_reading_claims_adds_only_objects(self):
        self.working()
        for key, value in (("gc.auto", "1"), ("maintenance.auto", "true"),
                           ("fetch.writeCommitGraph", "true"), ("fetch.prune", "true")):
            self.git(self.other, "config", key, value)
        # A tracking ref that origin does not have: a prune would drop it.
        self.git(self.other, "commit", "-q", "--allow-empty", "-m", "x")
        self.git(self.other, "update-ref", "refs/remotes/origin/gone", "HEAD")
        before = self.snapshot()
        self.assertEqual(self.status().returncode, 3)
        after = self.snapshot()
        changed = {path for path in set(before) | set(after)
                   if before.get(path) != after.get(path)}
        self.assertTrue(changed)  # the leases were not there: they were fetched
        for path in changed:
            self.assertRegex(path, r"/(app|other)/\.git/objects(/[0-9a-f]{2}(/[0-9a-f]+)?)?$")
        self.assert_only_reads()

    def test_processes_that_cannot_be_read_are_said_to_be_unknown(self):
        self.working()
        self.world["ps_error"] = "ps: broken"
        self.assertIn("agent:    unknown: ps: broken", self.status().stdout)

    def test_an_unreachable_origin_makes_the_repository_unreadable(self):
        self.healthy()
        self.git(self.other, "remote", "set-url", "origin", self.tmp + "/nowhere.git")
        document = json.loads(self.status("--json").stdout)
        self.assertEqual([(item["kind"], item["loop"]) for item in document["attention"]],
                         [("unreadable-repository", self.other)])
        loop = document["loops"][1]
        self.assertEqual((loop["name"], loop["claims"]), ("o/other", None))
        self.assertIn("nowhere.git", loop["error"])

    def test_no_systemd_is_an_error_not_a_clean_bill_of_health(self):
        self.world["systemctl_error"] = "Failed to connect to bus"
        done = self.status()
        self.assertEqual(done.returncode, 2)
        self.assertIn("Failed to connect to bus", done.stderr)

    def test_an_unknown_argument_is_refused(self):
        self.assertEqual(self.status("--nope").returncode, 2)

    def test_the_next_tick_is_what_a_dry_run_prints(self):
        self.units(service("ralph.service", self.app), timer())
        for issues, expected in (
                ([issue(1, "state:ready", "prio:5"), issue(2, "state:ready", "prio:1")],
                 "start #2"),
                ([issue(1, "state:ready"), issue(2, "state:in-review")], "resume #2"),
                ([issue(1, "state:blocked"), issue(2, "state:ready", depends="#1")], "no-work"),
                ([issue(1, "state:ready"), issue(2, "state:blocked", "needs-human")], "halt")):
            with self.subTest(expected=expected):
                self.world["issues"] = {self.app: issues}
                loop = json.loads(self.status("--json").stdout)["loops"][0]
                tick = loop["backlog"]["next_tick"]
                shown = tick["action"] + (" #%d" % tick["story"] if tick["story"] else "")
                self.assertEqual(shown, expected)
                self.assertEqual(self.ralph("--dry-run", cwd=self.app).stdout.strip(), expected)
                self.assertIn("next tick: " + expected, self.status().stdout)

    def test_each_repository_shows_its_own_backlog(self):
        self.healthy()
        self.world["issues"] = {self.app: BACKLOG, self.other: [issue(1, "state:ready")]}
        self.world["pulls"] = {self.app: [pull(40, 4)]}
        done = self.status()
        self.assertEqual(done.returncode, 0, done.stderr)
        app, other = done.stdout.split(self.other + "  (")
        for text in ("1 ready, 1 in-progress, 2 in-review, 1 awaiting-bench, 1 blocked",
                     "#4 Story 4: https://github.com/o/app/pull/40",
                     "#5 Story 5: no open pull request", "#3 Story 3", "#8 Story 8",
                     "next tick: resume #4 Story 4"):
            self.assertIn(text, app)
        self.assertIn("next tick: start #1", other)

    def test_a_halt_and_an_open_fallback_issue_exit_three(self):
        self.healthy()
        self.world["issues"] = {self.app: [issue(1, "state:blocked", "needs-human")],
                                self.other: [fallback(2)]}
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual([(item["kind"], item["loop"])
                          for item in json.loads(done.stdout)["attention"]],
                         [("breaker-halt", self.app), ("fallback-issue", self.other)])

    def test_open_issues_older_than_the_selection_scan_are_still_reported(self):
        # Selection reads the newest 1,000 issues, open or closed.
        self.units(service("ralph.service", self.app), timer())
        closed = [issue(number, state="CLOSED") for number in range(1100, 100, -1)]
        self.world["issues"] = {self.app: closed + [
            fallback(9), issue(8, "state:ready"), issue(7, "state:in-review"),
            issue(6, "state:blocked", "needs-human")]}
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        found = json.loads(done.stdout)
        # The Loop cannot see #6 either, so it is not halted: #6 is only waiting.
        self.assertEqual([item["kind"] for item in found["attention"]], ["fallback-issue"])
        backlog = found["loops"][0]["backlog"]
        self.assertEqual(backlog["fallback_issue"]["number"], 9)
        self.assertEqual(backlog["counts"], {"ready": 1, "in-progress": 0, "in-review": 1,
                                             "awaiting-bench": 0, "blocked": 1})
        self.assertEqual([row["number"] for row in backlog["in_review"]], [7])
        self.assertEqual([row["number"] for row in backlog["needs_human"]], [6])
        # The decision stays the one a Tick makes from its own read.
        self.assertEqual(backlog["next_tick"]["action"], "no-work")
        self.assertEqual(self.ralph("--dry-run", cwd=self.app).stdout.strip(), "no-work")

    def test_a_backlog_that_cannot_be_listed_is_an_error_not_an_empty_one(self):
        self.units(service("ralph.service", self.app), timer())
        for command in ("issue list", "pr list"):
            with self.subTest(command=command):
                self.world["gh_errors"] = {command: "gh: rate limited"}
                done = self.status("--json")
                self.assertEqual(done.returncode, 3, done.stderr)
                loop = json.loads(done.stdout)["loops"][0]
                self.assertIn("rate limited", loop["error"])
                self.assertEqual((loop["name"], loop["backlog"]), ("o/app", None))

    def test_html_writes_the_page_and_exits_like_the_text_view(self):
        path = os.path.join(self.tmp, "status.html")
        self.healthy()
        for issues, code in ([], 0), ([issue(1, "state:blocked", "needs-human")], 3):
            for args in ("--html", path), ("--html=" + path,):
                with self.subTest(code=code, args=args):
                    self.world["issues"] = {self.app: issues}
                    self.assertEqual(self.status().returncode, code)
                    done = self.status(*args)
                    self.assertEqual((done.returncode, done.stdout, done.stderr), (code, "", ""))
                    with open(path, encoding="utf-8") as fh:
                        page = Page(fh.read())
                    self.assertIn(self.app + " o/app", page.texts("h2"))
                    os.remove(path)

    def test_a_title_that_is_no_valid_text_still_gives_a_page(self):
        path = os.path.join(self.tmp, "status.html")
        self.units(service("ralph.service", self.app), timer())
        self.world["issues"] = {self.app: [dict(issue(1, "state:ready"), title="å \ud800 x")]}
        self.assertEqual(self.status("--html", path).returncode, 0)
        with open(path, encoding="utf-8") as fh:
            self.assertIn("#1 å ? x", fh.read())

    def test_a_page_that_cannot_be_written_is_an_error(self):
        self.healthy()
        done = self.status("--html", os.path.join(self.tmp, "absent", "status.html"))
        self.assertEqual(done.returncode, 2)
        self.assertIn("cannot write", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_html_needs_a_file_and_is_not_json(self):
        for args in (["--html"], ["--html="], ["--html", "--json"], ["--json", "--html", "x"]):
            with self.subTest(args=args):
                done = self.status(*args)
                self.assertEqual(done.returncode, 2)
                self.assertIn("usage:", done.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x")))

    def test_the_command_changes_nothing(self):
        self.world["issues"] = {self.app: BACKLOG + [
            fallback(20), issue(21, "state:blocked", "needs-human")]}
        self.world["pulls"] = {self.app: [pull(40, 4)]}
        self.units(failed("ralph.service", self.app), timer(),
                   service("other.service", self.other, ActiveState="activating"),
                   timer("other.timer"))
        before = self.snapshot()
        self.assertEqual(self.status().returncode, 3)
        self.assertEqual(self.status("--html", os.path.join(self.tmp, "x.html")).returncode, 3)
        # No lock file, ref, FETCH_HEAD, index refresh or clone id anywhere.
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.assert_only_reads(),
                         {"systemctl", "journalctl", "ps", "gh", "git"})

    def assert_only_reads(self):
        """Every logged call is a listed read; the tools that were called."""
        reads = {"systemctl": ("list-units", "list-unit-files", "show"),
                 "gh": ("repo view", "issue list", "issue view", "pr list"),
                 "ps": ("pid=,ppid=,etimes=,args=",),
                 "git": ("rev-parse", "worktree list", "ls-remote origin refs/ralph/claims/*",
                         "show ", "fetch origin ")}
        tools = set()
        for call in self.calls():
            tools.add(call[0])
            if call[0] == "journalctl":
                self.assertFalse([arg for arg in call if arg.startswith(
                    ("--vacuum", "--rotate", "--flush", "--sync"))], call)
                continue
            words = " ".join(arg for arg in call[1:] if not arg.startswith("-"))
            if call[:2] == ["git", "fetch"]:
                self.assertIn("--no-write-fetch-head", call)
                self.assertRegex(words, r"^fetch origin( [0-9a-f]{40})+$")
            self.assertTrue(words.startswith(reads[call[0]]), call)
        return tools

    def test_help_documents_it(self):
        done = subprocess.run([RALPH, "--help"], text=True, stdout=subprocess.PIPE)
        self.assertIn("ralph --status [--json | --html FILE] [--stall-after DURATION]", done.stdout)


if __name__ == "__main__":
    unittest.main()
