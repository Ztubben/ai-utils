"""`ralph --status`: every Loop on this machine, its health, its running work, the
Claims on its origin and its backlog (#197, #198, #199, #200, #201, #202, PRD #196).

Read-only. `build_report(observations, now)` is pure: it turns what was
collected (systemd's own unit properties, the crontab, Tick lock state, processes,
journal tails, repository and Claim reads) into the versioned report document,
which is the contract -- `--json` prints it, and `render_text` and `render_html`
read nothing else. The collection below it only asks: no Tick lock, no ref
written, no push, no GitHub write.

  ralph_status.py [--json | --html FILE | --serve PORT] [--stall-after DURATION]
                  [PATH...]
      exit 0: nothing needs attention (or --serve was stopped), 3: something does,
      2: bad usage, systemd or the crontab could not be asked, FILE could not be
      written, or PORT not be served
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import functools
import glob
import html
import http.server
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_config  # noqa: E402
import ralph_fallback  # noqa: E402
import ralph_iterate  # noqa: E402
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
STALLED = "stalled-agent"
EXPIRED_CLAIM = "expired-claim"
ORPHANED_CLAIM = "orphaned-claim"

DEFAULT_STALL_AFTER = 4 * 3600
DURATION_RE = re.compile(r"(?:[0-9]+[dhms])+")
DURATION_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}

JOURNAL_LINES = 20
JOURNAL_WIDTH = 500
COMMAND_TIMEOUT = 30

# A unit is a Loop's by what it runs, never by its name: the Tick script
# itself, or the CLI's `--run`, which is the same Tick.
TICK_RE = re.compile(r"(?:^|/)bin/ralph\.sh$")
EXEC_RE = re.compile(r"path=(.*?) ; argv\[\]=(.*?) ; ignore_errors=")
ASSIGNMENT_RE = re.compile(r"^[A-Za-z_]\w*=")
SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
# What may stand before an agent's own path when its CLI is a script.
INTERPRETERS = SHELLS + ("node", "nodejs", "bun", "python3", "python")
HEARTBEAT_RE = re.compile(
    r"/ralph_claim\.py heartbeat-many .*?((?: [0-9]+ (?:[0-9a-f]{64}|[0-9a-f]{40}))+)$")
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
    "InvocationID", "MainPID", "ExecStart", "WorkingDirectory", "Environment")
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


def parse_duration(text):
    """`4h`, `90m`, `1h30m` in seconds, or None when it is no such duration."""
    if not DURATION_RE.fullmatch(text):
        return None
    return sum(int(number) * DURATION_UNITS[unit]
               for number, unit in re.findall(r"([0-9]+)([dhms])", text)) or None


def _span(seconds):
    """A time span for a reader, in its two largest units."""
    parts, left = [], int(seconds)
    for unit, size in DURATION_UNITS.items():
        count, left = divmod(left, size)
        if count:
            parts.append("%d%s" % (count, unit))
    return " ".join(parts[:2]) or "0s"


def _provider_of(args, env):
    """The provider whose CLI a command line runs, or None."""
    words = args.split()
    if len(words) > 1 and os.path.basename(words[0]) in INTERPRETERS:
        args, words = args.split(None, 1)[1], words[1:]
    for name, adapter in ralph_agent.PROVIDERS.items():
        # The unit may name the binary, which then need not be called `claude`.
        path = env.get(adapter.binary_env)
        if path and (args + " ").startswith(path + " "):
            return name
        if words and os.path.basename(words[0]) == adapter.default_binary:
            return name
    return None


def agent_of(service, processes):
    """The agent a running Tick launched: the process nearest the unit's main
    one that runs a provider's CLI. What that agent starts itself (its own
    sub-agents, a test suite's) lies deeper and is never the answer."""
    children = {}
    for process in processes:
        children.setdefault(process["ppid"], []).append(process)
    main = int(service.get("MainPID") or 0)
    level, seen = [p for p in processes if main and p["pid"] == main], set()
    env = environment_of(service)
    while level:
        for process in level:
            provider = _provider_of(process["args"], env)
            if provider:
                return {"provider": provider, "pid": process["pid"],
                        "running_seconds": process["elapsed"]}
        seen |= {process["pid"] for process in level}
        level = [child for process in level for child in children.get(process["pid"], [])
                 if child["pid"] not in seen]
    return None


def heartbeat_issues(args):
    """The issues whose Claims a heartbeat with this command line renews."""
    match = HEARTBEAT_RE.search(args)
    return [int(number) for number in match.group(1).split()[::2]] if match else []


def renews(heartbeat, claim, common):
    """Whether this heartbeat renews this Claim, on the origin of the clone whose
    git directory is *common*. This is how a Tick started by hand shows: no unit
    runs it, but its heartbeat never outlives it. An issue number alone names no
    Claim, since every repository has its own #7: the Slot must match too, and the
    clone, or its git directory when old tooling wrote the lease."""
    if claim["issue"] not in heartbeat["issues"] \
            or claim["holder"].rsplit(":", 1)[1] != heartbeat["slot"]:
        return False
    if claim["clone"]:
        return claim["clone"] == heartbeat["clone"]
    return bool(common) and heartbeat["common"] == common


def branch_issue(branch, pattern):
    """The issue number in a branch named by `branching.branch_pattern`, or None."""
    regex = re.escape(pattern).replace(re.escape("{issue}"), "([0-9]+)", 1) \
        .replace(re.escape("{issue}"), "[0-9]+").replace(re.escape("{slug}"), ".*")
    match = re.fullmatch(regex, branch or "")
    return int(match.group(1)) if match and match.groups() else None


