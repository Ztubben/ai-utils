"""`ralph --status`: a read-only report of every Loop on this machine (#197, PRD #196).

The health and attention rules are tested on the pure `build_report`. The rest
runs the real `bin/ralph` with logging fakes of `systemctl`, `journalctl`,
`crontab`, `gh` and `git` on `PATH`: what it discovers, what it prints, its exit
code, and that it changes nothing.
"""
from datetime import datetime, timezone
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "lib"))

import ralph_agent  # noqa: E402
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


class Crontab(unittest.TestCase):
    def ticks(self, text):
        return [(path, env.get("RALPH_SLOT")) for path, env
                in ralph_status.crontab_ticks(text, "/home/me")]

    def test_an_entry_that_runs_a_tick_names_its_repository(self):
        for command in (
                "cd /r && ai-utils/bin/ralph.sh >> .ralph.log 2>&1",
                "cd /r; exec ai-utils/bin/ralph --run",
                "cd '/r' && /usr/bin/flock -n /tmp/l /bin/bash ai-utils/bin/ralph.sh",
                "/bin/bash -lc 'cd /r && ai-utils/bin/ralph.sh > /dev/null'",
                "flock -n /tmp/l -c 'cd /r && ai-utils/bin/ralph.sh'",
                "env -C /r /x/bin/ralph.sh", "(cd /r && bin/ralph.sh)",
                ". ~/.profile; [ -d /r ] && cd /r && bin/ralph.sh",
                "if cd /r; then bin/ralph.sh; fi", "R=/r; cd $R && bin/ralph.sh",
                "cd / && cd r && bin/ralph.sh", "cd /r && bin/ralph.sh # nightly"):
            with self.subTest(command=command):
                self.assertEqual(self.ticks("0 */5 * * * %s\n" % command), [("/r", None)])

    def test_the_home_directory_is_where_an_entry_starts(self):
        self.assertEqual(self.ticks(
            "@hourly cd ~/a && bin/ralph.sh\n@daily cd $HOME/b && bin/ralph.sh\n"
            "@reboot cd c && bin/ralph.sh\nHOME=/srv\n@daily cd d && bin/ralph.sh\n"),
            [("/home/me/a", None), ("/home/me/b", None), ("/home/me/c", None),
             ("/srv/d", None)])

    def test_the_slot_comes_from_the_entry_or_a_variable_above_it(self):
        self.assertEqual(self.ticks(
            "0 1 * * * cd /r && bin/ralph.sh\n"
            "0 1 * * * cd /r && RALPH_SLOT=2 bin/ralph.sh\n"
            "0 1 * * * cd /r && env RALPH_SLOT=3 bin/ralph.sh\n"
            'RALPH_SLOT = "4"\n'
            "0 1 * * * cd /r && bin/ralph.sh\n"
            "0 1 * * * export RALPH_SLOT=5; cd /r && bin/ralph.sh\n"
            "0 1 * * * cd /r && bin/ralph.sh\n"),
            [("/r", None), ("/r", "2"), ("/r", "3"), ("/r", "4"), ("/r", "5"), ("/r", "4")])

    def test_what_runs_no_tick_is_no_loop(self):
        self.assertEqual(self.ticks(
            "# 0 1 * * * cd /r && bin/ralph.sh\n\nPATH=/r/bin/ralph.sh\n"
            "0 1 * * * test -x /r/bin/ralph.sh\n0 1 * * * echo 'cd /r; bin/ralph.sh'\n"
            "0 1 * * * bash -n /r/bin/ralph.sh\n0 1 * * * cat%cd /r; bin/ralph.sh\n"
            "0 1 * * * true # ; bin/ralph.sh\nnonsense\n"), [])


