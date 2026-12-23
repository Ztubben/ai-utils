"""Repair a check that finished red on an In Review Story's head (#228).

Waiting never turns such a check green, so the window launches the Story's
Implementation Agent with the check's name, link and log tail. Its fix is
published on top of the red head, and the new head gets CI and review as usual.

A head is repaired once, across Ticks and Slots. What says so is a marker in the
very comment that records the Attempt, so the two can never disagree.
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_respond  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_usage  # noqa: E402

REPAIR_PROMPT = os.path.join(ralph_review_respond.REPO_ROOT, "prompts",
                             "repair.v1.md")

# What `repair` returns when the Story stopped. Not exit codes: the window turns
# each into its own ending.
PARKED = "parked"
BLOCKED = "blocked"

# gh or origin did not answer. The next poll of the same window tries again.
EXIT_RETRY = ralph_agent.EXIT_INFRASTRUCTURE_FAILURE

# The log is the largest thing in the prompt, and its end is what says why.
LOG_LINES = 200
LOG_CHARS = 20000       # shared by every failing check
LOG_TIMEOUT_SECONDS = 60
SAID_LINES = 20
SAID_CHARS = 2000

_JOB = re.compile(r"/actions/runs/\d+/job/(\d+)")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _tail(text, lines, chars):
    plain = _CONTROL.sub("", _ANSI.sub("", text or "")).rstrip()
    return "\n".join(plain.split("\n")[-lines:])[-chars:]


def _fenced(text):
    """A code block no backtick run inside *text* can close."""
    longest = max(map(len, re.findall("`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return "%s\n%s\n%s" % (fence, text, fence)


def _inert(text):
    """*text* for a Story comment: it can open no marker, so forge no record."""
    return (text or "").replace("<!--", "<! --")


def named(failing):
    """The failing checks on one line, each with its link when it has one."""
    return ", ".join("`%s`%s" % (" ".join(name.replace("`", "'").split()),
                                 " (%s)" % link if link else "")
                     for name, link, _result in failing)


def job_log(link, root):
    """The failed job's log, or "" when it cannot be fetched.

    Only GitHub Actions jobs have one Ralph can read. The first command prints
    the failed steps alone; the second is the whole job, for when it does not.
    """
    job = _JOB.search(link or "")
    if job is None:
        return ""
    for args in (["run", "view", "--job", job.group(1), "--log-failed"],
                 ["api", "repos/{owner}/{repo}/actions/jobs/%s/logs"
                  % job.group(1)]):
        try:
            proc = subprocess.run(["gh"] + args, cwd=root,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL,
                                  timeout=LOG_TIMEOUT_SECONDS,
                                  **ralph_review_context.TEXT)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout
    return ""


def repair_prompt(head, failing, logs, context, prompt_path=REPAIR_PROMPT):
    """The instructions, the failing checks with their logs, then the bundle."""
    with open(prompt_path, **ralph_review_context.TEXT) as fh:
        parts = [fh.read().rstrip(), "---",
                 "## Failing checks (commit %s)" % head]
    share = LOG_CHARS // max(1, len(failing))
    for (name, link, result), log in zip(failing, logs):
        parts.append("### %s\n\n- Result: %s\n- Link: %s"
                     % (name, result, link or "none reported"))
        tail = _tail(log, LOG_LINES, share)
        parts.append("The end of its log:\n\n%s" % _fenced(tail) if tail else
                     "Its log could not be fetched.")
    return "\n\n".join(parts + ["---", context])


def attempt_reason(head, failing):
    """The Attempt's reason, carrying the marker that this head is repaired."""
    return "CI finished red on %s: %s\n\n%s" % (
        head, _inert(named(failing)), ralph_review.ci_repair_marker(head))


def park_need(pull_request, failing, why, said=""):
    """What the human must do, naming each check and its link."""
    need = ("CI is red on pull request #%s at %s: %s. %s Re-run the check if the "
            "runner was at fault, or push a fix."
            % (pull_request["number"], pull_request["headRefOid"],
               _inert(named(failing)), why))
    said = _tail(said, SAID_LINES, SAID_CHARS)
    if said:
        need += ("\n\nThe Implementation Agent's own explanation:\n\n%s"
                 % _fenced(_inert(said)))
    return need


def _run(commands, root, what):
    run = ralph_review_render.run_plan(commands, cwd=root)
    if not run.ok:
        sys.stderr.write("FAILED: %s (exit %d): %s\n%s\n" % (
            what, run.failed.returncode, " ".join(run.failed.args[:3]),
            run.failed.output.strip()))
    return run.ok