def held_by(claim, host, number, slot):
    """Whether a Slot of this machine holds this Claim. A host and Slot number
    do not say which clone it is; the lease does, unless old tooling wrote it."""
    return claim["holder"] == "%s:%s" % (host, number) \
        and claim["clone"] in (None, slot.get("clone"))


def _parent(issue):
    try:
        return ralph_claim.feature_claim(issue, True)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def story_of(held, slot, issues):
    """The issue a running Slot works on, or None. A Feature Story's Slot holds
    its PRD's Claim too, so the branch decides between them, and before there is
    a branch the Story is the one that is not the other's parent."""
    named = slot.get("branch_issue")
    if named in held or not held:
        return named
    parents = {_parent(issues[number]) for number in held if issues.get(number)}
    left = [number for number in held if number not in parents]
    return left[0] if len(left) == 1 else None


def _claim_rows(claims, path, observations, now):
    """The Claims on one Loop's origin, and their (kind, reason) attention items."""
    host, slots = observations["host"], observations.get("slots") or {}
    lock_slots = observations.get("lock_slots") or ()
    clones = {slot.get("clone") for slot in list(slots.values()) + list(lock_slots)} - {None}
    # (repository, Slot number, Slot): by its unit, or by its Tick lock.
    running = [(repository_of(service), slot_of(service), slots.get(service["Id"], {}))
               for service in observations["services"] if health_of(service) == RUNNING
               or service["Id"] in (observations.get("active") or ())]
    running += [(slot["repository"], slot["slot"], slot) for slot in lock_slots
                if slot["running"] or slot.get("active")]
    common = (observations["repositories"].get(path) or {}).get("common")
    heartbeats = (observations.get("processes") or {}).get("heartbeats") or []
    rows, attention = [], []
    for claim in claims:
        row = {"issue": claim["issue"], "holder": claim["holder"], "expiry": None,
               "expired": False, "orphaned": False, "error": claim["error"]}
        rows.append(row)
        if claim["error"]:
            continue
        # Clamped to a date Python can print; a lease may hold any number.
        row["expiry"] = _iso(datetime.fromtimestamp(min(claim["expiry"], 253370764800),
                                                    timezone.utc))
        left = claim["expiry"] - now.timestamp()
        row["expired"] = left <= 0
        # A clone no Loop here runs in may be a container sharing the host name:
        # its units cannot be asked, so its Claims are not called orphaned.
        row["orphaned"] = (
            claim["holder"].rsplit(":", 1)[0] == host
            and (claim["clone"] is None or claim["clone"] in clones)
            and not any(renews(heartbeat, claim, common) for heartbeat in heartbeats)
            and not any(held_by(claim, host, number, slot)
                        for repository, number, slot in running
                        if claim["clone"] or repository == path))
        what = "Claim on #%s held by %s" % (claim["issue"], claim["holder"])
        gone = "that Slot is not running on this machine"
        if row["expired"]:
            attention.append((EXPIRED_CLAIM, "%s expired %s ago%s" % (
                what, _span(-left), "; " + gone if row["orphaned"] else "")))
        elif row["orphaned"]:
            attention.append((ORPHANED_CLAIM, "%s is orphaned: %s" % (what, gone)))
    return rows, attention


def _running_work(number, slot, service, claims, issues, observations, stall_after):
    """What a running Slot is doing, for its row, and its attention items.
    *service* is the unit that runs its Tick, None when only the lock shows one:
    an agent is found from its unit's main process, so it is then unknown."""
    held = [claim["issue"] for claim in claims or []
            if not claim["error"] and held_by(claim, observations["host"], number, slot)]
    story = story_of(held, slot, issues)
    processes = observations.get("processes") or {}
    agent = agent_of(service, processes.get("list") or []) if service else None
    agent_error = processes.get("error") if service else "no systemd unit runs this Tick"
    attention = []
    if agent:
        agent["stalled"] = agent["running_seconds"] > stall_after
        if agent["stalled"]:
            attention.append((STALLED, "agent %s (pid %d) has run for %s, longer than %s" % (
                agent["provider"], agent["pid"], _span(agent["running_seconds"]),
                _span(stall_after))))
    return {"story": story and {"number": story,
                                "title": (issues.get(story) or {}).get("title")},
            "worktree": slot.get("path"), "branch": slot.get("branch"),
            "agent": agent, "agent_error": agent_error}, attention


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
        "story": None, "worktree": None, "branch": None,
        "agent": None, "agent_error": None,
    }
    return row, attention


def _lock_row(slot):
    """A Slot no systemd unit runs. Only its Tick lock speaks for it: whether a
    Tick runs now, never how the last one ended or when the next one starts."""
    return {"slot": slot["slot"], "unit": None,
            "health": RUNNING if slot["running"] else IDLE,
            "last_start": None, "last_result": None, "timer": None, "next_fire": None,
            "journal": [], "journal_error": None,
            "story": None, "worktree": None, "branch": None,
            "agent": None, "agent_error": None}


def _slot_order(row):
    number, unit = row["slot"], row["unit"] or ""
    return (0, int(number), "", unit) if re.match(r"^[0-9]+$", number) \
        else (1, 0, number, unit)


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


