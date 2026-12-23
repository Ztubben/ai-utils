"""`ralph --status`: every Loop on this machine and its health (#197, PRD #196).

Read-only. `build_report(observations, now)` is pure: it turns what was
collected (systemd's own unit properties, the crontab, Tick lock state, journal
tails, repository reads) into the versioned report document, which is the
contract -- `--json` prints it, and `render_text` reads nothing else. The
collection below it only asks: no Tick lock, no fetch, no push, no GitHub write.

  ralph_status.py [--json] [PATH...]
      exit 0: nothing needs attention, 3: something does,
      2: bad usage, or systemd or the crontab could not be asked
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import functools
import glob
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_slot  # noqa: E402

VERSION = "ralph-status/v1"
EXIT_ATTENTION = 3

RUNNING, IDLE, FAILED = "running", "idle", "failed"
FAILED_TICK = "failed-tick"
TIMER = "timer"
UNREADABLE = "unreadable-repository"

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
PUNCTUATION = "();<>|&`\n"
VARIABLE_RE = re.compile(r"\$(?:(\w+)|\{(\w+)\})")
CRON_VARIABLE_RE = re.compile(r"""^(["']?)([A-Za-z_]\w*)\1\s*=\s*(.*)$""")
CRON_ENTRY_RE = re.compile(r"^(?:@\w+|\S+(?:\s+\S+){4})\s+(.+)$")
LOCK_RE = re.compile(re.escape(ralph_slot.LOCK_NAME).replace("%s", "(.+)") + "$")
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


def _commands(text):
    """The simple commands of a shell script, each a list of words, without
    their redirections. An approximation: no expansion, no nesting."""
    lexer = shlex.shlex(text, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:  # a lone quote
        return [_split(part) for part in re.split(r"[;&|()`\n]+", text)]
    found, redirected, comment = [[]], False, False
    for token in tokens:
        if token and set(token) <= set(PUNCTUATION):
            comment = comment and "\n" not in token
            redirected = bool(set(token) & set("<>"))
            if not redirected and not comment:
                found.append([])
        elif redirected:
            redirected = False
        elif comment or token.startswith("#"):
            comment = True
        else:
            found[-1].append(token)
    return found


def _expand(word, env):
    """A word with `~` and the variables in *env* filled in."""
    if word == "~" or word.startswith("~/"):
        word = "$HOME" + word[1:]
    return VARIABLE_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), word)


def _assign(words, env):
    for word in words:
        if ASSIGNMENT_RE.match(word):
            key, value = word.split("=", 1)
            env[key] = _expand(value, env)


def _script_ticks(text, cwd, env):
    """The (directory, environment) of each Tick a shell script launches."""
    env = dict(env)
    for words in _commands(text):
        while words and words[0] in SHELL_KEYWORDS:
            words.pop(0)
        if words[:1] == ["cd"]:
            to = [word for word in words[1:] if word not in ("--", "-L", "-P")] or ["~"]
            cwd = os.path.join(cwd, _expand(to[0], env))
        elif words[:1] == ["export"] or all(map(ASSIGNMENT_RE.match, words)):
            _assign(words, env)
        else:
            yield from _command_ticks(words, cwd, env)


def _command_ticks(words, cwd="", env=()):
    """The (directory, environment) of each Tick a command line launches, itself
    or through a launcher. A script path that is only an argument (`test -x`) is
    not run."""
    words, env = list(words), dict(env)
    while words:
        if ASSIGNMENT_RE.match(words[0]):
            _assign([words.pop(0)], env)
            continue
        if words[0] in SHELL_KEYWORDS:
            words.pop(0)
            continue
        if TICK_RE.search(words[0]):
            yield cwd, env
            return
        name = os.path.basename(words.pop(0))
        if name == "ralph" and words[:1] == ["--run"]:
            yield cwd, env
        if name not in LAUNCHERS:
            return
        valued, operands = LAUNCHERS[name]
        inline = False
        while words and words[0].startswith("-"):
            option = words.pop(0)
            flags = "" if option.startswith("--") else option[1:]
            value = words.pop(0) if words and "-" + flags[-1:] in valued else None
            if option in INERT_OPTIONS:
                return
            if name == "env" and option == "-C" and value:
                cwd = os.path.join(cwd, _expand(value, env))
            if name in SHELLS:
                if INERT_SHELL_FLAGS & set(flags) or value == "noexec":
                    return
                inline = inline or "c" in flags
        del words[:operands]
        if name == "flock" and words[:1] in (["-c"], ["--command"]):
            words, inline = words[1:], True
        if inline:
            yield from _script_ticks(" ".join(words), cwd, env)
            return