class LockSlots(unittest.TestCase):
    """Slots with no unit, known by their Tick lock alone."""

    def report(self, *slots, **more):
        return ralph_status.build_report(dict({
            "host": "box", "monotonic": 0.0, "services": [], "timers": [],
            "repositories": {}, "journals": {},
            "lock_slots": [dict(zip(("repository", "slot", "running"), slot))
                           for slot in slots]}, **more), NOW)

    def test_health_is_the_lock_and_no_timer_is_missed(self):
        found = self.report(("/r", "2", False), ("/r", "1", True))
        self.assertEqual([(row["slot"], row["unit"], row["health"])
                          for row in found["loops"][0]["slots"]],
                         [("1", None, "running"), ("2", None, "idle")])
        self.assertEqual(found["attention"], [])
        self.assertIn("unknown", ralph_status.render_text(found))

    def test_a_slot_with_a_unit_is_one_row_the_units(self):
        found = self.report(("/code/app", "1", False), ("/code/app", "2", False),
                            services=[failed()], timers=[timer()])
        self.assertEqual([(row["slot"], row["unit"]) for row in found["loops"][0]["slots"]],
                         [("1", "ralph.service"), ("2", None)])
        self.assertEqual(kinds(found), ["failed-tick"])

    def test_a_tick_started_by_hand_in_an_idle_units_slot_is_running(self):
        found = self.report(("/code/app", "1", True), services=[service()], timers=[timer()])
        self.assertEqual([(row["unit"], row["health"], row["last_start"], row["last_result"])
                          for row in found["loops"][0]["slots"]],
                         [("ralph.service", "running", None, None)])

    def test_a_failed_unit_stays_failed_while_its_slot_runs(self):
        found = self.report(("/code/app", "1", True), services=[failed()], timers=[timer()])
        self.assertEqual(only_slot(found)["health"], "failed")
        self.assertEqual(kinds(found), ["failed-tick"])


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
elif tool == "crontab":
    if args != ["-l"]:
        sys.exit("unexpected crontab %s" % args)
    if world.get("crontab_error"):
        sys.exit(world["crontab_error"])
    if world["crontab"] is None:
        sys.exit("no crontab for me")
    print(world["crontab"])
elif tool == "journalctl":
    print("fatal: loose object is corrupt")