def build_report(observations, now, stall_after=DEFAULT_STALL_AFTER):
    """The `ralph-status/v1` report for what was observed. Pure.

    *observations*: `host`; `monotonic`, the clock monotonic timers count on;
    `services` and `timers`, each a dict of systemd's properties with times in
    UTC; `journals`, by unit; `repositories`, by path, each with its `name`,
    its `error`, its git directory (`common`), its `claims`
    (`ralph_claim.all_claims`, None when unread), the `held_issues` its running
    Slots hold, by number, and once its backlog is read its `issues` (selection's
    read), `open_issues` and open `pulls` (gh JSON); `slots`, by unit, each
    Slot's worktree `path`, `branch`, `branch_issue` and `clone`; `processes`, a
    `list`, an `error` and the Claim `heartbeats`, each with the `issues` it
    renews and its `slot`, `clone` and `common`, None when unknown;
    `active`, the units seen running at any moment of the collection.
    Optional: `lock_slots`, Slots with or without a unit, each its `repository`,
    `slot`, whether its Tick lock is held (`running`) or was at a later moment of
    the collection (`active`), and what `slots` says of a unit's; `paths`,
    repositories to report even with no Slot; `systemd_error`, why systemd gave
    no units.
    An agent that has run longer than *stall_after* seconds is stalled.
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

        # The Slots whose Tick lock is held, by number.
        ticking = {slot["slot"]: slot for slot in locks.get(path, []) if slot["running"]}
        rows = [_slot_row(service, timers.get(service["Id"], []),
                          observations["journals"].get(service["Id"]),
                          now, observations["monotonic"], slot_of(service) in ticking)
                for service in grouped[path]]
        claims, held_issues = read.get("claims"), read.get("held_issues") or {}
        # Each row's Slot, and its unit when that is what runs the Tick. A Tick
        # the unit did not start may have directories of its own.
        working = []
        for service, (row, items) in zip(grouped[path], rows):
            own = (observations.get("slots") or {}).get(service["Id"], {})
            working.append((row, items, own, service) if health_of(service) == RUNNING
                           else (row, items, ticking.get(row["slot"], own), None))
        # A Slot with a unit is that unit's row, never a second one.
        named = {row["slot"] for row, _ in rows}
        for slot in locks.get(path, []):
            if slot["slot"] not in named:
                rows.append((_lock_row(slot), []))
                working.append(rows[-1] + (slot, None))
        for row, items, slot, service in working:
            if row["health"] == RUNNING:
                work, more = _running_work(row["slot"], slot, service, claims, held_issues,
                                           observations, stall_after)
                row.update(work)
                items += more
        rows.sort(key=lambda item: _slot_order(item[0]))
        for row, items in rows:
            for kind, reason in items:
                flag(kind, reason, row)
        claim_rows, items = _claim_rows(claims or [], path, observations, now)
        for kind, reason in items:
            flag(kind, reason)
        if error:
            flag(UNREADABLE, "cannot read the repository: %s" % error)
        backlog = None
        if read.get("issues") is not None:
            backlog, items = _backlog(read["issues"], read["open_issues"], read["pulls"])
            for kind, reason in items:
                flag(kind, reason)
        loops.append({"repository": path, "name": read.get("name"), "error": error,
                      "slots": [row for row, _ in rows],
                      "claims": None if claims is None else claim_rows,
                      "backlog": backlog})
    return {"version": VERSION, "generated_at": _iso(now), "stall_after": stall_after,
            "host": observations["host"],
            "systemd_error": observations.get("systemd_error"),
            "loops": loops, "attention": attention}


# --- what both views say, in the same words --------------------------------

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


def _place(item):
    """Where an attention item is."""
    where = item["loop"] or "(no repository)"
    if item["unit"]:
        where += " slot %s (%s)" % (item["slot"], item["unit"])
    return where


SLOT_COLUMNS = ("SLOT", "UNIT", "HEALTH", "LAST START", "RESULT", "NEXT FIRE")


def _slot_cells(row):
    return (row["slot"], row["unit"] or "-", row["health"], _local(row["last_start"]),
            _result(row), _local(row["next_fire"]))


def _slot_name(word, row):
    """A Slot by number, and by unit when one runs it."""
    return "%s %s" % (word, row["slot"]) + (" (%s)" % row["unit"] if row["unit"] else "")


def _story_name(story):
    return "#%s %s" % (story["number"], story["title"] or "(title unknown)") \
        if story else "no known Story"


def _work_facts(row):
    """What a running Slot works with, by name."""
    agent = row["agent"]
    if agent:
        doing = "%s, pid %d, running %s%s" % (
            agent["provider"], agent["pid"], _span(agent["running_seconds"]),
            " (stalled)" if agent["stalled"] else "")
    else:
        doing = "unknown: %s" % row["agent_error"] if row["agent_error"] else "none running"
    return [("worktree", row["worktree"] or "unknown"),
            ("branch", row["branch"] or "none checked out"), ("agent", doing)]


CLAIM_COLUMNS = ("ISSUE", "HOLDER", "EXPIRES", "")


def _claim_cells(claim):
    notes = [word for word in ("expired", "orphaned") if claim[word]]
    if claim["error"]:
        notes = ["unreadable: %s" % claim["error"]]
    return ("#%s" % claim["issue"], claim["holder"] or "?",
            _local(claim["expiry"]), ", ".join(notes))


def _decision(backlog):
    """What the next Tick would do."""
    tick = backlog["next_tick"]
    decision = tick["action"]
    if tick["story"] is not None:
        decision += " #%d %s" % (tick["story"], tick["title"])
    elif tick["reason"]:
        decision += " (%s)" % tick["reason"]
    return decision


def _counts(backlog):
    return ", ".join("%d %s" % (count, state) for state, count in backlog["counts"].items())


def _backlog_groups(backlog, pull_request):
    """The (title, lines) of each kind of issue there is any of. *pull_request*
    is how the view writes one."""
    def name(entry):
        return "#%d %s" % (entry["number"], entry["title"])

    groups = (
        ("in review", ["%s: %s" % (name(entry), ", ".join(
            pull_request % pr for pr in entry["pull_requests"]) or "no open pull request")
            for entry in backlog["in_review"]]),
        ("halted by", [name(entry) for entry in backlog["halted_by"]]),
        ("needs-human", ["%s (%s)" % (name(entry), entry["state"] or "no state")
                         for entry in backlog["needs_human"]]),
        ("blockers", [name(entry) for entry in backlog["blockers"]]))
    return [(title, lines) for title, lines in groups if lines]


NOTHING = "Nothing needs attention."
NO_LOOPS = "No systemd user service or crontab entry of yours runs a Ralph Loop tick."
NO_SYSTEMD = "Without systemd units and timers: %s"
NO_SLOTS = "no Slot yet: no Tick has run here"


# --- the text view: reads the report and nothing else ----------------------

def _backlog_lines(backlog):
    out = ["  next tick: " + _decision(backlog), "  stories: " + _counts(backlog)]
    for title, lines in _backlog_groups(backlog, "%(url)s"):
        out.append("  %s:" % title)
        out += ["    " + line for line in lines]
    return out


def _table(rows, indent="  "):
    widths = [max(len(line[i]) for line in rows) for i in range(len(rows[0]))]
    return [indent + "  ".join(cell.ljust(width) for cell, width
                               in zip(line, widths)).rstrip() for line in rows]


def _work_lines(row):
    """What a running Slot is doing."""
    out = ["  %s is working on %s" % (_slot_name("slot", row), _story_name(row["story"]))]
    return out + ["    %-9s %s" % (name + ":", value) for name, value in _work_facts(row)]


def _claim_lines(claims):
    if not claims:
        return ["  Claims on origin: " + ("unknown" if claims is None else "none")]
    return ["  Claims on origin:"] + _table(
        [CLAIM_COLUMNS] + [_claim_cells(claim) for claim in claims], "    ")


def render_text(report):
    out = ["Ralph Loops on %s, %s" % (report["host"], _local(report["generated_at"])), ""]
    if report["attention"]:
        out.append("Needs attention")
        out += ["  ! %s: %s" % (_place(item), item["reason"]) for item in report["attention"]]
    else:
        out.append(NOTHING)
    if report["systemd_error"]:
        out.append(NO_SYSTEMD % report["systemd_error"])
    if not report["loops"]:
        out += ["", NO_LOOPS]
    for loop in report["loops"]:
        title = loop["repository"] or "(no repository)"
        if loop["name"]:
            title += "  (%s)" % loop["name"]
        out += ["", title]
        if loop["error"]:
            out.append("  error: %s" % loop["error"])
        if loop["slots"]:
            out += _table([SLOT_COLUMNS] + [_slot_cells(row) for row in loop["slots"]])
        elif not loop["error"]:
            out.append("  " + NO_SLOTS)
        for row in loop["slots"]:
            if row["health"] == RUNNING:
                out += _work_lines(row)
            if row["journal"]:
                out.append("  journal of %s, last invocation:" % row["unit"])
                out += ["    | " + line for line in row["journal"]]
            if row["journal_error"]:
                out.append("  cannot read the journal of %s: %s"
                           % (row["unit"], row["journal_error"]))
        out += _claim_lines(loop["claims"])
        if loop["backlog"]:
            out += _backlog_lines(loop["backlog"])
    return "\n".join(_clean(line) for line in out) + "\n"


# --- the HTML view: reads the report and nothing else ----------------------

# The page is one file that loads nothing. The policy holds the browser to that,
# should markup ever get past `_escape`.
PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">%(refresh)s
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%(title)s</title>
<style>
:root { color-scheme: light dark; --page: #f6f7f9; --card: #fff; --text: #1c2128;
  --quiet: #57606a; --line: #d5dae0; --bad: #b42318; --good: #1a7f37; --busy: #0759b5; }
@media (prefers-color-scheme: dark) { :root { --page: #14171c; --card: #1d2127;
  --text: #e3e7ec; --quiet: #9ca6b1; --line: #363d47; --bad: #ff8f85; --good: #6fd388;
  --busy: #82b8ff; } }
body { margin: 0 auto; max-width: 70rem; padding: 1.5rem 1rem; background: var(--page);
  color: var(--text); font: 15px/1.5 system-ui, sans-serif; overflow-wrap: anywhere; }
h1 { font-size: 1.4rem; margin: 0; }
h2 { font-size: 1.1rem; margin: 0 0 .5rem; }
h3 { font-size: .95rem; margin: 1.25rem 0 .25rem; }
h4 { font-size: .9rem; font-weight: 600; margin: .75rem 0 0; }
p { margin: .25rem 0; }
ul { margin: .25rem 0; padding-left: 1.25rem; }
section { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  margin-top: 1rem; padding: 1rem; }
section.attention { border-left: 4px solid var(--bad); }
.table { overflow-x: auto; }
table { border-collapse: collapse; width: 100%%; }
th, td { border-bottom: 1px solid var(--line); padding: .3rem 1rem .3rem 0; text-align: left;
  vertical-align: top; overflow-wrap: normal; }
th { color: var(--quiet); font-size: .75rem; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .1rem 1rem; margin: .25rem 0; }
dt, .quiet { color: var(--quiet); }
dd { margin: 0; }
.failed, .error { color: var(--bad); font-weight: 600; }
.running { color: var(--busy); font-weight: 600; }
.idle { color: var(--good); }
details { margin-top: .75rem; }
summary { cursor: pointer; }
pre { background: var(--page); border: 1px solid var(--line); border-radius: 6px;
  margin: .5rem 0 0; overflow-x: auto; padding: .75rem; font-size: .8rem; }
</style>
</head>
<body>
%(body)s
</body>
</html>
"""