def runs_tick(service):
    """Whether a service's ExecStart runs a Tick."""
    for path, argv in EXEC_RE.findall(service.get("ExecStart", "")):
        # argv is joined by spaces; only `path` tells where a spaced one ends.
        words = [path] + _split(argv[len(path):]) if argv.startswith(path) else _split(argv)
        if any(True for _ in _command_ticks(words)):
            return True
    return False


def crontab_ticks(text, home):
    """The (directory, environment) of each Tick a user's crontab launches. An
    entry runs in *home*, under the variables set on the lines above it."""
    found, env = [], {"HOME": home}
    for line in text.splitlines():
        line = line.strip()
        variable, entry = CRON_VARIABLE_RE.match(line), CRON_ENTRY_RE.match(line)
        if line.startswith("#"):
            continue
        if variable:
            value = variable.group(3)
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            env[variable.group(2)] = value
        elif entry:
            # An unescaped `%` ends the command; what follows is its input.
            command = re.split(r"(?<!\\)%", entry.group(1))[0].replace("\\%", "%")
            found += [(os.path.normpath(cwd), ran) for cwd, ran
                      in _script_ticks(command, env["HOME"], env)]
    return found


def repository_of(service):
    """The Target Repository a Tick unit drives, or None when it names none."""
    # systemd prints an optional directory (`WorkingDirectory=-/x`) as `!/x`.
    path = service.get("WorkingDirectory", "").lstrip("!")
    return os.path.normpath(path) if path else None


def environment_of(service):
    """The variables a unit sets with `Environment=`."""
    text = service.get("Environment", "")
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    return dict(word.split("=", 1) for word in words if "=" in word)


def slot_of(service):
    """The Slot a Tick unit runs in: RALPH_SLOT in its environment, default 1."""
    return environment_of(service).get(ralph_slot.SLOT_ENV) or ralph_slot.DEFAULT_SLOT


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


def _slot_row(service, timers, journal, now, monotonic, held):
    """One Slot of the report, and its (kind, reason) attention items. *held*:
    its Tick lock is held, so a Tick runs there even if the unit did not start it."""
    unit, health = service["Id"], health_of(service)
    by_hand = held and health == IDLE
    if by_hand:
        health = RUNNING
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
        # The unit's last start is not the start of a Tick it did not launch.
        "last_start": None if by_hand else _iso(started),
        "last_result": service.get("Result") if known and not running else None,
        "timer": timer["Id"] if timer else None,
        "next_fire": _iso(when),
        "journal": [line if len(line) <= JOURNAL_WIDTH else line[:JOURNAL_WIDTH] + "…"
                    for line in journal.get("lines", [])[-JOURNAL_LINES:]],
        "journal_error": journal.get("error"),
    }
    return row, attention


def _lock_row(slot):
    """A Slot no systemd unit runs. Only its Tick lock speaks for it: whether a
    Tick runs now, never how the last one ended or when the next one starts."""
    return {"slot": slot["slot"], "unit": None,
            "health": RUNNING if slot["running"] else IDLE,
            "last_start": None, "last_result": None, "timer": None, "next_fire": None,
            "journal": [], "journal_error": None}


