"""`ralph --status`: every Loop on this machine, its health (#197) and its
backlog (#199, PRD #196).

Read-only. `build_report(observations, now)` is pure: it turns what was
collected (systemd's own unit properties, journal tails, repository reads) into
the versioned report document, which is the contract -- `--json` prints it, and
`render_text` reads nothing else. The collection below it only asks: no Tick
lock, no fetch, no push, no GitHub write.

  ralph_status.py [--json]   exit 0: nothing needs attention, 3: something does,
                             2: bad usage, or systemd could not be asked
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_fallback  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_select  # noqa: E402
import ralph_slot  # noqa: E402
import ralph_story  # noqa: E402

VERSION = "ralph-status/v1"
EXIT_ATTENTION = 3

RUNNING, IDLE, FAILED = "running", "idle", "failed"
FAILED_TICK = "failed-tick"
TIMER = "timer"
UNREADABLE = "unreadable-repository"
BREAKER_HALT = "breaker-halt"
FALLBACK_ISSUE = "fallback-issue"

# `ralph_select.SCAN` caps open and closed issues together, so closed ones can push
# an old open issue out of it. What is open is therefore read on its own.
OPEN_ISSUES = ["gh", "issue", "list", "--state", "open", "--limit", "1000",
               "--json", "number,title,labels,body,state"]
PULL_REQUESTS = ["gh", "pr", "list", "--state", "open", "--limit", "1000",
                 "--json", "number,url,body"]

JOURNAL_LINES = 20
JOURNAL_WIDTH = 500
COMMAND_TIMEOUT = 30

# A unit is a Loop's by what it runs, never by its name: the Tick script
# itself, or the CLI's `--run`, which is the same Tick.
TICK_RE = re.compile(r"(?:^|/)bin/ralph\.sh$")
EXEC_RE = re.compile(r"path=(.*?) ; argv\[\]=(.*?) ; ignore_errors=")
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
SHELL_KEYWORDS = ("if", "then", "elif", "else", "while", "until", "do", "!", "{")
# Commands that run the command they are given: the options that take a value,
# and how many operands come before that command.
LAUNCHERS = dict({name: (("-o", "-O"), 0) for name in SHELLS}, **{
    "env": (("-u", "-C"), 0), "exec": (("-a",), 0), "nohup": ((), 0),
    "setsid": ((), 0), "nice": (("-n",), 0), "ionice": (("-c", "-n"), 0),
    "timeout": (("-k", "-s"), 1), "flock": (("-w", "-E"), 1),
    "systemd-cat": (("-t", "-p"), 0), "systemd-inhibit": ((), 0)})
# Options that leave the command unrun: any launcher's help, and a shell that
# only reads its script (-n, -D) or takes it from stdin (-s).
INERT_OPTIONS = ("--help", "--version", "--dump-strings", "--dump-po-strings")
INERT_SHELL_FLAGS = set("nDs")
CONTROL_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0a-\x1f\x7f-\x9f]")

SERVICE_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "Result", "ExecMainCode",
    "ExecMainStatus", "ExecMainStartTimestamp", "InactiveExitTimestamp",
    "InvocationID", "ExecStart", "WorkingDirectory", "Environment")
TIMER_PROPERTIES = (
    "Id", "LoadState", "ActiveState", "SubState", "UnitFileState", "Unit",
    "NextElapseUSecRealtime", "NextElapseUSecMonotonic", "LastTriggerUSec")

# How systemd spells a time span, in seconds.
SPAN_UNITS = {"us": 1e-6, "ms": 1e-3, "s": 1, "min": 60, "h": 3600, "d": 86400,
              "w": 604800, "month": 2629800, "y": 31557600}


# --- the pure core ---------------------------------------------------------

def _split(text):
    try:
        return shlex.split(text)
    except ValueError:  # systemd joins argv unquoted, so a quote may be a lone one
        return text.split()


def _command_runs_tick(words):
    """Whether a command line runs a Tick, itself or through a launcher. A
    script path that is only an argument (`test -x`) is not run."""
    words = list(words)
    while words:
        if ASSIGNMENT_RE.match(words[0]) or words[0] in SHELL_KEYWORDS:
            words.pop(0)
            continue
        if TICK_RE.search(words[0]):
            return True
        name = os.path.basename(words.pop(0))
        if name == "ralph":
            return words[:1] == ["--run"]
        if name not in LAUNCHERS:
            return False
        valued, operands = LAUNCHERS[name]
        inline = False
        while words and words[0].startswith("-"):
            option = words.pop(0)
            flags = "" if option.startswith("--") else option[1:]
            value = words.pop(0) if words and "-" + flags[-1:] in valued else None
            if option in INERT_OPTIONS:
                return False
            if name in SHELLS:
                if INERT_SHELL_FLAGS & set(flags) or value == "noexec":
                    return False
                inline = inline or "c" in flags
        if inline:
            return any(_command_runs_tick(_split(part))
                       for part in re.split(r"[;&|()`\n]+", " ".join(words)))
        del words[:operands]
    return False


def runs_tick(service):
    """Whether a service's ExecStart runs a Tick."""
    for path, argv in EXEC_RE.findall(service.get("ExecStart", "")):
        # argv is joined by spaces; only `path` tells where a spaced one ends.
        words = [path] + _split(argv[len(path):]) if argv.startswith(path) else _split(argv)
        if _command_runs_tick(words):
            return True
    return False