def _escape(text):
    return html.escape(_clean(text), quote=True)


def _element(tag, content, css=None):
    """One element. *content* is text, which is escaped, or a list of elements
    already made here: nothing else puts text on the page."""
    inner = "".join(content) if isinstance(content, list) else _escape(content)
    return "<%s%s>%s</%s>" % (tag, ' class="%s"' % _escape(css) if css else "", inner, tag)


def _html_table(columns, rows):
    """*rows* holds the cells of each line, and the CSS class of any of them."""
    lines = [_element("tr", [_element("th", name) for name in columns])]
    lines += [_element("tr", [_element("td", cell, classes.get(index))
                              for index, cell in enumerate(cells)]) for cells, classes in rows]
    return _element("div", [_element("table", lines)], "table")


def _html_list(lines):
    return _element("ul", [_element("li", line) for line in lines])


def _html_slot(row):
    """What a Slot has to show besides its line in the table."""
    out, name = [], _slot_name("Slot", row)
    if row["health"] == RUNNING:
        out.append(_element("h3", "%s is working on %s" % (name, _story_name(row["story"]))))
        out.append(_element("dl", [_element("dt", fact) + _element("dd", value)
                                   for fact, value in _work_facts(row)]))
    if row["journal"]:
        out.append(_element("details", [
            _element("summary", "Journal of %s, last invocation" % row["unit"]),
            _element("pre", ["\n".join(_escape(line) for line in row["journal"])])]))
    if row["journal_error"]:
        out.append(_element("p", "cannot read the journal of %s: %s"
                            % (row["unit"], row["journal_error"]), "error"))
    return out