def _slot_order(row):
    number, unit = row["slot"], row["unit"] or ""
    return (0, int(number), "", unit) if re.match(r"^[0-9]+$", number) \
        else (1, 0, number, unit)


def build_report(observations, now):
    """The `ralph-status/v1` report for what was observed. Pure.

    *observations*: `host`; `monotonic`, the clock monotonic timers count on;
    `services` and `timers`, each a dict of systemd's properties with times in
    UTC; `journals`, by unit; `repositories`, by path. Optional:
    `lock_slots`, Slots with or without a unit, each its `repository`, `slot`
    and whether its Tick lock is held (`running`); `paths`, repositories to
    report even with no Slot; `systemd_error`, why systemd gave no units.
    """
    timers = {}
    for timer in observations["timers"]:
        if timer.get("LoadState") != "not-found":
            timers.setdefault(timer.get("Unit"), []).append(timer)
    grouped = {path: [] for path in observations.get("paths") or ()}
    locks = {}
    for slot in observations.get("lock_slots") or ():
        grouped.setdefault(slot["repository"], [])
        locks.setdefault(slot["repository"], []).append(slot)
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
                          now, observations["monotonic"], any(
                              slot["running"] for slot in locks.get(path, [])
                              if slot["slot"] == slot_of(service)))
                for service in grouped[path]]
        # A Slot with a unit is that unit's row, never a second one.
        named = {row["slot"] for row, _ in rows}
        rows += [(_lock_row(slot), []) for slot in locks.get(path, [])
                 if slot["slot"] not in named]
        rows.sort(key=lambda item: _slot_order(item[0]))
        for row, items in rows:
            for kind, reason in items:
                flag(kind, reason, row)
        if error:
            flag(UNREADABLE, "cannot read the repository: %s" % error)
        loops.append({"repository": path, "name": read.get("name"), "error": error,
                      "slots": [row for row, _ in rows]})
    return {"version": VERSION, "generated_at": _iso(now),
            "host": observations["host"],
            "systemd_error": observations.get("systemd_error"), "loops": loops, "attention": attention}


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
    return "unknown" if row["last_start"] or not row["unit"] else "never run"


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
    if report["systemd_error"]:
        out.append("Without systemd units and timers: %s" % report["systemd_error"])
    if not report["loops"]:
        out += ["", "No systemd user service or crontab entry of yours runs a Ralph Loop tick."]
    for loop in report["loops"]:
        title = loop["repository"] or "(no repository)"
        if loop["name"]:
            title += "  (%s)" % loop["name"]
        out += ["", title]
        if loop["error"]:
            out.append("  error: %s" % loop["error"])
        if not loop["slots"]:
            if not loop["error"]:
                out.append("  no Slot yet: no Tick has run here")
            continue
        table = [("SLOT", "UNIT", "HEALTH", "LAST START", "RESULT", "NEXT FIRE")]
        table += [(row["slot"], row["unit"] or "-", row["health"], _local(row["last_start"]),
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
    return "\n".join(_clean(line) for line in out) + "\n"


# --- collection: asks, never changes anything ------------------------------

class Unavailable(Exception):
    """A source of Loops could not be asked, so there is no report to give."""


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
        raise Unavailable("cannot ask systemd: %s" % error)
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
    """The repository's GitHub name, or why the Loop's backlog is out of reach."""
    if not os.path.isdir(path):
        return {"name": None, "error": "%s does not exist" % path}
    _, error = _run(["git", "rev-parse", "--git-dir"], cwd=path)
    if error:
        return {"name": None, "error": error}
    out, error = _run(["gh", "repo", "view", "--json", "nameWithOwner"], cwd=path)
    if error:
        return {"name": None, "error": error}
    try:
        return {"name": json.loads(out)["nameWithOwner"], "error": None}
    except (ValueError, KeyError, TypeError):
        return {"name": None, "error": "gh gave no repository name"}


def _read_units():
    """The units that run a Tick, and every timer."""
    names = _unit_names()
    services = {name for name in names if name.endswith(".service")}
    timers = _show({name for name in names if name.endswith(".timer")}, TIMER_PROPERTIES)
    # A timer names the unit it starts even when nothing has loaded that unit.
    services |= {timer["Unit"] for timer in timers
                 if timer.get("Unit", "").endswith(".service")}
    return [unit for unit in _show(services, SERVICE_PROPERTIES) if runs_tick(unit)], timers


def _read_crontab():
    out, error = _run(["crontab", "-l"])
    # No crontab, or no cron at all, schedules nothing.
    if error and "no crontab for" not in error and "No such file" not in error:
        raise Unavailable("cannot read the crontab: %s" % error)
    return crontab_ticks(out or "", os.path.expanduser("~"))


@functools.lru_cache(maxsize=None)
def _locate(path):
    """The clone *path* lies in: its `repository` (the main worktree), its other
    worktrees, its Slots' path without a number, and its git directory. Or its
    `error`. A Slot, a symlink and a subdirectory all name the same repository."""
    if not os.path.isdir(path):
        return {"repository": path, "error": "%s does not exist" % path}
    out, error = _run(["git", "rev-parse", "--git-common-dir"], cwd=path)
    listing, unlisted = _run(["git", "worktree", "list", "--porcelain"], cwd=path)
    if error or unlisted:
        return {"repository": path, "error": error or unlisted}
    trees = [line[len("worktree "):] for line in listing.splitlines()
             if line.startswith("worktree ")]
    main = trees[0]
    if not os.path.exists(os.path.join(main, ".git")):
        # git names a submodule's git directory here, where no one works.
        top, _ = _run(["git", "rev-parse", "--show-toplevel"], cwd=path)
        main = (top or "").rstrip("\n") or main
    return {"repository": main, "error": None, "worktrees": trees[1:],
            "slot_prefix": ralph_slot.slot_dir(trees[0], ""),
            "common": os.path.join(path, out.rstrip("\n"))}


def _held_locks():
    """The (device, inode) of every Tick lock held on this machine, as far as this
    user may see. Read from the open descriptors in /proc: trying the lock would
    take it, and a Tick starting at that moment would exit."""
    if not os.path.isdir("/proc/self/fdinfo"):
        raise Unavailable("cannot read Tick locks: this system has no /proc/PID/fdinfo")
    held = set()
    for descriptor in glob.iglob("/proc/[0-9]*/fd/*"):
        try:
            if not LOCK_RE.search(os.readlink(descriptor)):
                continue
            with open(descriptor.replace("/fd/", "/fdinfo/")) as fh:
                if re.search(r"^lock:.*\bFLOCK\b", fh.read(), re.MULTILINE):
                    found = os.stat(descriptor)
                    held.add((found.st_dev, found.st_ino))
        except OSError:  # it ended meanwhile, or is another user's
            continue
    return held


def _is_held(lock, held):
    try:
        found = os.stat(lock)
    except OSError:
        return False
    return (found.st_dev, found.st_ino) in held


def _worktree_slots(place, held):
    """A clone's Slots: its worktrees by the conventional name, and any other
    whose Tick lock is held (RALPH_SLOT_DIR puts a worktree elsewhere)."""
    prefix = place["slot_prefix"]
    numbers = {tree[len(prefix):] for tree in place["worktrees"]
               if tree.startswith(prefix) and os.path.isdir(tree)}
    for lock in glob.glob(os.path.join(glob.escape(place["common"]),
                                       ralph_slot.LOCK_NAME % "*")):
        if _is_held(lock, held):
            numbers.add(LOCK_RE.search(lock).group(1))
    return {number: _is_held(ralph_slot.lock_file(place["common"], number), held)
            for number in numbers}


def _given(paths, held):
    """The given repositories: {path: why it cannot be read, or None}, and their Slots."""
    errors, slots = {}, []
    for path in paths:
        place = _locate(os.path.abspath(path))
        repository, error = place["repository"], place["error"]
        found = {} if error else _worktree_slots(place, held)
        # The operator's checkout may be parked on a branch without the config;
        # a repository that has Slots is a Target Repository all the same.
        if not error and not found \
                and not os.path.exists(os.path.join(repository, ".ralph.yml")):
            error = "%s has no .ralph.yml, so it is not a Target Repository" % repository
        if repository not in errors:
            errors[repository] = error
            slots += [{"repository": repository, "slot": number, "running": running}
                      for number, running in found.items()]
    return errors, slots


def _scheduled(launches, held):
    """The Slots that units or crontab entries, each a (directory, environment),
    run their Ticks in."""
    found = []
    for cwd, env in launches:
        place = _locate(cwd)
        number = env.get(ralph_slot.SLOT_ENV) or ralph_slot.DEFAULT_SLOT
        lock_dir = env.get(ralph_slot.LOCK_DIR_ENV) or place.get("common")
        running = bool(lock_dir) and _is_held(
            os.path.join(cwd, ralph_slot.lock_file(lock_dir, number)), held)
        found.append({"repository": place["repository"], "slot": number,
                      "running": running})
    return found


def _one_each(slots):
    """One per repository and Slot, running if any source saw its lock held:
    only the entry that sets RALPH_LOCK_DIR knows where that lock is."""
    found = {}
    for slot in slots:
        key = slot["repository"], slot["slot"]
        found[key] = found.get(key, False) or slot["running"]
    return [{"repository": repository, "slot": number, "running": running}
            for (repository, number), running in found.items()]


def collect(given=()):
    """What this machine says about its Loops, for `build_report`: every one it
    can discover, or exactly the *given* repositories."""
    systemd_error, errors = None, {}
    try:
        ticks, timers = _read_units()
    except Unavailable as exc:
        if not given:
            raise
        ticks, timers, systemd_error = [], [], str(exc)
    for unit in ticks:
        # Filed under its main worktree, the name every source agrees on.
        if repository_of(unit):
            unit["WorkingDirectory"] = _locate(repository_of(unit))["repository"]
    held = _held_locks()
    lock_slots = _scheduled(_read_crontab() + [
        (repository_of(unit), environment_of(unit))
        for unit in ticks if repository_of(unit)], held)
    if given:
        errors, found = _given(given, held)
        ticks = [unit for unit in ticks if repository_of(unit) in errors]
        lock_slots = found + [slot for slot in lock_slots if slot["repository"] in errors]
    lock_slots = _one_each(lock_slots)
    failed = [unit for unit in ticks if health_of(unit) == FAILED]
    paths = sorted(({repository_of(unit) for unit in ticks} - {None})
                   | {slot["repository"] for slot in lock_slots} | set(errors))
    with ThreadPoolExecutor(max_workers=8) as pool:
        journals = pool.map(_read_journal, failed)
        repositories = pool.map(
            lambda path: {"name": None, "error": errors[path]} if errors.get(path)
            else _read_repository(path), paths)
        return {
            "host": socket.gethostname(), "monotonic": time.monotonic(),
            "services": ticks, "timers": timers,
            "journals": dict(zip([unit["Id"] for unit in failed], journals)),
            "repositories": dict(zip(paths, repositories)),
            "paths": list(errors), "lock_slots": lock_slots,
            "systemd_error": systemd_error,
        }


def main(argv):
    paths = [arg for arg in argv if arg != "--json"]
    # An empty path is an unset variable, not the current directory.
    if any(not path or path.startswith("-") for path in paths):
        sys.stderr.write("usage: ralph --status [--json] [PATH...]\n")
        return 2
    try:
        observations = collect(paths)
    except Unavailable as exc:
        sys.stderr.write("ralph --status: %s\n" % exc)
        return 2
    report = build_report(observations, datetime.now(timezone.utc))
    if "--json" in argv:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(render_text(report))
    return EXIT_ATTENTION if report["attention"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
