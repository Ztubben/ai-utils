"""Failure handling + circuit breaker + needs-human for the Ralph Loop (US-009, ADR-0004).

An **Attempt** is an iteration that ends without the story reaching green (gating
red, or Ralph stuck). After `limits.max_attempts` (default 3) failed Attempts a
story moves to `state:blocked` with one terse comment, and Ralph continues with
other non-blocked eligible work. A context-full checkpoint (Handoff) is NOT an
Attempt -- so attempt counting is built on `ralph_handoff.non_handoff_comments`,
excluding checkpoints, and every real Attempt is recorded as an issue comment
carrying a distinct `ATTEMPT_MARKER`.

When a second story also blocks, `limits.circuit_breaker` (default 2) trips: the
loop halts, the `needs-human` label is applied to the most recently blocked story
and the configured GitHub handle is tagged in a comment. `ralph_select` treats
`needs-human` on a `state:blocked` story as a HALT, so applying the label there is
exactly what stops the loop.

Waiting on a human is not failing (#114). An iteration that can only go on once a
human acts -- a decision, an acceptance criterion restated, a bench run -- ends
with the needs-human signal, and `park_plan` applies `needs-human` to that Story
alone, leaving its state label as it was. It spends no Attempt, is never
`state:blocked`, and so never counts toward the circuit breaker; selection skips
it and goes on with other work until a human removes the label.

The deterministic seams mirror the completion stages (AFK/HIL/Handoff): pure
command *plans* (`attempt_plan` / `circuit_breaker_plan`) return the ordered gh
commands (argv lists) without running anything, so the counting and thresholds are
unit-testable; `run_plan` executes a plan fail-fast and the CLI wrapper
(`ralph --record-attempt` / `ralph --check-breaker`) prints and sets exit codes.
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_handoff  # noqa: E402
import ralph_iterate  # noqa: E402
import ralph_select  # noqa: E402
import ralph_story  # noqa: E402

NEEDS_HUMAN_LABEL = "needs-human"
BLOCKED_STATE = "blocked"
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_CIRCUIT_BREAKER = 2

# Distinct marker every failed-Attempt comment carries. Because it differs from the
# Handoff marker, a context-full checkpoint is never mistaken for an Attempt; the
# counter also filters checkpoints out explicitly via non_handoff_comments.
ATTEMPT_MARKER = "<!-- ralph:attempt -->"
NEEDS_HUMAN_MARKER = "<!-- ralph:needs-human -->"
# Marks the one comment that parks a Story on a human (#114) -- distinct from
# the breaker's NEEDS_HUMAN_MARKER, which halts the whole loop.
PARKED_MARKER = "<!-- ralph:parked -->"
# Marks a Handoff that changed nothing on the Story branch (#111).
IDLE_HANDOFF_MARKER = "<!-- ralph:idle-handoff -->"
# Every comment Ralph writes starts with one of these; any other is a human's.
RALPH_COMMENT_PREFIX = "<!-- ralph"


class Plan:
    def __init__(self, ok, errors, commands, **extra):
        self.ok = ok
        self.errors = errors
        self.commands = commands
        self.blocked = extra.get("blocked", False)
        self.attempt_no = extra.get("attempt_no")
        self.max_attempts = extra.get("max_attempts")
        self.tripped = extra.get("tripped", False)
        self.target = extra.get("target")


def is_attempt_comment(comment):
    """True if a comment (gh --json shape dict, or a plain string) records an Attempt."""
    return ATTEMPT_MARKER in ralph_handoff._comment_body(comment)


def count_attempts(comments):
    """Number of failed Attempts recorded on a story.

    Built on `ralph_handoff.non_handoff_comments` so a context-full checkpoint is
    excluded first (ADR-0004: a checkpoint is not an Attempt); of what remains, the
    ones carrying `ATTEMPT_MARKER` are the Attempts.
    """
    considered = ralph_handoff.non_handoff_comments(comments or [])
    return sum(1 for c in considered if is_attempt_comment(c))


def _block_command(story):
    """The label edit that moves *story* to state:blocked."""
    current = ralph_story.validate_story(story).fields.get("state")
    edit = ["gh", "issue", "edit", str(story["number"]),
            "--add-label", "state:" + BLOCKED_STATE]
    if current and current != BLOCKED_STATE:
        edit += ["--remove-label", "state:" + current]
    return edit


def attempt_plan(story, reason, max_attempts=DEFAULT_MAX_ATTEMPTS):
    """Build the plan to record a failed Attempt, blocking the story at the limit.

    Pure: computes commands, runs nothing. Always posts one terse comment (carrying
    `ATTEMPT_MARKER` + the reason). When this Attempt reaches `max_attempts`, it also
    moves the story to `state:blocked` (adding state:blocked, removing its current
    state label). `plan.attempt_no`/`plan.blocked` report the count and whether the
    story was blocked. Never references `main`.
    """
    number = story["number"]
    attempt_no = count_attempts(story.get("comments", [])) + 1
    will_block = attempt_no >= max_attempts
    reason_txt = (reason or "").strip() or "no reason given"

    if will_block:
        body = "%s\n\nAttempt %d/%d failed -- moving to state:blocked: %s" % (
            ATTEMPT_MARKER, attempt_no, max_attempts, reason_txt)
    else:
        body = "%s\n\nAttempt %d/%d failed: %s" % (
            ATTEMPT_MARKER, attempt_no, max_attempts, reason_txt)

    commands = [["gh", "issue", "comment", str(number), "--body", body]]

    if will_block:
        commands.append(_block_command(story))

    return Plan(True, [], commands, blocked=will_block, attempt_no=attempt_no,
                max_attempts=max_attempts)


def _live_story(number, cwd):
    """Story *number* as GitHub has it now, or None when it cannot be read."""
    proc = subprocess.run(["gh", "issue", "view", str(number), "--json",
                           "number,title,labels,body,state,comments"],
                          cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True)
    if proc.returncode:
        return None
    try:
        story = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(story, dict):
        return None
    story.setdefault("number", number)
    return story


def record_attempt(number, reason, max_attempts, cwd=None):
    """Record one failed Attempt on story *number*, live; ``(ok, blocked)``.

    Reads the story fresh (its Attempt count lives in its comments) and runs
    `attempt_plan`. Used from inside a review window, where a model that keeps
    producing nothing usable must spend Attempts, not polls (#95).
    """
    story = _live_story(number, cwd)
    if story is None:
        return False, False
    plan = attempt_plan(story, reason, max_attempts=max_attempts)
    return run_plan(plan.commands, cwd=cwd).ok, plan.blocked


def block_if_spent(number, max_attempts, cwd=None):
    """Block story *number* if its recorded Attempts are used up; ``(ok, blocked)``.

    `attempt_plan` comments first and edits the label second, so the last
    Attempt can be on the Story without the block it announced (#228). This
    finishes that edit. It records nothing, because the Attempt already is.
    """
    story = _live_story(number, cwd)
    if story is None:
        return False, False
    if count_attempts(story.get("comments")) < max_attempts:
        return True, False
    return run_plan([_block_command(story)], cwd=cwd).ok, True


def reset_on_block_plan(story, reason, prd=None,
                        branch_pattern=ralph_iterate.DEFAULT_BRANCH_PATTERN):
    """Build the plan to demote a blocked Feature story, saying where its work is.

    Pure: computes commands, runs nothing.

    Every story now works on its own branch (PRD #69), so a blocked story's
    work is quarantined from its siblings by construction: the Feature branch
    never saw it, there is nothing to rewind, and the rescue branch that used
    to carry the failed attempt has no job the story branch does not already
    do. What is left is the part a branch cannot do -- pushing the work so a
    human can reach it, saying what failed, and moving the story to
    state:blocked.

    An Orphan Story keeps today's behaviour: the plan is empty but ok, and the
    caller's `attempt_plan` demotion stands unchanged.
    """
    _, parent = ralph_story._parse_parent(story.get("body") or "")
    if parent is None:
        return Plan(True, [], [])

    number = story["number"]
    branch = ralph_iterate.branch_name(story, branch_pattern)
    reason_txt = (reason or "").strip() or "no reason given"

    body = ("%s\n\nReset-on-block: demoting #%s to state:blocked.\n\n"
            "Reason: %s\n\n"
            "The story's work is on its own branch `%s`, which is where it has "
            "been all along -- its Feature's branch and its sibling stories are "
            "untouched."
            % (ATTEMPT_MARKER, number, reason_txt, branch))

    commands = [
        # Never --force: the story branch is append-only like every other
        # branch Ralph pushes, and a human may be looking at it already.
        ["git", "push", "origin", "refs/heads/%s:refs/heads/%s" % (branch, branch)],
        ["gh", "issue", "comment", str(number), "--body", body],
        _block_command(story),
    ]
    return Plan(True, [], commands)


def park_plan(story, need, github_handle):
    """Build the plan to park one Story on a human (#114).

    Pure. Explains on the Story what the human must do, tagging
    `github_handle`, then applies `needs-human`. The notice goes first, as with
    every escalation: a parked Story nobody can see the reason for is worse
    than a reason posted a moment before the label. The Story's state label is
    left alone -- it is waiting, not blocked -- so removing `needs-human` puts
    it back exactly where it was. A Story already carrying the label is left
    untouched, so the human is tagged once per parking, not once per Tick.
    """
    number = story["number"]
    if NEEDS_HUMAN_LABEL in ralph_story._label_names(story):
        return Plan(True, [], [])
    handle = (github_handle or "").lstrip("@")
    body = ("%s\n\n## Waiting on a human\n\n%s\n\n%sThe Ralph Loop has parked "
            "this Story and goes on with other work. It spends no Attempt and "
            "does not count toward the circuit breaker. Remove `%s` once this "
            "is done and the Story resumes where it stopped."
            % (PARKED_MARKER, (need or "").strip() or "The iteration did not say what is needed.",
               "@%s " % handle if handle else "", NEEDS_HUMAN_LABEL))
    commands = [
        ["gh", "issue", "comment", str(number), "--body", body],
        ["gh", "issue", "edit", str(number), "--add-label", NEEDS_HUMAN_LABEL],
    ]
    return Plan(True, [], commands)


def count_idle_handoffs(comments):
    """Idle Handoffs in a row at the end of the Story's comments (#111).

    Read newest first: an idle marker counts, the Handoff it belongs to (and
    any other Ralph bookkeeping, such as the token ledger) is passed over, and
    anything else -- a human's comment, an Attempt, a parking -- ends the run,
    because after it the next Handoff may well have something new to say.
    """
    count = 0
    for comment in reversed(comments or []):
        body = ralph_handoff._comment_body(comment)
        if IDLE_HANDOFF_MARKER in body:
            count += 1
        elif (not body.lstrip().startswith(RALPH_COMMENT_PREFIX)
              or ATTEMPT_MARKER in body or PARKED_MARKER in body):
            break
    return count


def idle_handoff_plan(story, branch, github_handle, limit=DEFAULT_MAX_ATTEMPTS):
    """Record a Handoff that left the Story branch unchanged (#111).

    Pure. A Handoff is a normal boundary because the next iteration carries on
    from it; one that changed nothing, repeated, is a Story that cannot move
    without someone else -- autopilot_controller #162 handed off 22 times in 40
    minutes over a bench measurement. The `limit`-th in a row parks the Story on
    a human, quoting its latest Handoff as what is needed; before that, one
    terse marker comment counts it.
    """
    number = story["number"]
    comments = story.get("comments", [])
    idle_no = count_idle_handoffs(comments) + 1
    if idle_no >= limit:
        latest = ralph_handoff.latest_handoff(comments) or ""
        latest = latest.replace(ralph_handoff.HANDOFF_MARKER, "").strip()
        need = ("The last %d iterations each handed off without changing `%s`, so "
                "another one will not either. Their latest Handoff:\n\n> %s"
                % (idle_no, branch, latest.replace("\n", "\n> ") or "(empty)"))
        plan = park_plan(story, need, github_handle)
        plan.attempt_no, plan.max_attempts, plan.blocked = idle_no, limit, False
        return plan
    body = ("%s\n\nIdle Handoff %d/%d: the iteration handed off without changing "
            "`%s`. At %d in a row the Story is parked on needs-human."
            % (IDLE_HANDOFF_MARKER, idle_no, limit, branch, limit))
    plan = Plan(True, [], [["gh", "issue", "comment", str(number), "--body", body]])
    plan.attempt_no, plan.max_attempts = idle_no, limit
    return plan


def unpark_plan(story):
    """Release a parked Story once a human has answered it (#111).

    Pure. A Story Ralph parked (`PARKED_MARKER`) becomes eligible again when a
    comment without a Ralph marker follows the latest parking -- the human's
    answer -- by removing `needs-human`; its state label was never touched, so
    it resumes where it stopped. Removing the label by hand does the same and
    needs nothing from here. A Story parked some other way, or not answered
    yet, gets no commands.
    """
    if NEEDS_HUMAN_LABEL not in ralph_story._label_names(story):
        return Plan(True, [], [])
    comments = story.get("comments", [])
    parked = [i for i, c in enumerate(comments)
              if PARKED_MARKER in ralph_handoff._comment_body(c)]
    if not parked:
        return Plan(True, [], [])
    answered = any(not ralph_handoff._comment_body(c).lstrip().startswith(RALPH_COMMENT_PREFIX)
                   for c in comments[parked[-1] + 1:])
    if not answered:
        return Plan(True, [], [])
    return Plan(True, [], [["gh", "issue", "edit", str(story["number"]),
                            "--remove-label", NEEDS_HUMAN_LABEL]])


def circuit_breaker_plan(raw_backlog, github_handle,
                         circuit_breaker=DEFAULT_CIRCUIT_BREAKER):
    """Build the plan to trip the circuit breaker, if enough stories are blocked.

    Pure. Normalizes the raw gh backlog and counts open `state:blocked` stories;
    when that count reaches `circuit_breaker`, it halts the loop by applying the
    `needs-human` label to the most recently blocked story (highest issue number)
    and tagging `github_handle` in a comment. `ralph_select` treats needs-human
    anywhere in the open backlog as a HALT. Emits no commands when not tripped.
    """
    stories = ralph_select.normalize(raw_backlog)
    blocked = [s for s in stories
               if not s.get("closed") and s.get("state") == BLOCKED_STATE
               and not s.get("is_blocker")]

    if len(blocked) < circuit_breaker:
        return Plan(True, [], [], tripped=False)

    target = max(blocked, key=lambda s: s["number"] if s["number"] is not None else -1)
    number = target["number"]
    handle = (github_handle or "").lstrip("@")
    body = ("%s\n\n@%s the Ralph Loop halted: %d stories are state:blocked "
            "(circuit breaker %d). Something systemic is likely wrong -- please "
            "investigate and reset." % (NEEDS_HUMAN_MARKER, handle, len(blocked),
                                        circuit_breaker))
    commands = [
        ["gh", "issue", "edit", str(number), "--add-label", NEEDS_HUMAN_LABEL],
        ["gh", "issue", "comment", str(number), "--body", body],
    ]
    return Plan(True, [], commands, tripped=True, target=number)


class CommandResult:
    def __init__(self, args, returncode, output):
        self.args = args
        self.returncode = returncode
        self.output = output
        self.ok = returncode == 0


class RunResult:
    def __init__(self, steps):
        self.steps = steps
        self.failed = next((s for s in steps if not s.ok), None)
        self.ok = self.failed is None


def run_plan(commands, cwd=None):
    """Execute plan commands (argv lists) in order, stopping at the first failure.

    Each command's combined stdout+stderr is captured (low-verbosity: the CLI
    surfaces output only for a failing command). Returns a RunResult.
    """
    results = []
    for args in commands:
        proc = subprocess.run(
            args, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        results.append(CommandResult(args, proc.returncode, proc.stdout))
        if proc.returncode != 0:
            break
    return RunResult(results)


def _load_json(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as fh:
        return json.load(fh)


def _load_config(config_path):
    result = ralph_config.load_and_validate(config_path)
    if not result.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for err in result.errors:
            sys.stderr.write("  - %s\n" % err)
        return None
    return result.config


def _report_run(run, ok_msg):
    if run.ok:
        print(ok_msg)
        return 0
    sys.stderr.write("FAILED (exit %d): %s\n"
                     % (run.failed.returncode, " ".join(run.failed.args)))
    if run.failed.output.strip():
        sys.stderr.write(run.failed.output.rstrip() + "\n")
    return 1


def _cmd_record_attempt(rest):
    if len(rest) < 2 or not rest[0] or rest[1] is None:
        sys.stderr.write(
            "ralph: --record-attempt requires STORY (path or -) and a REASON\n")
        return 2
    story_path, reason = rest[0], rest[1]
    config_path = rest[2] if len(rest) > 2 and rest[2] else ".ralph.yml"

    config = _load_config(config_path)
    if config is None:
        return 2
    try:
        story = _load_json(story_path)
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2

    plan = attempt_plan(story, reason,
                        max_attempts=config["limits"]["max_attempts"])
    run = run_plan(plan.commands, cwd=os.getcwd())
    state = "blocked" if plan.blocked else "still workable"
    return _report_run(
        run, "OK: recorded Attempt %d/%d for #%s (%s)"
        % (plan.attempt_no, plan.max_attempts, story["number"], state))


def _cmd_park(rest):
    if len(rest) < 2 or not rest[0] or rest[1] is None:
        sys.stderr.write(
            "ralph: --park-story requires STORY (path or -) and what the human must do\n")
        return 2
    story_path, need = rest[0], rest[1]
    config_path = rest[2] if len(rest) > 2 and rest[2] else ".ralph.yml"

    config = _load_config(config_path)
    if config is None:
        return 2
    try:
        story = _load_json(story_path)
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2

    plan = park_plan(story, need, config["notify"]["github"])
    if not plan.commands:
        print("OK: #%s is already waiting on a human" % story["number"])
        return 0
    return _report_run(run_plan(plan.commands, cwd=os.getcwd()),
                       "OK: #%s is parked on needs-human" % story["number"])


def _cmd_idle_handoff(rest):
    if len(rest) < 2 or not rest[0] or not rest[1]:
        sys.stderr.write(
            "ralph: --record-idle-handoff requires STORY (path or -) and its BRANCH\n")
        return 2
    story_path, branch = rest[0], rest[1]
    config_path = rest[2] if len(rest) > 2 and rest[2] else ".ralph.yml"
    config = _load_config(config_path)
    if config is None:
        return 2
    try:
        story = _load_json(story_path)
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2
    plan = idle_handoff_plan(story, branch, config["notify"]["github"],
                             limit=config["limits"]["max_attempts"])
    parked = plan.attempt_no >= plan.max_attempts
    return _report_run(
        run_plan(plan.commands, cwd=os.getcwd()),
        "OK: idle Handoff %d/%d for #%s%s" % (
            plan.attempt_no, plan.max_attempts, story["number"],
            "; parked on needs-human" if parked else ""))


def _cmd_unpark(rest):
    try:
        backlog = (_load_json(rest[0]) if rest and rest[0]
                   else ralph_select._scan_gh())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.stderr.write("ralph: could not read the backlog: %s\n" % exc)
        return 2
    parked = [s["number"] for s in ralph_select.normalize(backlog)
              if not s.get("closed") and s.get("needs_human")
              and not ralph_select.breaker_tripped(s) and s["number"] is not None]
    rc = 0
    for number in parked:
        proc = subprocess.run(
            ["gh", "issue", "view", str(number), "--json",
             "number,title,labels,body,state,comments"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if proc.returncode != 0:
            sys.stderr.write("ralph: could not read #%s: %s\n" % (number, proc.stdout.strip()))
            rc = 1
            continue
        plan = unpark_plan(json.loads(proc.stdout))
        if plan.commands:
            if _report_run(run_plan(plan.commands, cwd=os.getcwd()),
                           "OK: #%s was answered by a human; needs-human removed"
                           % number):
                rc = 1
    return rc


def _cmd_reset_on_block(rest):
    if len(rest) < 2 or not rest[0] or rest[1] is None:
        sys.stderr.write(
            "ralph: --reset-on-block requires STORY (path or -) and a REASON\n")
        return 2
    story_path, reason = rest[0], rest[1]
    config_path = rest[2] if len(rest) > 2 and rest[2] else ".ralph.yml"
    prd_path = rest[3] if len(rest) > 3 and rest[3] else None

    config = _load_config(config_path)
    if config is None:
        return 2
    try:
        story = _load_json(story_path)
        prd = _load_json(prd_path) if prd_path else None
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2

    branching = config["branching"]
    plan = reset_on_block_plan(
        story, reason, prd=prd,
        branch_pattern=branching["branch_pattern"])
    if not plan.ok:
        sys.stderr.write("REFUSED: reset-on-block\n")
        for err in plan.errors:
            sys.stderr.write("  - %s\n" % err)
        return 2
    if not plan.commands:
        print("OK: orphan story; no reset needed")
        return 0
    run = run_plan(plan.commands, cwd=os.getcwd())
    return _report_run(run, "OK: reset-on-block for #%s" % story["number"])


def _cmd_check_breaker(rest):
    backlog_path = rest[0] if rest and rest[0] else None
    config_path = rest[1] if len(rest) > 1 and rest[1] else ".ralph.yml"

    config = _load_config(config_path)
    if config is None:
        return 2
    try:
        backlog = _load_json(backlog_path) if backlog_path else ralph_select._scan_gh()
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read backlog: %s\n" % exc)
        return 2
    except subprocess.CalledProcessError as exc:
        sys.stderr.write("ralph: gh scan failed: %s\n" % exc)
        return 2

    plan = circuit_breaker_plan(
        backlog, config["notify"]["github"],
        circuit_breaker=config["limits"]["circuit_breaker"])
    if not plan.tripped:
        print("OK: circuit breaker not tripped")
        return 0
    run = run_plan(plan.commands, cwd=os.getcwd())
    return _report_run(
        run, "HALT: circuit breaker tripped -- needs-human on #%s, tagged @%s"
        % (plan.target, config["notify"]["github"].lstrip("@")))


def main(argv):
    if not argv:
        sys.stderr.write(
            "usage: ralph_failure.py {record-attempt <story> <reason> "
            "| reset-on-block <story> <reason> [config] [prd] "
            "| park-story <story> <need> "
            "| record-idle-handoff <story> <branch> | unpark-stories [backlog] "
            "| check-breaker [backlog]} [config]\n")
        return 2
    mode, rest = argv[0], argv[1:]
    if mode == "record-attempt":
        return _cmd_record_attempt(rest)
    if mode == "reset-on-block":
        return _cmd_reset_on_block(rest)
    if mode == "park-story":
        return _cmd_park(rest)
    if mode == "record-idle-handoff":
        return _cmd_idle_handoff(rest)
    if mode == "unpark-stories":
        return _cmd_unpark(rest)
    if mode == "check-breaker":
        return _cmd_check_breaker(rest)
    sys.stderr.write("ralph_failure.py: unknown mode: %s\n" % mode)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