def _html_loop(loop):
    title = [_escape(loop["repository"] or "(no repository)")]
    if loop["name"]:
        title += [" ", _element("span", loop["name"], "quiet")]
    out = [_element("h2", title)]
    if loop["error"]:
        out.append(_element("p", "error: %s" % loop["error"], "error"))
    if loop["slots"]:
        out.append(_html_table(SLOT_COLUMNS, [(_slot_cells(row), {2: row["health"]})
                                              for row in loop["slots"]]))
    elif not loop["error"]:
        out.append(_element("p", NO_SLOTS, "quiet"))
    for row in loop["slots"]:
        out += _html_slot(row)
    out.append(_element("h3", "Claims on origin"))
    if loop["claims"]:
        out.append(_html_table(CLAIM_COLUMNS, [(_claim_cells(claim), {3: "error"})
                                               for claim in loop["claims"]]))
    else:
        out.append(_element("p", "unknown" if loop["claims"] is None else "none", "quiet"))
    out.append(_element("h3", "Backlog"))
    backlog = loop["backlog"]
    if backlog is None:
        return _element("section", out + [_element("p", "unknown", "quiet")])
    out.append(_element("dl", [
        _element("dt", "next tick"), _element("dd", _decision(backlog)),
        _element("dt", "stories"), _element("dd", _counts(backlog))]))
    # By number: the page names no address outside this machine.
    for name, lines in _backlog_groups(backlog, "PR #%(number)d"):
        out += [_element("h4", name), _html_list(lines)]
    if backlog["fallback_issue"]:
        out += [_element("h4", "fallback issue"),
                _html_list(["#%(number)d %(title)s" % backlog["fallback_issue"]])]
    return _element("section", out)


def _page(title, body, refresh):
    """*refresh*: the seconds after which a browser asks for the page again, or None."""
    return PAGE % {"title": _escape(title), "body": "\n".join(body), "refresh":
                   '\n<meta http-equiv="refresh" content="%d">' % refresh if refresh else ""}


def render_html_error(error, refresh=None):
    """The page when there is no report to show: *error* is why, and since when."""
    title = "Ralph Loops"
    return _page(title, [
        _element("h1", title), _element("p", _local(error["generated_at"]), "quiet"),
        _element("section", [_element("h2", "No report"),
                             _element("p", error["error"], "error")], "attention")], refresh)


def render_html(report, refresh=None):
    title = "Ralph Loops on %s" % report["host"]
    out = [_element("h1", title), _element("p", _local(report["generated_at"]), "quiet")]
    if report["attention"]:
        out.append(_element("section", [
            _element("h2", "Needs attention"),
            _html_list("%s: %s" % (_place(item), item["reason"])
                       for item in report["attention"])], "attention"))
    else:
        out.append(_element("section", [_element("p", NOTHING)]))
    if report["systemd_error"]:
        out.append(_element("p", NO_SYSTEMD % report["systemd_error"], "quiet"))
    if not report["loops"]:
        out.append(_element("section", [_element("p", NO_LOOPS)]))
    out += [_html_loop(loop) for loop in report["loops"]]
    return _page(title, out, refresh)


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