elif tool == "gh":
    if os.environ.get("GH_REPO"):  # as the real gh: it wins over the cwd
        print(json.dumps({"nameWithOwner": os.environ["GH_REPO"]}))
        sys.exit()
    if os.getcwd() in world["gh_errors"]:
        sys.exit(world["gh_errors"][os.getcwd()])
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
        self.locks_taken = os.path.join(self.tmp, "locks.log")
        git = subprocess.run(["bash", "-c", "command -v git"], check=True, text=True,
                             stdout=subprocess.PIPE).stdout.strip()
        for tool in ("systemctl", "journalctl", "crontab", "gh", "git"):
            path = os.path.join(self.bin, tool)
            with open(path, "w") as fh:
                fh.write(FAKE)
            os.chmod(path, 0o755)
        self.app, self.other = self.repo("app"), self.repo("other")
        self.world = {"git": git, "units": {}, "files": [], "unlisted": [], "gh_errors": {},
                      "crontab": None}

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
        with open(os.path.join(self.tmp, "world.json"), "w") as fh:
            json.dump(self.world, fh)
        env = dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"], TZ="UTC",
                   FAKE_WORLD=os.path.join(self.tmp, "world.json"), FAKE_LOG=self.log)
        # The fakes on PATH must win over a Tick's own provider binaries.
        for adapter in ralph_agent.PROVIDERS.values():
            env.pop(adapter.binary_env, None)
        # As inside a Tick: a read-only subcommand is never fenced.
        env["RALPH_SLOT"] = "3"
        env["PYTHONPATH"] = self.lock_trap()
        return subprocess.run([RALPH, "--status"] + list(args), cwd=self.tmp, env=env,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def lock_trap(self):
        """A `sitecustomize` that logs every lock a Python process asks for, and
        a `flock` that does the same for a shell."""
        folder = os.path.join(self.tmp, "trap")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "sitecustomize.py"), "w") as fh:
            fh.write("import fcntl, os\n"
                     "def trap(*args):\n"
                     "    with open(%r, 'a') as fh:\n"
                     "        fh.write('python\\n')\n"
                     "    raise OSError('a lock was asked for')\n"
                     "fcntl.flock = fcntl.lockf = trap\n" % self.locks_taken)
        path = os.path.join(self.bin, "flock")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\necho flock >> '%s'\nexit 1\n" % self.locks_taken)
        os.chmod(path, 0o755)
        return folder

    def assert_no_lock_taken(self):
        self.assertFalse(os.path.exists(self.locks_taken), "a lock was asked for")

    def slot(self, repo, number="1"):
        """A provisioned Slot, idle: its worktree and its lock file."""
        if not os.path.exists(os.path.join(repo, ".ralph.yml")):
            open(os.path.join(repo, ".ralph.yml"), "w").close()
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t",
                            "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "--detach",
                        "%s.ralph-slot-%s" % (repo, number)], check=True)
        lock = os.path.join(repo, ".git", "ralph-tick-slot-%s.lock" % number)
        open(lock, "w").close()
        return lock

    def hold(self, lock):
        """Hold a Tick lock as `bin/ralph.sh` does: an open descriptor."""
        held = open(lock, "w")
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return held

    def rows(self, done):
        loops = json.loads(done.stdout)["loops"]
        # Before the dict below drops a repository that is listed twice.
        listed = [loop["repository"] for loop in loops]
        self.assertEqual(len(listed), len(set(listed)), "listed twice: %s" % listed)
        return {loop["repository"]: [(row["slot"], row["unit"], row["health"])
                                     for row in loop["slots"]]
                for loop in loops}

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

    def test_no_systemd_is_an_error_not_a_clean_bill_of_health(self):
        self.world["systemctl_error"] = "Failed to connect to bus"
        done = self.status()
        self.assertEqual(done.returncode, 2)
        self.assertIn("Failed to connect to bus", done.stderr)

    def test_an_unknown_argument_is_refused(self):
        for args in (["--nope"], [""], [self.app, "--nope"]):
            with self.subTest(args=args):
                self.assertEqual(self.status(*args).returncode, 2)

    def test_paths_report_exactly_those_repositories(self):
        self.healthy()
        self.world["crontab"] = "@daily cd %s && bin/ralph.sh" % self.other
        third = self.repo("third")
        self.hold(self.slot(third, "2"))
        self.slot(third, "10")
        done = self.status("--json", third)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(self.rows(done),
                         {third: [("2", None, "running"), ("10", None, "idle")]})
        self.assertEqual(json.loads(done.stdout)["loops"][0]["name"], "o/third")
        self.assert_no_lock_taken()

    def test_a_given_repository_keeps_its_units(self):
        self.units(failed("ralph.service", self.app), timer(),
                   service("other.service", self.other), timer("other.timer"))
        self.slot(self.app)
        self.slot(self.app, "2")
        done = self.status(self.app, "--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual(self.rows(done), {self.app: [("1", "ralph.service", "failed"),
                                                      ("2", None, "idle")]})

    def test_every_path_into_a_repository_is_that_repository(self):
        self.slot(self.app)
        link, folder = os.path.join(self.tmp, "link"), os.path.join(self.app, "docs")
        os.symlink(self.app, link)
        os.mkdir(folder)
        done = self.status("--json", "app", link, folder, self.app + ".ralph-slot-1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.rows(done), {self.app: [("1", None, "idle")]})

    def test_a_running_slot_without_a_worktree_is_shown(self):
        # RALPH_SLOT_DIR may put the worktree anywhere; the lock still says it runs.
        self.slot(self.app)
        self.hold(os.path.join(self.app, ".git", "ralph-tick-slot-4.lock"))
        open(os.path.join(self.app, ".git", "ralph-tick-slot-5.lock"), "w").close()
        self.assertEqual(self.rows(self.status("--json", self.app)),
                         {self.app: [("1", None, "idle"), ("4", None, "running")]})

    def test_a_hand_started_tick_shows_in_the_units_row(self):
        self.units(service("ralph.service", self.app), timer())
        self.hold(self.slot(self.app))
        for args in ((), (self.app,)):
            with self.subTest(args=args):
                self.assertEqual(self.rows(self.status("--json", *args)),
                                 {self.app: [("1", "ralph.service", "running")]})

    def test_a_lock_that_was_let_go_is_idle_again(self):
        held = self.hold(self.slot(self.app))
        self.assertEqual(self.rows(self.status("--json", self.app)),
                         {self.app: [("1", None, "running")]})
        held.close()
        self.assertEqual(self.rows(self.status("--json", self.app)),
                         {self.app: [("1", None, "idle")]})

    def test_a_path_that_is_no_target_repository_is_unreadable(self):
        self.slot(self.app)
        gone, plain = os.path.join(self.tmp, "gone"), os.path.join(self.tmp, "plain")
        os.mkdir(plain)
        done = self.status("--json", self.app, gone, plain, self.other)
        self.assertEqual(done.returncode, 3, done.stderr)
        document = json.loads(done.stdout)
        self.assertEqual({(item["kind"], item["loop"]) for item in document["attention"]},
                         {("unreadable-repository", path) for path in (gone, plain, self.other)})
        errors = {loop["repository"]: loop["error"] for loop in document["loops"]}
        self.assertIsNone(errors[self.app])
        self.assertIn("does not exist", errors[gone])
        self.assertIn("not a git repository", errors[plain])
        self.assertIn(".ralph.yml", errors[self.other])
        text = self.status(gone)
        self.assertLess(text.stdout.index("Needs attention"), text.stdout.index("does not exist"))

    def test_paths_need_no_systemd_but_the_report_says_it_is_missing(self):
        self.world["systemctl_error"] = "Failed to connect to bus"
        self.slot(self.app)
        done = self.status(self.app)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Failed to connect to bus", done.stdout)
        self.assertIn("idle", done.stdout)

    def test_a_crontab_loop_is_found_beside_the_systemd_ones(self):
        self.units(service("ralph.service", self.app), timer())
        self.world["crontab"] = (
            "PATH=/usr/bin:/bin\n"
            "0 */5 * * *   cd %s && ai-utils/bin/ralph.sh >> .ralph.log 2>&1\n"
            "0 */5 * * *   cd %s && RALPH_SLOT=2 ai-utils/bin/ralph.sh\n"
            "0 3 * * *     /usr/bin/backup" % (self.other, self.other))
        self.slot(self.other)
        self.hold(self.slot(self.other, "2"))
        done = self.status("--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.rows(done), {
            self.app: [("1", "ralph.service", "idle")],
            self.other: [("1", None, "idle"), ("2", None, "running")]})
        self.assert_no_lock_taken()

    def test_a_repository_found_both_ways_is_listed_once(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.app, link)
        self.units(service("ralph.service", self.app), timer())
        self.world["crontab"] = "@daily cd %s/ && bin/ralph.sh" % link
        done = self.status("--json")
        self.assertEqual(self.rows(done), {self.app: [("1", "ralph.service", "idle")]})
        self.units(service("ralph.service", link), timer())
        self.world["crontab"] = "@daily cd %s && bin/ralph.sh" % self.app
        done = self.status("--json")
        self.assertEqual(self.rows(done), {self.app: [("1", "ralph.service", "idle")]})

    def test_a_crontab_entrys_own_lock_directory_is_read(self):
        locks = os.path.join(self.tmp, "locks")
        os.mkdir(locks)
        self.hold(os.path.join(locks, "ralph-tick-slot-1.lock"))
        self.world["crontab"] = "@daily cd %s && RALPH_LOCK_DIR=%s bin/ralph.sh" % (
            self.app, locks)
        self.slot(self.app)
        for args in ((), (self.app,)):
            with self.subTest(args=args):
                self.assertEqual(self.rows(self.status("--json", *args)),
                                 {self.app: [("1", None, "running")]})
        self.assert_no_lock_taken()

    def test_paths_need_a_crontab_that_can_be_read(self):
        # It may name the lock directory, without which "idle" would be a guess.
        self.slot(self.app)
        self.world["crontab_error"] = "crontab: permission denied"
        done = self.status(self.app)
        self.assertEqual(done.returncode, 2)
        self.assertIn("cannot read the crontab", done.stderr)

    def test_a_crontab_loop_whose_repository_is_gone_is_unreadable(self):
        gone = os.path.join(self.tmp, "gone")
        self.world["crontab"] = "@daily cd %s && bin/ralph.sh" % gone
        done = self.status("--json")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertEqual([(item["kind"], item["loop"])
                          for item in json.loads(done.stdout)["attention"]],
                         [("unreadable-repository", gone)])

    def test_a_crontab_that_cannot_be_read_is_an_error(self):
        self.healthy()
        self.world["crontab_error"] = "crontab: permission denied"
        done = self.status()
        self.assertEqual(done.returncode, 2)
        self.assertIn("cannot read the crontab: crontab: permission denied", done.stderr)

    def test_the_lock_trap_catches_a_lock(self):
        # What assert_no_lock_taken rests on.
        env = dict(os.environ, PYTHONPATH=self.lock_trap())
        subprocess.run([sys.executable, "-c", "import fcntl; fcntl.flock(0, 2)"], env=env,
                       stderr=subprocess.DEVNULL)
        self.assertRaises(AssertionError, self.assert_no_lock_taken)

    def test_the_command_changes_nothing(self):
        self.units(failed("ralph.service", self.app), timer(),
                   service("other.service", self.other, ActiveState="activating"),
                   timer("other.timer"))
        self.slot(self.app)
        self.hold(self.slot(self.app, "2"))
        self.world["crontab"] = "@daily cd %s && RALPH_SLOT=2 bin/ralph.sh" % self.app
        before = self.snapshot()
        self.assertEqual(self.status().returncode, 3)
        self.assertEqual(self.status(self.app).returncode, 3)
        # No lock file, ref, FETCH_HEAD, index refresh or clone id anywhere.
        self.assertEqual(self.snapshot(), before)
        self.assert_no_lock_taken()
        reads = {"systemctl": ("list-units", "list-unit-files", "show"), "crontab": ("",),
                 "gh": ("repo view",), "git": ("rev-parse", "worktree list")}
        tools = set()
        for call in self.calls():
            tools.add(call[0])
            if call[0] == "journalctl":
                self.assertFalse([arg for arg in call if arg.startswith(
                    ("--vacuum", "--rotate", "--flush", "--sync"))], call)
                continue
            words = " ".join(arg for arg in call[1:] if not arg.startswith("-"))
            self.assertTrue(words.startswith(reads[call[0]]), call)
        self.assertEqual(tools, {"systemctl", "journalctl", "crontab", "gh", "git"})

    def test_help_documents_it(self):
        done = subprocess.run([RALPH, "--help"], text=True, stdout=subprocess.PIPE)
        self.assertIn("ralph --status [--json] [PATH...]", done.stdout)


if __name__ == "__main__":
    unittest.main()