def repair(story, pull_request, config, root):
    """Repair this red head, once.

    Returns 0 when the next poll should look again, `PARKED` when only a human
    can go on, `BLOCKED` when the Attempts ran out, or an exit code.
    `ClaimLost` is not caught: it ends the window.
    """
    number, old = story["number"], pull_request["headRefOid"]
    branch = pull_request.get("headRefName")
    ttl = config["concurrency"]["claim_ttl"]
    failing = ralph_review_complete.failing_checks(
        pull_request, ralph_review_complete.required_checks(config))
    checkout = ralph_review_respond.Checkout(root, branch)

    def push():
        return (0 if _run([checkout.push_command(None)], root, "push repair")
                else EXIT_RETRY)

    def park(why, said=""):
        plan = ralph_failure.park_plan(
            story, park_need(pull_request, failing, why, said),
            (config.get("notify") or {}).get("github"))
        return PARKED if _run(plan.commands, root, "park-story") else 1

    try:
        if not branch:
            raise RuntimeError("headRefName: the pull request has no head branch")
        comments = ralph_review_round.story_comments(number, root)
        tip, = ralph_review_context.branch_tips(root, branch)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read #%s's red head: %s\n"
                         % (number, exc))
        return EXIT_RETRY
    if tip != old:
        print("OK: #%s's head moved to %s while it was read; looking again"
              % (number, tip))
        return 0

    if ralph_review.ci_repaired(comments, old):
        # Its one repair is spent. Either the push after it failed, and the fix
        # is still here, or there never was one.
        ralph_claim.fence_mutation(number, root, ttl)
        try:
            unpublished = checkout.head()
        except (OSError, RuntimeError):
            unpublished = old       # this clone never worked the Story
        appended = unpublished != old and checkout.is_ancestor(old, unpublished)
        # Its Attempt may have been the last one, with the block that follows it
        # never applied. Asked before the push: a new head carries no marker, so
        # nothing would ask again.
        checked, blocked = ralph_failure.block_if_spent(
            number, config["limits"]["max_attempts"], cwd=root)
        if not checked:
            sys.stderr.write("FAILED: could not check or apply the Attempt limit "
                             "of #%s; nothing was pushed\n" % number)
            return 1
        if blocked:
            if appended:
                push()
            return BLOCKED
        if appended:
            return push()
        return park("Its one repair has already run and published no fix.")

    try:
        context, _diff = ralph_review_context.bundle_for(
            story, pull_request, ralph_review_round.next_round(comments), root,
            comments=comments, for_role="implementation", config=config)
        if not context.ok:
            raise RuntimeError("; ".join(context.errors))
        checkout.checkout_story_branch()
        prompt = repair_prompt(old, failing,
                               [job_log(link, root) for _, link, _ in failing],
                               context.text)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not prepare the repair of #%s: %s\n"
                         % (number, exc))
        return 2

    outcome, errors = ralph_agent.launch_role(config, "implementation", prompt,
                                              story=story)
    if outcome is None:
        sys.stderr.write("REFUSED: repair\n%s\n"
                         % "\n".join("  - %s" % error for error in errors))
        return 2
    event = ralph_usage.invocation_event(
        outcome.usage, role="implementation", phase=ralph_usage.REPAIR,
        model=outcome.model, provider=outcome.provider, story=number,
        pull_request=pull_request["number"], round_no=None, head=old)
    ralph_usage.emit(event)
    ralph_ledger.record(number, event, cwd=root, comments=comments)
    if outcome.kind != ralph_agent.NORMAL:
        # The provider stopped, not the repair: nothing is recorded, so this
        # head is still owed one.
        sys.stderr.write("FAILED: repair\n%s\n" % "\n".join(
            "  - %s" % line for line in
            ralph_agent.failure_report("implementation agent", outcome)))
        return ralph_review_respond.EXIT_CODES.get(outcome.kind, 2)

    # The agent has just run, and an invocation can outlast a lease (#139).
    ralph_claim.fence_mutation(number, root, ttl)
    try:
        new = checkout.head()
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read the repaired branch: %s\n" % exc)
        return 1
    appended = new != old and checkout.is_ancestor(old, new)

    # Recorded before the push. The other way round, a crash between the two
    # would leave a repaired head that no Attempt was charged for.
    recorded, blocked = ralph_failure.record_attempt(
        number, attempt_reason(old, failing), config["limits"]["max_attempts"],
        cwd=root)
    if not recorded:
        sys.stderr.write("FAILED: could not record the repair of #%s; nothing "
                         "was pushed\n" % number)
        return 1
    if blocked:
        # Still published, so the human who unblocks it sees the last fix. Never
        # parked as well: needs-human on a blocked Story halts the whole loop.
        if appended:
            push()
        return BLOCKED
    if appended:
        print("OK: repaired %s on #%s; %s is now %s"
              % (named(failing), number, old, new))
        return push()
    if new != old:
        return park("The repair rewrote the branch's history, so it was not "
                    "published.", outcome.output)
    return park("The repair found nothing to change in the repository.",
                outcome.output)