def _read_processes():
    """Every process on this machine: its id, parent, seconds running, command."""
    out, error = _run(["ps", "-ww", "-eo", "pid=,ppid=,etimes=,args="])
    found = []
    for line in (out or "").splitlines():
        words = line.split(None, 3)
        if len(words) == 4 and all(re.fullmatch("[0-9]+", word) for word in words[:3]):
            found.append(dict(zip(("pid", "ppid", "elapsed"), map(int, words)),
                              args=words[3]))
    # Identified at once: a heartbeat ends with its unit of work.
    return {"list": found, "error": error, "heartbeats": _read_heartbeats(found)}


def _read_heartbeats(processes):
    """The Claim heartbeats among *processes*: the issues each renews, and for
    which Slot of which clone. Its command line does not say the latter; its
    working directory (the Slot) and environment do. One that ended meanwhile, or
    belongs to another user, stays unidentified."""
    found = []
    for process in processes:
        issues = heartbeat_issues(process["args"])
        if not issues:
            continue
        beat = {"issues": issues, "slot": None, "clone": None, "common": None}
        found.append(beat)
        try:
            cwd = os.readlink("/proc/%d/cwd" % process["pid"])
            with open("/proc/%d/environ" % process["pid"], "rb") as fh:
                env = dict(item.split("=", 1) for item in
                           os.fsdecode(fh.read()).split("\0") if "=" in item)
        except OSError:
            continue
        beat["slot"] = ralph_slot.slot_number(env)
        beat["common"], _ = _common_dir(cwd)
        lock_dir = env.get(ralph_slot.LOCK_DIR_ENV) or beat["common"]
        beat["clone"] = lock_dir and ralph_slot.read_clone_id(os.path.join(cwd, lock_dir))
    return found


def _common_dir(path):
    """(the git directory shared by a clone's worktrees, None), or (None, why)."""
    out, error = _run(["git", "rev-parse", "--git-common-dir"], cwd=path)
    return (None, error) if error else (
        os.path.realpath(os.path.join(path, out.rstrip("\n"))), None)


def _quiet_fetch():
    """Environment that keeps a git fetch to the objects it was asked for: no
    maintenance, no commit graph, no submodules, no pruning. Added after what
    the caller already configures this way."""
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    env = {}
    for key in ("maintenance.auto", "gc.auto", "fetch.writeCommitGraph",
                "fetch.recurseSubmodules", "fetch.prune"):
        env["GIT_CONFIG_KEY_%d" % count] = key
        env["GIT_CONFIG_VALUE_%d" % count] = "0" if key == "gc.auto" else "false"
        count += 1
    return dict(env, GIT_CONFIG_COUNT=str(count))