def repository_of(service):
    """The Target Repository a Tick unit drives, or None when it names none."""
    # systemd prints an optional directory (`WorkingDirectory=-/x`) as `!/x`.
    path = service.get("WorkingDirectory", "").lstrip("!")
    return os.path.normpath(path) if path else None


def slot_of(service):
    """The Slot a Tick unit runs in: RALPH_SLOT in its environment, default 1."""
    text = service.get("Environment", "")
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    env = dict(word.split("=", 1) for word in words if "=" in word)
    return env.get(ralph_slot.SLOT_ENV) or ralph_slot.DEFAULT_SLOT


def health_of(service):
    active, sub = service.get("ActiveState"), service.get("SubState")
    if active == "failed":
        return FAILED
    # A oneshot Tick is `activating` for as long as it runs, never `active`.
    if active in ("active", "activating", "reloading", "deactivating") \
            and sub != "auto-restart":
        return RUNNING
    return IDLE if service.get("Result", "success") == "success" else FAILED


def parse_time(text):
    """A systemd timestamp printed in UTC, or None for `n/a` and empty."""
    try:
        found = datetime.strptime(text or "", "%a %Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return None
    return found.replace(tzinfo=timezone.utc)


def parse_span(text):
    """A systemd time span (`1h 2min 3.5s`) in seconds, or None when unset."""
    total = 0.0
    for word in (text or "").split():
        match = re.match(r"^([0-9.]+)([a-z]+)$", word)
        if not match or match.group(2) not in SPAN_UNITS:
            return None
        total += float(match.group(1)) * SPAN_UNITS[match.group(2)]
    return total or None


def next_fire(timer, now, monotonic):
    """When a timer fires next, or None. While its Tick runs, systemd still
    names the elapse that started it, so a time already past is no next fire."""
    times = [parse_time(timer.get("NextElapseUSecRealtime"))]
    span = parse_span(timer.get("NextElapseUSecMonotonic"))
    if span is not None:
        times.append(now + timedelta(seconds=span - monotonic))
    times = [when for when in times if when and when >= now]
    return min(times) if times else None


def timer_problem(timer, when, running):
    """Why this timer will not keep its Loop running, or None."""
    name, state = timer["Id"], timer.get("UnitFileState", "")
    if state.startswith(("disabled", "linked", "masked")):
        return "timer %s is %s" % (name, state)
    if timer.get("ActiveState") != "active":
        return "timer %s is enabled but not active, so it will not fire" % name
    if when is None and not running:
        return "timer %s has no next fire" % name
    return None


def _iso(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ") if when else None


def _failure(service):
    detail = service.get("Result", "unknown")
    status = service.get("ExecMainStatus", "0")
    if status != "0":
        # ExecMainCode is waitid's: 1 exited, 2 killed, 3 dumped core.
        word = "signal" if service.get("ExecMainCode") in ("2", "3") else "status"
        detail += ", %s %s" % (word, status)
    return "last Tick failed (%s)" % detail


def _slot_row(service, timers, journal, now, monotonic):
    """One Slot of the report, and its (kind, reason) attention items."""
    unit, health = service["Id"], health_of(service)
    running = health == RUNNING
    found = []
    for timer in timers:
        when = next_fire(timer, now, monotonic)
        found.append((timer_problem(timer, when, running), when, timer))
    # One working timer is enough; the others are then beside the point.
    late = datetime.max.replace(tzinfo=timezone.utc)
    found.sort(key=lambda item: (item[0] is not None, item[1] or late))
    problem, when, timer = found[0] if found else (
        "no timer starts %s" % unit, None, None)

    started = parse_time(service.get("ExecMainStartTimestamp")) \
        or parse_time(service.get("InactiveExitTimestamp"))
    # A user manager that restarted remembers no run, and says `success` all
    # the same. That is an unknown result; the timer knows when it last fired.
    known = bool(started) or health == FAILED
    if started is None and timer:
        started = parse_time(timer.get("LastTriggerUSec"))

    attention = []
    if health == FAILED:
        attention.append((FAILED_TICK, _failure(service)))
    if problem:
        attention.append((TIMER, problem))
    journal = journal if health == FAILED and journal else {}
    row = {
        "slot": slot_of(service), "unit": unit, "health": health,
        "last_start": _iso(started),
        "last_result": service.get("Result") if known and not running else None,
        "timer": timer["Id"] if timer else None,
        "next_fire": _iso(when),
        "journal": [line if len(line) <= JOURNAL_WIDTH else line[:JOURNAL_WIDTH] + "…"
                    for line in journal.get("lines", [])[-JOURNAL_LINES:]],
        "journal_error": journal.get("error"),
    }
    return row, attention


def _slot_order(row):
    number = row["slot"]
    return (0, int(number), "", row["unit"]) if re.match(r"^[0-9]+$", number) \
        else (1, 0, number, row["unit"])


def _entry(issue, **more):
    return dict({"number": issue["number"], "title": issue["title"]}, **more)


def _backlog(issues, open_issues, pulls):
    """One repository's backlog and its next Tick's decision, and its
    (kind, reason) attention items. *issues* is the read selection makes, and
    alone decides the next Tick and whether the Loop is halted."""
    stories = ralph_select.normalize(issues)
    opened = sorted(ralph_select.normalize(open_issues), key=lambda s: s["number"])
    work = [s for s in opened if not s["is_prd"] and not s["is_blocker"]]
    managed = ralph_review.review_candidates(pulls)
    halted_by = sorted((s for s in stories if not s["closed"]
                        and ralph_select.breaker_tripped(s)), key=lambda s: s["number"])
    halting = {s["number"] for s in halted_by}
    fallback = ralph_fallback.find(open_issues)
    action = ralph_select.select_next(stories)

    attention = []
    if halted_by:
        attention.append((BREAKER_HALT, "the circuit breaker halted the Loop: %s blocked "
                          "and needs-human" % ", ".join("#%d" % s["number"] for s in halted_by)))
    if fallback:
        attention.append((FALLBACK_ISSUE, "ticks run Last-Known-Good tooling: origin/main %s "
                          "fails preflight (issue #%d)"
                          % (ralph_fallback.failed_commit(fallback["body"])[:12],
                             fallback["number"])))
    return {
        "counts": {state: sum(s["state"] == state for s in work)
                   for state in ralph_story.STATES},
        "in_review": [_entry(s, pull_requests=[
            {"number": pr["number"], "url": pr["url"]} for pr in managed
            if ralph_review_round.references_story(pr, s["number"])])
            for s in work if s["state"] == "in-review"],
        "needs_human": [_entry(s, state=s["state"]) for s in opened
                        if s["needs_human"] and s["number"] not in halting],
        "blockers": [_entry(s) for s in opened if s["is_blocker"]],
        "halted_by": [_entry(s) for s in halted_by],
        "fallback_issue": _entry(fallback) if fallback else None,
        "next_tick": {"action": action.kind, "story": action.number,
                      "title": action.story["title"] if action.story else None,
                      "reason": action.reason or None},
    }, attention


def build_report(observations, now):
    """The `ralph-status/v1` report for what was observed. Pure.

    *observations*: `host`; `monotonic`, the clock monotonic timers count on;
    `services` and `timers`, each a dict of systemd's properties with times in
    UTC; `journals`, by unit; `repositories`, by path,
    each its `name`, `error`, and once read its `issues` (selection's
    read), `open_issues` and open `pulls` (gh JSON).
    """
    timers = {}
    for timer in observations["timers"]:
        if timer.get("LoadState") != "not-found":
            timers.setdefault(timer.get("Unit"), []).append(timer)
    grouped = {}
    for service in observations["services"]:
        if runs_tick(service):
            grouped.setdefault(repository_of(service), []).append(service)

    loops, attention = [], []
    for path in sorted(grouped, key=lambda path: path or ""):
        read = observations["repositories"].get(path) or {}
        error = read.get("error")
        if path is None:
            error = "the unit sets no WorkingDirectory, so its repository is unknown"

        def flag(kind, reason, row=None):
            attention.append({"kind": kind, "loop": path, "reason": reason,
                              "slot": row and row["slot"], "unit": row and row["unit"]})

        rows = [_slot_row(service, timers.get(service["Id"], []),
                          observations["journals"].get(service["Id"]),
                          now, observations["monotonic"])
                for service in grouped[path]]
        rows.sort(key=lambda item: _slot_order(item[0]))
        for row, items in rows:
            for kind, reason in items:
                flag(kind, reason, row)
        if error:
            flag(UNREADABLE, "cannot read the repository: %s" % error)
        backlog = None
        if read.get("issues") is not None:
            backlog, items = _backlog(read["issues"], read["open_issues"], read["pulls"])
            for kind, reason in items:
                flag(kind, reason)
        loops.append({"repository": path, "name": read.get("name"), "error": error,
                      "slots": [row for row, _ in rows], "backlog": backlog})
    return {"version": VERSION, "generated_at": _iso(now),
            "host": observations["host"], "loops": loops, "attention": attention}


# --- the text view: reads the report and nothing else ----------------------

def _clean(text):
    """Text from outside (a log, an error) must not drive the terminal."""
    return CONTROL_RE.sub("", str(text))


def _local(stamp):
    if not stamp:
        return "-"
    when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return when.astimezone().strftime("%Y-%m-%d %H:%M")


def _result(row):
    if row["last_result"]:
        return row["last_result"]
    if row["health"] == RUNNING:
        return "-"
    return "unknown" if row["last_start"] else "never run"


def _backlog_lines(backlog):
    def name(entry):
        return "#%d %s" % (entry["number"], entry["title"])

    tick = backlog["next_tick"]
    decision = tick["action"]
    if tick["story"] is not None:
        decision += " #%d %s" % (tick["story"], tick["title"])
    elif tick["reason"]:
        decision += " (%s)" % tick["reason"]
    out = ["  next tick: " + decision,
           "  stories: " + ", ".join("%d %s" % (count, state)
                                     for state, count in backlog["counts"].items())]
    for title, lines in (
            ("in review", ["%s: %s" % (name(entry), ", ".join(
                pr["url"] for pr in entry["pull_requests"]) or "no open pull request")
                for entry in backlog["in_review"]]),
            ("halted by", [name(entry) for entry in backlog["halted_by"]]),
            ("needs-human", ["%s (%s)" % (name(entry), entry["state"] or "no state")
                             for entry in backlog["needs_human"]]),
            ("blockers", [name(entry) for entry in backlog["blockers"]])):
        if lines:
            out.append("  %s:" % title)
            out += ["    " + line for line in lines]
    return out


def render_text(report):
    out = ["Ralph Loops on %s, %s" % (report["host"], _local(report["generated_at"])), ""]
    if report["attention"]:
        out.append("Needs attention")
        for item in report["attention"]:
            where = item["loop"] or "(no repository)"
            if item["unit"]:
                where += " slot %s (%s)" % (item["slot"], item["unit"])
            out.append("  ! %s: %s" % (where, item["reason"]))
    else:
        out.append("Nothing needs attention.")
    if not report["loops"]:
        out += ["", "No systemd user service on this machine runs a Ralph Loop tick."]
    for loop in report["loops"]:
        title = loop["repository"] or "(no repository)"
        if loop["name"]:
            title += "  (%s)" % loop["name"]
        out += ["", title]
        if loop["error"]:
            out.append("  error: %s" % loop["error"])
        table = [("SLOT", "UNIT", "HEALTH", "LAST START", "RESULT", "NEXT FIRE")]
        table += [(row["slot"], row["unit"], row["health"], _local(row["last_start"]),
                   _result(row), _local(row["next_fire"])) for row in loop["slots"]]
        widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
        out += ["  " + "  ".join(cell.ljust(width) for cell, width
                                 in zip(line, widths)).rstrip() for line in table]
        for row in loop["slots"]:
            if row["journal"]:
                out.append("  journal of %s, last invocation:" % row["unit"])
                out += ["    | " + line for line in row["journal"]]
            if row["journal_error"]:
                out.append("  cannot read the journal of %s: %s"
                           % (row["unit"], row["journal_error"]))
        if loop["backlog"]:
            out += _backlog_lines(loop["backlog"])
    return "\n".join(_clean(line) for line in out) + "\n"


# --- collection: asks, never changes anything ------------------------------

class Unavailable(Exception):
    """systemd could not be asked, so there is no report to give."""


def _run(args, cwd=None, **extra_env):
    """(stdout, None), or (None, why it failed)."""
    # A GIT_DIR or GH_REPO from the caller would answer for its own repository
    # instead of the Loop's.
    env = {key: value for key, value in os.environ.items()
           if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                          "GH_REPO")}
    env.update(LC_ALL="C", SYSTEMD_COLORS="0", GIT_OPTIONAL_LOCKS="0",
               GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0", **extra_env)
    try:
        done = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, errors="replace", timeout=COMMAND_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, "%s did not answer within %ds" % (args[0], COMMAND_TIMEOUT)
    except OSError as exc:
        return None, "cannot run %s: %s" % (args[0], exc.strerror or exc)
    if done.returncode != 0:
        why = " ".join(done.stderr.split())
        return None, why or "%s exited %d" % (args[0], done.returncode)
    return done.stdout, None


def _systemctl(*args):
    # systemctl prints times in its caller's zone, by an abbreviation nothing
    # can parse reliably. `--timestamp=utc` skips a timer's next elapse.
    out, error = _run(["systemctl", "--user", "--no-pager"] + list(args), TZ="UTC")
    if error:
        raise Unavailable(error)
    return out


def _show(names, properties):
    """The properties of each unit. A property systemd prints once per value
    (a second ExecStart) keeps every value."""
    if not names:
        return []
    out = _systemctl("show", "--property=" + ",".join(properties), "--", *sorted(names))
    found = {}
    for block in out.split("\n\n"):
        unit = {}
        for line in block.splitlines():
            key, equals, value = line.partition("=")
            if equals:
                unit[key] = unit[key] + "\n" + value if key in unit else value
        if unit.get("Id"):
            found[unit["Id"]] = unit
    return list(found.values())


def _unit_names():
    """Every service and timer systemd has loaded or has a file for. A template
    itself (`ralph@.service`) is no unit; its instances are loaded ones."""
    names = set()
    for listing in (("list-units", "--all", "--plain", "--full"),
                    ("list-unit-files", "--full")):
        for line in _systemctl(*listing, "--type=service,timer", "--no-legend").splitlines():
            words = line.replace("●", " ").split()
            if words and "@." not in words[0]:
                names.add(words[0])
    return names


def _read_journal(service):
    """The end of the unit's last invocation. The manager's own lines and the
    Tick's output carry its id in different fields."""
    invocation = service.get("InvocationID")
    if not invocation:
        return {"lines": [], "error": "systemd has no invocation on record"}
    out, error = _run(["journalctl", "--user", "--quiet", "--no-pager",
                       "--output=short-iso", "--lines=%d" % JOURNAL_LINES,
                       "_SYSTEMD_INVOCATION_ID=" + invocation, "+",
                       "USER_INVOCATION_ID=" + invocation])
    return {"lines": (out or "").splitlines(), "error": error}


def _read_repository(path):
    """The repository's GitHub name and backlog, or why they are out of reach."""
    if not os.path.isdir(path):
        return {"name": None, "error": "%s does not exist" % path}
    _, error = _run(["git", "rev-parse", "--git-dir"], cwd=path)
    if error:
        return {"name": None, "error": error}
    out, error = _run(["gh", "repo", "view", "--json", "nameWithOwner"], cwd=path)
    if error:
        return {"name": None, "error": error}
    try:
        found = {"name": json.loads(out)["nameWithOwner"], "error": None}
    except (ValueError, KeyError, TypeError):
        return {"name": None, "error": "gh gave no repository name"}
    listings = {}
    for key, command in (("issues", ralph_select.SCAN), ("open_issues", OPEN_ISSUES),
                         ("pulls", PULL_REQUESTS)):
        out, error = _run(command, cwd=path)
        if error:
            return dict(found, error=error)
        try:
            listings[key] = json.loads(out or "[]")
        except ValueError:
            return dict(found, error="%s gave no JSON" % " ".join(command[:3]))
    return dict(found, **listings)


def collect():
    """What this machine says about its Loops, for `build_report`."""
    names = _unit_names()
    services = {name for name in names if name.endswith(".service")}
    timers = _show({name for name in names if name.endswith(".timer")}, TIMER_PROPERTIES)
    # A timer names the unit it starts even when nothing has loaded that unit.
    services |= {timer["Unit"] for timer in timers
                 if timer.get("Unit", "").endswith(".service")}
    ticks = [unit for unit in _show(services, SERVICE_PROPERTIES) if runs_tick(unit)]
    failed = [unit for unit in ticks if health_of(unit) == FAILED]
    paths = sorted({repository_of(unit) for unit in ticks} - {None})
    with ThreadPoolExecutor(max_workers=8) as pool:
        journals = pool.map(_read_journal, failed)
        repositories = pool.map(_read_repository, paths)
        return {
            "host": socket.gethostname(), "monotonic": time.monotonic(),
            "services": ticks, "timers": timers,
            "journals": dict(zip([unit["Id"] for unit in failed], journals)),
            "repositories": dict(zip(paths, repositories)),
        }


def main(argv):
    if argv not in ([], ["--json"]):
        sys.stderr.write("usage: ralph --status [--json]\n")
        return 2
    try:
        observations = collect()
    except Unavailable as exc:
        sys.stderr.write("ralph --status: cannot ask systemd: %s\n" % exc)
        return 2
    report = build_report(observations, datetime.now(timezone.utc))
    if argv:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(render_text(report))
    return EXIT_ATTENTION if report["attention"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