def _read_claims(path):
    """(every Claim on origin, None), or (None, why they cannot be read). Run as
    a command so that `_run`'s clean environment and time limit hold for it."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ralph_claim.py")
    out, error = _run([sys.executable, script, "leases"], cwd=path, **_quiet_fetch())
    return (None, error) if error else (json.loads(out), None)


def _read_backlog(path):
    """(the issue and pull request listings, None), or ({}, why): a backlog read
    in part is no backlog."""
    listings = {}
    for key, command in (("issues", ralph_select.SCAN), ("open_issues", OPEN_ISSUES),
                         ("pulls", PULL_REQUESTS)):
        out, error = _run(command, cwd=path)
        if error:
            return {}, error
        try:
            listings[key] = json.loads(out or "[]")
        except ValueError:
            return {}, "%s gave no JSON" % " ".join(command[:3])
    return listings, None


def _read_repository(path, error=None):
    """What git and GitHub say of the repository: its name, git directory,
    worktrees, Claims and backlog, and why any of it is out of reach. With an
    *error* already known, nothing is asked."""
    found = {"name": None, "claims": None, "common": None, "worktrees": [], "error": None}
    if error:
        return dict(found, error=error)
    if not os.path.isdir(path):
        return dict(found, error="%s does not exist" % path)
    found["common"], error = _common_dir(path)
    if error:
        return dict(found, error=error)
    out, error = _run(["git", "worktree", "list", "--porcelain"], cwd=path)
    for line in (out or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            found["worktrees"].append({"path": value, "branch": None})
        elif key == "branch":
            found["worktrees"][-1]["branch"] = value.replace("refs/heads/", "", 1)
    errors = [error]
    out, error = _run(["gh", "repo", "view", "--json", "nameWithOwner"], cwd=path)
    errors.append(error)
    if not error:
        try:
            found["name"] = json.loads(out)["nameWithOwner"]
        except (ValueError, KeyError, TypeError):
            errors.append("gh gave no repository name")
    if found["name"]:
        listings, error = _read_backlog(path)
        found.update(listings)
        errors.append(error)
    found["claims"], error = _read_claims(path)
    errors.append(error)
    return dict(found, error="; ".join(filter(None, errors)) or None)


def _read_slot(main, number, env, repository):
    """The clone of Slot *number* of the repository at *main* and, once
    provisioned, its worktree and branch. *env*: what its Tick runs with."""
    worktrees = repository["worktrees"]
    lock_dir = env.get(ralph_slot.LOCK_DIR_ENV) or repository["common"]
    slot = {"path": None, "branch": None, "branch_issue": None,
            "clone": lock_dir and ralph_slot.read_clone_id(lock_dir)}
    if not worktrees:
        return slot
    path = os.path.join(main, env.get(ralph_slot.SLOT_DIR_ENV)
                        or ralph_slot.slot_dir(worktrees[0]["path"], number))
    for tree in worktrees[1:]:
        if os.path.realpath(tree["path"]) == os.path.realpath(path):
            slot.update(tree)
            slot["branch_issue"] = branch_issue(tree["branch"], _branch_pattern(tree["path"]))
    return slot


def _branch_pattern(worktree):
    try:
        config = ralph_config.load_and_validate(os.path.join(worktree, ".ralph.yml"))
        if config.ok:
            return config.config["branching"]["branch_pattern"]
    except (OSError, ValueError):
        pass
    return ralph_iterate.DEFAULT_BRANCH_PATTERN


def _read_issue(wanted):
    path, number = wanted
    out, _ = _run(["gh", "issue", "view", str(number), "--json",
                   "number,title,labels,body,state"], cwd=path)
    try:
        issue = json.loads(out or "")
    except ValueError:
        return None
    return issue if isinstance(issue, dict) else None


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
    except (OSError, TypeError):  # no such file, or no lock is known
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
            slots += [{"repository": repository, "slot": number, "running": running,
                       "lock": ralph_slot.lock_file(place["common"], number), "env": {}}
                      for number, running in found.items()]
    return errors, slots


def _scheduled(launches, held):
    """The Slots that units or crontab entries, each a (directory, environment),
    run their Ticks in."""
    found = []
    for cwd, env in launches:
        place = _locate(cwd)
        number = env.get(ralph_slot.SLOT_ENV) or ralph_slot.DEFAULT_SLOT
        own = {key: os.path.join(cwd, env[key]) for key
               in (ralph_slot.LOCK_DIR_ENV, ralph_slot.SLOT_DIR_ENV) if env.get(key)}
        lock_dir = own.get(ralph_slot.LOCK_DIR_ENV) or place.get("common")
        lock = lock_dir and ralph_slot.lock_file(lock_dir, number)
        found.append({"repository": place["repository"], "slot": number,
                      "running": _is_held(lock, held), "lock": lock, "env": own})
    return found


def _one_each(slots):
    """One per repository and Slot: the source that saw its lock held, else the
    one that sets directories of its own. Only the entry that sets RALPH_LOCK_DIR
    knows where that lock is."""
    found = {}
    for slot in slots:
        key = slot["repository"], slot["slot"]
        if key not in found or (slot["running"], len(slot["env"])) \
                > (found[key]["running"], len(found[key]["env"])):
            found[key] = slot
    return list(found.values())


def collect(given=()):
    """What this machine says about its Loops, for `build_report`: every one it
    can discover, or exactly the *given* repositories."""
    _locate.cache_clear()  # a served page collects many times in one process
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
    running = [unit for unit in ticks if health_of(unit) == RUNNING]
    host = socket.gethostname()
    paths = sorted(({repository_of(unit) for unit in ticks} - {None})
                   | {slot["repository"] for slot in lock_slots} | set(errors))
    with ThreadPoolExecutor(max_workers=8) as pool:
        journals = pool.map(_read_journal, failed)
        processes = pool.submit(_read_processes)
        repositories = dict(zip(paths, pool.map(
            lambda path: _read_repository(path, errors.get(path)), paths)))
        slots = {unit["Id"]: _read_slot(repository_of(unit), slot_of(unit),
                                        environment_of(unit), repositories[repository_of(unit)])
                 for unit in ticks if repository_of(unit)}
        for slot in lock_slots:
            slot.update(_read_slot(slot["repository"], slot["slot"], slot.pop("env"),
                                   repositories[slot["repository"]]))
        wanted = set()
        for path, number, slot in [
                (repository_of(unit), slot_of(unit), slots[unit["Id"]])
                for unit in running if repository_of(unit)] + [
                (slot["repository"], slot["slot"], slot)
                for slot in lock_slots if slot["running"]]:
            wanted |= {(path, claim["issue"]) for claim in repositories[path]["claims"] or []
                       if held_by(claim, host, number, slot)}
            wanted |= {(path, slot["branch_issue"])} if slot["branch_issue"] else set()
        wanted = sorted(wanted)
        for (path, number), issue in zip(wanted, pool.map(_read_issue, wanted)):
            repositories[path].setdefault("held_issues", {})[number] = issue
        # A Tick may have started, and claimed, since systemd and the locks were
        # first read. Its Claim is not an orphan.
        again = _show({unit["Id"] for unit in ticks}, SERVICE_PROPERTIES)
        held = _held_locks()
        for slot in lock_slots:
            slot["active"] = _is_held(slot.pop("lock"), held)
        return {
            "host": host, "monotonic": time.monotonic(),
            "services": ticks, "timers": timers,
            "journals": dict(zip([unit["Id"] for unit in failed], journals)),
            "repositories": repositories, "slots": slots,
            "processes": processes.result(),
            "active": sorted({unit["Id"] for unit in running + again
                              if health_of(unit) == RUNNING}),
            "paths": list(errors), "lock_slots": lock_slots,
            "systemd_error": systemd_error,
        }


def current_report(paths, stall_after):
    return build_report(collect(paths), datetime.now(timezone.utc), stall_after)


# --- the live page: the report over HTTP, on this machine only --------------

ADDRESS = "127.0.0.1"
# A collection asks GitHub and every origin, on the rate limit the Loops share.
CACHE_SECONDS = 30
REFRESH_SECONDS = 60
CONNECTION_TIMEOUT = 30


class Overview:
    """The current report, collected when asked for and kept for CACHE_SECONDS."""

    def __init__(self, paths, stall_after):
        self._ask = functools.partial(current_report, paths, stall_after)
        self._lock = threading.Lock()  # requests that come together collect once
        self._kept, self._until = None, None

    def read(self):
        """(report, None), or (None, {"generated_at", "error"}): an error is kept as
        long as a report, or a broken source would be asked by every request."""
        with self._lock:
            if self._until is None or time.monotonic() >= self._until:
                self._kept = self._collect()
                self._until = time.monotonic() + CACHE_SECONDS
            return self._kept

    def _collect(self):
        try:
            return self._ask(), None
        except Unavailable as exc:
            why = str(exc)
        except Exception as exc:  # a defect must not leave the page blank or stale
            traceback.print_exc()
            why = "%s: %s" % (type(exc).__name__, exc)
        return None, {"generated_at": _iso(datetime.now(timezone.utc)), "error": why}


class StatusHandler(http.server.BaseHTTPRequestHandler):
    timeout = CONNECTION_TIMEOUT

    def do_GET(self):
        # A web page whose host name was pointed at this address would otherwise be
        # allowed to read the answer. The port may differ: a tunnel's end does.
        host = re.sub(r":[0-9]+$", "", self.headers.get("Host") or "").lower()
        path = self.path.partition("?")[0]
        if host not in (ADDRESS, "localhost"):
            self._answer(403, "text/plain", "This page is served as %s only.\n" % ADDRESS)
        elif path == "/":
            report, error = self.server.overview.read()
            self._answer(200, "text/html", render_html(report, REFRESH_SECONDS) if report
                         else render_html_error(error, REFRESH_SECONDS))
        elif path == "/status.json":
            # Never an error in the place of a report: 200 is always the document.
            report, error = self.server.overview.read()
            self._answer(200 if report else 503, "application/json",
                         json.dumps(report or error, indent=2) + "\n")
        else:
            self._answer(404, "text/plain", "Not found: only / and /status.json are here.\n")

    def _answer(self, status, kind, text):
        body = text.encode("utf-8", errors="replace")
        try:
            self.send_response(status)
            self.send_header("Content-Type",
                             kind + ("; charset=utf-8" if kind.startswith("text/") else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # the reader left
            self.close_connection = True

    def log_message(self, *args):
        """A page that refreshes itself would fill the terminal."""


class StatusServer(http.server.ThreadingHTTPServer):
    """One thread per connection: a browser holds spare ones open, saying nothing."""

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):  # else the reader left
            super().handle_error(request, client_address)


def serve(port, paths, stall_after):
    """Serve the report until Ctrl-C."""
    try:
        server = StatusServer((ADDRESS, port), StatusHandler)
    except OSError as exc:
        sys.stderr.write("ralph --status: cannot serve on %s:%d: %s\n"
                         % (ADDRESS, port, exc.strerror or exc))
        return 2
    server.overview = Overview(paths, stall_after)
    # A shell starts a background command with Ctrl-C ignored.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        print("Serving on http://%s:%d/ (Ctrl-C stops it)" % (ADDRESS, server.server_port),
              flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    # At once: a normal exit waits for a collection under way. It only reads.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


USAGE = ("usage: ralph --status [--json | --html FILE | --serve PORT] "
         "[--stall-after DURATION] [PATH...]\n")


def _options(argv):
    """(as JSON, HTML file, port to serve, stall threshold in seconds, paths), or
    None on bad usage."""
    argv, as_json, page, port = list(argv), False, None, None
    stall_after, paths = DEFAULT_STALL_AFTER, []
    while argv:
        word = argv.pop(0)
        option, equals, value = word.partition("=")
        if option == "--json" and not equals:
            as_json = True
        elif option == "--html" and (equals or argv):
            page = value if equals else argv.pop(0)
            if not page or page.startswith("-"):  # an option, not its file
                return None
        elif option == "--serve" and (equals or argv):
            value = value if equals else argv.pop(0)
            if not re.fullmatch("[0-9]{1,5}", value) or int(value) > 65535:
                sys.stderr.write("--serve: expected a port, 0 (any free one) to 65535\n")
                return None
            port = int(value)
        elif option == "--stall-after" and (equals or argv):
            stall_after = parse_duration(value if equals else argv.pop(0))
            if stall_after is None:
                sys.stderr.write("--stall-after: expected a duration such as 4h, 90m or 1h30m\n")
                return None
        # An empty path is an unset variable, not the current directory.
        elif not word or word.startswith("-"):
            return None
        else:
            paths.append(word)
    if [as_json, page is not None, port is not None].count(True) > 1:
        return None
    return as_json, page, port, stall_after, paths


def main(argv):
    options = _options(argv)
    if options is None:
        sys.stderr.write(USAGE)
        return 2
    as_json, page, port, stall_after, paths = options
    if port is not None:
        return serve(port, paths, stall_after)
    try:
        report = current_report(paths, stall_after)
    except Unavailable as exc:
        sys.stderr.write("ralph --status: %s\n" % exc)
        return 2
    if as_json:
        print(json.dumps(report, indent=2))
    elif page:
        try:
            # JSON may hold half a surrogate pair, which no encoding can write.
            with open(page, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(render_html(report))
        except OSError as exc:
            sys.stderr.write("ralph --status: cannot write %s: %s\n"
                             % (page, exc.strerror or exc))
            return 2
    else:
        sys.stdout.write(render_text(report))
    return EXIT_ATTENTION if report["attention"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
